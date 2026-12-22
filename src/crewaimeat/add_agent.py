"""`crewaimeat add <agent>`: make the agent of a crew file, with one approval and no restart.

The crew file is written (`crews/<name>_crew.py` or a JSON definition); the node does not know the agent
yet. This command reads what the file declares, counts the permissions (`agent_scopes`, the same answer
`crewaimeat scopes` gives), and PROPOSES the agent through one that is already connected on this computer
(an agent proposal with `crew_file: true`: the node stores no definition, the file here is it). It
prints the address where the owner approves it and waits until this computer's connector has taken the
agent on. The spawner and the fleet host look for new agents by themselves, so nothing is restarted.

    uv run crewaimeat add support-bot
    uv run crewaimeat add support-bot --as concierge --wait 30

THE FIRST AGENT OF A COMPUTER CANNOT BE PROPOSED: there is no agent here that could propose it. It is
registered with device authorization (a code and an address), as before, and the command says so.

WHAT IT DOES NOT DO. It never approves anything, never starts or restarts the connector or the fleet, and
never guesses a permission: a crew file that names no TOOLS is refused with what to write into it, and a
word the proposing agent does not hold is left out and NAMED, because the node refuses a proposal wider
than its proposer.

Exit codes: 0 the agent is on this computer (or --no-wait and the proposal waits), 1 it is not yet or was
refused, 2 the input cannot be used.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from crewaimeat import agent_manifest, spawn_state
from crewaimeat.agent_manifest import agent_local_name, identity_owner
from crewaimeat.agent_scopes import UnknownTool, needs_json, requested_scopes

DEFAULT_URL = "https://aimeat.io"
WAIT_MIN = 15.0  # how long the command waits for the owner; the proposal itself does not expire with it
POLL_S = 3.0  # the connector's own status, over loopback
NODE_POLL_S = 15.0  # the proposal's state on the node
TAKEN_AFTER_S = 60.0  # approved this long ago and still not here: the connector did not take it
PROPOSALS = "/v1/agents/v2/agent-proposals"
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,38}[a-z0-9]$")  # the node's NAME_SHAPE (services/agent/proposals.ts)
# The likely proposers first; the others are asked in the connector's order until one holds every word.
FIRST_ASKED = ("concierge", "crew-forge")


class CannotAdd(ValueError):
    """The input cannot be used as it is; the message says what to change."""


@dataclass
class Plan:
    """What will be asked for, read from the crew file."""

    name: str
    purpose: str
    mode: str
    run_mode: str | None  # None: the file declares none, and the node picks what this computer runs
    tools: list[str]
    roles: list[str]
    fields: list[str]
    path: Path

    def needs(self, *, node_road: bool, roles: tuple[str, ...] = (), defaults: bool = False) -> dict:
        extra = [r for r in roles if r not in self.roles]
        return needs_json(
            tools=self.tools,
            roles=[*self.roles, *extra],
            fields=self.fields,
            node_road=node_road,
            defaults=defaults,
            agent=self.name,
        )


@dataclass
class Proposer:
    identity: str
    held: list[str] | None
    missing: list[str] = field(default_factory=list)


# --- the crew file ---------------------------------------------------------------------------- #
def _purpose(m: agent_manifest.Manifest) -> str:
    """What the agent is for, in the crew file's own words: its first offer, else the file's docstring."""
    offer = next((o for o in m.offers or [] if isinstance(o, dict)), {})
    for key in ("description", "summary", "title"):
        text = " ".join(str(offer.get(key) or "").split())
        if len(text) >= 10:
            return text
    if m.path.suffix == ".py":
        import ast

        try:
            doc = ast.get_docstring(ast.parse(m.path.read_text(encoding="utf-8"))) or ""
        except (OSError, SyntaxError):
            doc = ""
        text = " ".join(doc.split("\n\n", 1)[0].split())
        if len(text) >= 10 and not text.startswith("TEMPLATE"):  # the scaffold's own text, not this crew's
            return text
    return ""


def plan_for(name: str, root: Path, *, purpose: str | None = None, tools: list[str] | None = None) -> Plan:
    from crewaimeat.scopes_cli import NoAnswer, manifest_needs

    if not NAME_RE.match(name):
        raise CannotAdd(
            f"{name!r} is not a name the node takes: 3 to 40 characters, lowercase letters, digits and "
            "hyphens, starting with a letter"
        )
    m = agent_manifest.manifest_for(name, root)
    if m is None:
        raise CannotAdd(
            f"no crew file for {name!r} under {agent_manifest.crews_dir(root)}. Make one first: "
            f"uv run crewaimeat new-crew {name}"
        )
    if m.parked:
        raise CannotAdd(f"{m.path.name} is parked (its name starts with an underscore): nothing here would run it")
    if tools is not None:
        named, roles, fields = tools, list(m.roles or []), (["record_spaces"] if m.record_spaces else [])
    else:
        try:
            named, roles, fields = manifest_needs(m)
        except NoAnswer as exc:
            raise CannotAdd(f"{exc}. The permissions are counted from it; or name the tools here with --tools") from exc
    text = " ".join((purpose or _purpose(m)).split())
    if len(text) < 10:
        raise CannotAdd("say what the agent is for with --purpose: the owner decides from that sentence")
    plan = Plan(name, text, m.expected_mode, None, list(named), roles, fields, m.path)
    if m.run_mode is not None:
        plan.run_mode = m.effective_run_mode
    try:
        plan.needs(node_road=False)
    except UnknownTool as exc:
        raise CannotAdd(str(exc)) from exc
    return plan


# --- this computer ---------------------------------------------------------------------------- #
def home_agents() -> tuple[int, bool]:
    """How many agents this connector home holds a credential for, and whether it has a connector anchor
    (`aimeat connect anchor`), which takes approved agents on and is no agent itself."""
    from crewaimeat._home import aimeat_home, credential_count

    home = Path(aimeat_home())
    agents = credential_count(home)
    return agents, credential_count(home, anchors=True) > agents


def connected() -> list[str] | None:
    """The identities the running connector carries and the node accepts; None when none is running."""
    from crewaimeat.spawner import REFUSED, daemon_identities

    held = daemon_identities()
    if held is None:
        return None
    alive = [i for i, transport in held.items() if transport != REFUSED]
    full = [i for i in alive if "#" in i]
    return full or alive


def _is_here(name: str, owner: str | None, identities: list[str]) -> bool:
    return any(
        agent_local_name(i) == name and (not owner or not identity_owner(i) or identity_owner(i) == owner)
        for i in identities
    )


def choose_proposer(identities: list[str], wanted: list[str], *, named: str | None, owner: str | None) -> Proposer:
    """The connected agent that proposes: the one named, else the first that holds every word, else the
    one that lacks the fewest. memory:write is what the node asks for a proposal at all."""
    from crewaimeat.concierge_propose import _covered, own_scopes

    pool = [i for i in identities if not owner or identity_owner(i) in (None, owner)]
    if named:
        pool = [i for i in pool if named in (i, agent_local_name(i))]
        if not pool:
            raise CannotAdd(f"no connected agent {named!r} on this computer")
    owners = sorted({o for i in pool if (o := identity_owner(i))})
    if len(owners) > 1:
        raise CannotAdd(f"this computer serves the agents of {', '.join(owners)}: say whose this is with --owner")
    pool.sort(key=lambda i: FIRST_ASKED.index(n) if (n := agent_local_name(i)) in FIRST_ASKED else len(FIRST_ASKED))
    best: Proposer | None = None
    for identity in pool:
        held = own_scopes(identity)
        if held is None:
            if named:
                return Proposer(identity, None)  # it could not be asked; the node's own ceiling decides
            continue
        if not _covered(held, "memory:write"):
            continue
        p = Proposer(identity, held, [s for s in wanted if not _covered(held, s)])
        if best is None or len(p.missing) < len(best.missing):
            best = p
        if not p.missing:
            break
    if best is None:
        raise CannotAdd(
            "no agent connected here can propose a new one (it takes memory:write). Give one of them that "
            "permission on its page, or name the proposer with --as"
        )
    return best


# --- the steps -------------------------------------------------------------------------------- #
_WHY = {
    "runtime": "every run reads and writes its own records",
    "node-road": "its model calls go through the node",
    "role:roster": "the fleet reads your list of agents through this first agent",
    "role:anchor": "this computer takes on the agents you approve later through it; it also lets it approve agents",
}


def _print_needs(needs: dict, left_out: list[str]) -> None:
    """Each word with the first reason that brought it, in words a person decides from."""
    print("Permissions, and what each is for:")
    for row in needs["needs"]:
        if row["scope"] not in left_out:
            source = row["reasons"][0]["from"]
            print(f"  {row['scope']}: {_WHY.get(source) or 'the crew uses ' + source.replace(':', ' ', 1)}")


def _error(answer: object) -> tuple[str, str] | None:
    if answer is None:
        return "NO_ANSWER", "the node did not answer; nothing was proposed"
    if isinstance(answer, dict) and answer.get("ok") is False:
        err = answer.get("error") or {}
        return str(err.get("code") or "REFUSED"), str(err.get("message") or "the node refused the proposal")
    return None


def propose(plan: Plan, proposer: Proposer, needs: dict) -> dict:
    """Send the proposal; the node's answer, or its error envelope.

    To the node's own route and not through the `aimeat_agent_propose` tool: the connector checks a tool's
    fields against its own list, and npm aimeat 4.9.0 answers UNKNOWN_PARAMETER for `crew_file`, which the
    node takes (measured 2026-12-22). The route has the same gate and the same rules."""
    from crewaimeat.aimeat_crew import _aimeat_rest
    from crewaimeat.spawner import install_id

    payload: dict = {
        "name": plan.name,
        "purpose": plan.purpose,
        "scopes": [s for s in needs["scopes"] if s not in proposer.missing],
        "mode": plan.mode,
        "crew_file": True,
    }
    if plan.run_mode:
        payload["run_mode"] = plan.run_mode
    here = install_id()
    if here:
        payload["connector"] = here  # the crew file is on THIS computer, and the owner may have several
    return _aimeat_rest(proposer.identity, "POST", PROPOSALS, payload, return_error=True)


def proposal_state(proposer: str, proposal_id: str) -> str | None:
    """The proposal's state (proposed, approved, declined); None when the node could not say."""
    from crewaimeat.aimeat_crew import _aimeat_rest

    res = _aimeat_rest(proposer, "GET", PROPOSALS, retries=1, return_error=True)
    rows = res.get("proposals") if isinstance(res, dict) else None
    row = next((p for p in rows or [] if isinstance(p, dict) and p.get("id") == proposal_id), None)
    return str(row["state"]) if row and row.get("state") else None


