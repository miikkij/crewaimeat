"""Where a contract agent's contract lives: the workspaces whose manifest declares one of its spaces.

A contract agent (image-maker, image-scout, web-researcher, cadence-followup, ...) serves the workspaces
that adopted its contract. Adopting writes the contract's spaces into the workspace's manifest
(`contract_adopt.adopt_contract`), and a record can be written only into a space the manifest declares.
So the workspaces worth subscribing to, and worth scanning, are the ones whose manifest names one of
the contract's namespaces, and nothing else.

UNTIL 2026-12-21 EVERY MEMBER WORKSPACE WAS TAKEN. `contract_record_spaces` subscribed the contract's
record spaces in every workspace of every organism the agent is a member of: 141 workspaces in 64
organisms for the owner on aimeat.io. The package's start-up catch-up then took each one in turn, three
node reads apiece (the engagement list, the whole workspace content for its manifest, the crew's own
index read), on EVERY worker start. Measured on the fleet, 2026-12-20/21: image-maker and image-scout
78-118 s per start, web-researcher 444-492 s, cadence-followup 268-286 s, started together nine
times in one day by connector restarts, and image-maker, image-scout and web-researcher found no work
in any of them (web-researcher's only workspace had retired it). A real request waited behind the scan:
the package drains the pushed record only after the catch-up.

WHY NOT THE ENGAGEMENTS. The node keeps each agent's engagements (agent x contract x workspace) and
lists them in one read (`GET /v1/agents/:name/engagements`), but only to the OWNER, so an agent cannot
ask where it works. And a workspace adopted before engagements existed has none until the package's
gate backfills one on its first processed record. The manifest is what every adopted workspace has.

HOW. One read per workspace, `GET /v1/organisms/:id/workspace/index?ws=&limit=1`: the manifest and one
index entry per space. Not `GET /v1/organisms/:id/workspace`, which loads every record of every space
with its provenance to answer the same manifest. The reads run `READ_CONCURRENCY` at a time (the node
allows an agent 300 requests a second; the fleet host already shares one loopback session across
threads). The answer is kept for `CACHE_SECONDS` per agent, so the subscription at start and a
discovery pass of the same process share one scan; `forget(agent)` drops it after an adoption.

NOT SEEN IS NOT THE SAME AS NOT THERE. A workspace whose manifest read failed for any reason but a
refusal is kept, with every namespace asked for: subscribing one space too many costs a catch-up read,
missing one loses requests. Such a scan is `complete=False`.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

READ_CONCURRENCY = 6
CACHE_SECONDS = 600.0

# A manifest read answered with one of these means the agent cannot read the workspace at all, so it
# cannot be served there either. Anything else (no answer, a 5xx, a body of another shape) is "not seen".
_REFUSED = (401, 403, 404)


@dataclass
class Holdings:
    """What one scan saw: per (organism_id, ws) the namespaces its manifest declares (None = not seen)."""

    agent: str
    at: float
    spaces: dict[tuple[str, str], frozenset[str] | None] = field(default_factory=dict)
    complete: bool = True
    workspaces_seen: int = 0

    def holding(self, namespaces: set[str]) -> list[tuple[tuple[str, str], frozenset[str]]]:
        """(pair, the asked namespaces it declares) for each workspace that declares one of them. A
        workspace not seen is taken as declaring all of them."""
        out = []
        for pair, declared in self.spaces.items():
            got = frozenset(namespaces) if declared is None else declared & namespaces
            if got:
                out.append((pair, got))
        return out


_CACHE: dict[str, Holdings] = {}
_CACHE_LOCK = threading.Lock()
# What this process asked the connector to subscribe for each agent (`record_spaces`), so an adoption
# can send the whole list again: the connector's /local/subscribe REPLACES the agent's list.
_SUBSCRIBED: dict[str, list[dict]] = {}


def forget(agent: str | None = None) -> None:
    """Drop the kept scan of `agent` (all agents when None): after an adoption, or in a test."""
    with _CACHE_LOCK:
        if agent is None:
            _CACHE.clear()
        else:
            _CACHE.pop(agent, None)


def _parallel(fn, items: list) -> list:
    if len(items) <= 1:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=min(READ_CONCURRENCY, len(items)), thread_name_prefix="contract-ws") as pool:
        return list(pool.map(fn, items))


def member_workspaces(agent: str) -> tuple[list[tuple[str, str]], bool]:
    """(the (organism_id, ws) pairs of every organism the agent is listed in, whether the list is whole).

    organism_list, then one workspace_list per organism, READ_CONCURRENCY at a time (the 64 lists of
    the fleet's owner took 10 s one after another). Archived workspaces are left out: archiving takes
    the manifest away, so the node refuses both the read and the subscription. An organism whose list
    is refused is an expected outcome of scanning (the agent is listed but not an active member) and
    does not make the answer partial; an organism_list with no answer does."""
    from crewaimeat.aimeat_crew import _aimeat_call

    data = _aimeat_call(agent, "aimeat_organism_list", {})
    complete = data is not None
    data = data or {}
    orgs = data.get("organisms") or (data if isinstance(data, list) else [])
    org_ids = [o.get("id") for o in orgs if isinstance(o, dict) and o.get("id")]
    for extra in (os.getenv("AIMEAT_CONTRACT_ORGS") or "").split(","):
        if extra.strip() and extra.strip() not in org_ids:
            org_ids.append(extra.strip())

    def _list(oid: str) -> list[tuple[str, str]]:
        wl = _aimeat_call(agent, "aimeat_workspace_list", {"organism_id": oid}, quiet=True) or {}
        return [(oid, w["id"]) for w in wl.get("workspaces") or [] if w.get("id") and not w.get("archived")]

    pairs: list[tuple[str, str]] = []
    for got in _parallel(_list, org_ids):
        pairs.extend(got)
    return pairs, complete


def _declared(agent: str, pair: tuple[str, str]) -> tuple[frozenset[str] | None, bool]:
    """(namespaces the manifest declares, whether it was seen). Refused -> (empty, True)."""
    from crewaimeat.aimeat_crew import _aimeat_request

    oid, wid = pair
    try:
        r = _aimeat_request(
            agent, "GET", f"/v1/organisms/{oid}/workspace/index", params={"ws": wid, "limit": "1"}, timeout=15
        )
    except Exception:  # noqa: BLE001 -- not seen: the caller keeps the workspace
        return None, False
    if r.status_code in _REFUSED:
        return frozenset(), True
    if r.status_code != 200:
        return None, False
    try:
        manifest = (r.json().get("data") or {}).get("manifest")
    except ValueError:
        return None, False
    if not isinstance(manifest, dict):
        return None, False
    kinds = manifest.get("objectTypes") or []
    return frozenset(k["namespace"] for k in kinds if isinstance(k, dict) and isinstance(k.get("namespace"), str)), True


def holdings(agent: str, *, fresh: bool = False) -> Holdings:
    """The agent's scan: every member workspace and the namespaces its manifest declares. Kept for
    CACHE_SECONDS; `fresh=True` reads again."""
    with _CACHE_LOCK:
        kept = _CACHE.get(agent)
    if kept is not None and not fresh and time.monotonic() - kept.at < CACHE_SECONDS:
        return kept
    started = time.monotonic()
    pairs, complete = member_workspaces(agent)
    seen = _parallel(lambda p: _declared(agent, p), pairs)
    out = Holdings(agent=agent, at=time.monotonic(), complete=complete, workspaces_seen=len(pairs))
    unseen = 0
    for pair, (declared, ok) in zip(pairs, seen, strict=True):
        out.spaces[pair] = declared
        if not ok:
            unseen += 1
    if unseen:
        out.complete = False
    print(
        f"[{agent}] contract workspaces: read {len(pairs)} member workspace manifest(s) in "
        f"{time.monotonic() - started:.1f}s"
        + (f"; {unseen} could not be read and are kept" if unseen else "")
        + ("" if complete else "; the organism list did not answer"),
        file=sys.stderr,
    )
    with _CACHE_LOCK:
        _CACHE[agent] = out
    return out


def _namespaces(contract: dict, *, records_only: bool) -> set[str]:
    return {
        s["namespace"]
        for s in contract.get("spaces") or []
        if s.get("namespace") and (not records_only or s.get("mode") == "records")
    }


def contract_pairs(agent: str, contract: dict) -> list[tuple[str, str]]:
    """The (organism_id, ws) pairs whose manifest declares one of `contract`'s spaces, in discovery order.

    What a contract module's discovery pass (`process_*(targets=None)`) scans in place of every member
    workspace. It still runs its own engagement gate (`engagements.engaged_pairs`) on these: that read is
    fresh on purpose, so a Retire takes effect on the next pass, and it is a few reads now, not 141."""
    wanted = _namespaces(contract, records_only=False)
    return [pair for pair, _ in holdings(agent).holding(wanted)]


def record_spaces(agent: str, *contracts: dict) -> list[dict]:
    """The subscription list for `listen_for=("records",)`: one {organism_id, ws, space} per workspace
    and RECORD namespace of the given contracts that the workspace's manifest declares, without the
    workspaces where the agent has been retired from that contract (`engagements.engaged_pairs`, which
    names each one). `space` is the namespace, what the node matches in record keys."""
    from crewaimeat.engagements import engaged_pairs

    held = holdings(agent)
    out: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    kept_ws: set[tuple[str, str]] = set()
    for contract in contracts:
        wanted = _namespaces(contract, records_only=True)
        found = held.holding(wanted)
        if not found:
            continue
        engaged = set(engaged_pairs(agent, [pair for pair, _ in found], contract=contract.get("id") or ""))
        for pair, namespaces in found:
            if pair not in engaged:
                continue
            for ns in sorted(namespaces):
                key = (pair[0], pair[1], ns)
                if key not in seen:
                    seen.add(key)
                    kept_ws.add(pair)
                    out.append({"organism_id": pair[0], "ws": pair[1], "space": ns})
    names = sorted({ns for c in contracts for ns in _namespaces(c, records_only=True)})
    print(
        f"[{agent}] contract workspaces: {len(kept_ws)} of {held.workspaces_seen} member workspace(s) hold "
        f"{', '.join(names) or 'no record space'}; subscribing {len(out)} record space(s)",
        file=sys.stderr,
    )
    with _CACHE_LOCK:
        _SUBSCRIBED[agent] = list(out)
    return out


def _current_subscription(agent: str) -> list[dict] | None:
    """The record spaces the connector holds for `agent`, as this process or its spawner note knows
    them; None when neither does."""
    with _CACHE_LOCK:
        if agent in _SUBSCRIBED:
            return list(_SUBSCRIBED[agent])
    from crewaimeat import spawn_state

    who = os.environ.get(spawn_state.SPAWN_AGENT_ENV)
    note = spawn_state.read_json(spawn_state.subscribed_file(who)) if who else None
    spaces = (note or {}).get("spaces")
    return [s for s in spaces if isinstance(s, dict)] if isinstance(spaces, list) else None


def subscribe_adopted(agent: str, contract: dict, organism_id: str, ws: str) -> str:
    """After `contract` was adopted into (organism_id, ws): add its record spaces there to the agent's
    subscription now, and drop the kept scan. Returns one line for the adoption's report.

    WITHOUT THIS THE FIRST REQUEST WAITED FOR A RESTART. The subscription is made at a worker's start,
    from the workspaces whose manifest declares the contract, and the adoption happens inside a run, so
    a request written into the new workspace woke nobody until the next worker start. The connector
    replaces the agent's whole list on /local/subscribe, so the list sent is the one it already holds
    plus the new spaces; when that list is not known here, nothing is sent (sending only the new
    spaces would drop the others)."""
    forget(agent)
    new = [
        {"organism_id": organism_id, "ws": ws, "space": ns} for ns in sorted(_namespaces(contract, records_only=True))
    ]
    if not new:
        return "no record space to subscribe"
    current = _current_subscription(agent)
    if current is None:
        return "not subscribed now (this run's subscription is not known here); the next worker start subscribes it"
    have = {(s.get("organism_id"), s.get("ws"), s.get("space")) for s in current}
    added = [s for s in new if (s["organism_id"], s["ws"], s["space"]) not in have]
    if not added:
        return "already subscribed"
    from crewaimeat.aimeat_crew import _serve_api

    api = _serve_api()
    if api is None:
        return "not subscribed now (no serve daemon); the next worker start subscribes it"
    base, session = api
    spaces = current + added
    try:
        r = session.post(
            f"{base}/local/subscribe", json={"spaces": spaces}, headers={"X-Aimeat-Agent": agent}, timeout=10
        )
        got = (r.json().get("data") or {}).get("subscribed") if r.status_code == 200 else None
    except Exception as exc:  # noqa: BLE001 -- reported in the adoption's line; the next start subscribes it
        return f"not subscribed now ({exc}); the next worker start subscribes it"
    if got != len(spaces):
        return (
            f"not subscribed now (the connector answered {r.status_code}, {got}); the next worker start subscribes it"
        )
    with _CACHE_LOCK:
        _SUBSCRIBED[agent] = spaces
    from crewaimeat import spawn_state

    who = os.environ.get(spawn_state.SPAWN_AGENT_ENV)
    if who:
        note = spawn_state.read_json(spawn_state.subscribed_file(who))
        try:
            spawn_state.note_subscribed(spaces, listen=(note or {}).get("listen"))
        except OSError:
            pass  # the note is the spawner's hint; the subscription itself is made
    return f"subscribed {len(added)} record space(s) now ({len(spaces)} in all)"