def _runs_by_itself() -> str:
    """What happens next, by whether this home's spawner is running."""
    doc = spawn_state.read_json(spawn_state.status_file())
    if doc and spawn_state.pid_alive(int(doc.get("manager_pid") or 0)):
        return "The fleet on this computer is running and picks it up by itself: no restart."
    return "No fleet runs on this computer now. It starts with the fleet: scripts/start_fleet.ps1 (or .sh)."


def wait_taken(plan: Plan, proposer: Proposer, proposal_id: str, url: str, minutes: float) -> int:
    owner = identity_owner(proposer.identity)
    again = f"uv run crewaimeat add {plan.name}"
    deadline = time.monotonic() + minutes * 60
    next_node_look, approved_at = 0.0, None
    print(f"Waiting up to {minutes:g} min for the approval (Ctrl+C stops the waiting, not the proposal).", flush=True)
    while True:
        if _is_here(plan.name, owner, connected() or []):
            print(f"{plan.name} is approved and connected on this computer. {_runs_by_itself()}")
            return 0
        now = time.monotonic()
        if now >= next_node_look:
            next_node_look = now + NODE_POLL_S
            state = proposal_state(proposer.identity, proposal_id)
            if state == "declined":
                print(f"The owner declined {plan.name}. Nothing was created.")
                return 1
            if state == "approved" and approved_at is None:
                approved_at = now
                print("Approved. Waiting for the connector to take it on.", flush=True)
        if approved_at is not None and now - approved_at > TAKEN_AFTER_S:
            print(
                f"{plan.name} was approved, but this computer's connector has not taken it on in "
                f"{TAKEN_AFTER_S:.0f} s. The reason is on the agent's page (Attach tries again). The usual one: no "
                "agent here holds agent:write and the connector has no anchor (`aimeat connect anchor`)."
            )
            return 1
        if now >= deadline:
            print(
                f"Not approved in {minutes:g} min. The proposal still waits at {url}\n"
                f"When it is approved the connector takes the agent on by itself. To wait again: {again}"
            )
            return 1
        time.sleep(POLL_S)


def register_first(plan: Plan, *, owner: str | None, url: str, minutes: float, anchored: bool = False) -> int:
    """Device authorization, for a computer with no agent yet."""
    from crewaimeat import forge

    if not owner:
        raise CannotAdd("this is the first agent of this computer: name its owner with --owner (or AIMEAT_OWNER)")
    print(
        "This computer has no agent yet, so there is none that could propose this one: it is registered with "
        "device authorization. The next ones need only an approval."
    )
    # The first agent is the only one there is: the roster is read as it, and the agents approved later are
    # taken on through it (README, Quickstart). The second also lets it approve agents, so an agent that
    # strangers can write to does not get it.
    roles = ["roster"]
    if anchored:
        pass  # the anchor takes approved agents on: no agent needs agent:write for it
    elif "dm" in plan.tools:
        print(
            "It answers messages from others, so it does not ask for agent:write. To take on agents you approve "
            f"later, give this computer an anchor: npx {forge.AIMEAT_CONNECTOR} connect anchor"
        )
    else:
        roles.append("anchor")
    needs = plan.needs(node_road=False, roles=tuple(roles))
    _print_needs(needs, [])
    print(f"  and the node's standard permissions: {', '.join(requested_scopes([]))}")
    ok, message = forge.register_agent(plan.name, owner, url, mode=plan.mode, scopes=needs["scopes"])
    print(message, flush=True)
    if not ok:
        return 1
    if minutes <= 0:
        return 0
    deadline = time.monotonic() + minutes * 60
    while time.monotonic() < deadline:
        if forge._has_credential(plan.name, owner):
            print(f"{plan.name} is approved. {_runs_by_itself()}")
            return 0
        time.sleep(POLL_S)
    print(f"Not approved in {minutes:g} min. For a new code: uv run crewaimeat add {plan.name} --owner {owner}")
    return 1


def add(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    tools = [t.strip() for t in args.tools.split(",") if t.strip()] if args.tools is not None else None
    plan = plan_for(args.agent, root, purpose=args.purpose, tools=tools)
    minutes = 0.0 if args.no_wait else args.wait
    agents, anchored = home_agents()
    if not agents:
        owner = args.owner or os.environ.get("AIMEAT_OWNER")
        return register_first(plan, owner=owner, url=args.url, minutes=minutes, anchored=anchored)
    identities = connected()
    if not identities:
        why = "is not running" if identities is None else "carries no agent the node accepts"
        print(
            f"This computer has agents, but its connector {why}, so nothing was proposed. Start the fleet "
            "(scripts/start_fleet.ps1 or .sh) and run this again."
        )
        return 1
    if _is_here(plan.name, args.owner, identities):
        print(f"{plan.name} is already connected on this computer. {_runs_by_itself()}")
        return 0

    from crewaimeat.llm_choice import default_is_node_road

    first = choose_proposer(identities, plan.needs(node_road=False)["scopes"], named=args.proposer, owner=args.owner)
    needs = plan.needs(node_road=default_is_node_road(first.identity))
    if first.held is not None:
        from crewaimeat.concierge_propose import _covered

        first.missing = [s for s in needs["scopes"] if not _covered(first.held, s)]
    answer = propose(plan, first, needs)
    refused = _error(answer)
    if refused:
        code, message = refused
        print(f"The node did not take the proposal ({code}): {message}")
        if code == "NAME_TAKEN":
            print(
                "It is not connected on this computer. On its page you can move it here, or give the crew a new name."
            )
        return 1
    proposal = answer.get("proposal") or {}
    from crewaimeat.public_url import person_link

    raw = str(answer.get("approval_url") or "")
    url = person_link(raw, first.identity) or raw  # a node on this computer has no other address
    if answer.get("already_waiting"):
        print(f"{plan.name} was already proposed and waits for the owner; the waiting proposal was not changed.")
        print(f"It asks for: {', '.join(proposal.get('scopes') or [])}")
    else:
        print(f"Proposed {plan.name} through {agent_local_name(first.identity)}: {plan.purpose}")
        print(f"Mode {proposal.get('mode') or plan.mode}, run mode {proposal.get('run_mode') or '?'}, {plan.path.name}")
        _print_needs(needs, first.missing)
        if first.missing:
            print(
                f"NOT ASKED FOR: {', '.join(first.missing)}. {agent_local_name(first.identity)} does not hold them, and an "
                f"agent can propose only what it holds. {plan.name} needs them: add them on its page after the approval."
            )
    print(f"\nApprove it here: {url}\n", flush=True)
    if minutes <= 0:
        print("When it is approved, this computer's connector takes it on by itself.")
        return 0
    return wait_taken(plan, first, str(proposal.get("id") or ""), url, minutes)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="crewaimeat add", description=__doc__.split("\n\n")[0])
    ap.add_argument("agent", help="the agent's name: AGENT_NAME of its crew file")
    ap.add_argument("--as", dest="proposer", help="the connected agent that proposes (default: one that can)")
    ap.add_argument("--purpose", help="what it is for, one sentence (default: the crew file's first offer)")
    ap.add_argument("--tools", help="tool ids, comma separated, when the crew file names none ('' for none)")
    ap.add_argument("--owner", help="the AIMEAT account (needed for the first agent, or with several owners)")
    ap.add_argument("--url", default=DEFAULT_URL, help="the node, for the first agent (default: %(default)s)")
    ap.add_argument("--wait", type=float, default=WAIT_MIN, help="minutes to wait for the approval (default: 15)")
    ap.add_argument("--no-wait", action="store_true", help="print the address and end")
    ap.add_argument("--root", default=".", help="the crewaimeat checkout (default: the current directory)")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # a crew file's own words on a cp1252 console
    try:
        return add(args)
    except CannotAdd as exc:
        print(f"crewaimeat add: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped waiting. A proposal already made still waits for the owner.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
