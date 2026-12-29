"""Answer the node's `crew.validate` and `crew.try` — the two buttons in the Crew tab.

The Crew tab has to tell a person whether their definition is valid, and let them run it once before
publishing. Both answers can only come from HERE: `validate_crew_doc` is the one validator (a second
one in JS would drift and hand out green lights for definitions that fail at run time), and a trial
has to build the real crew with the real tools.

THE TRANSPORT IS NOT OURS. The node asks over the connector tunnel's server-initiated `invoke` frame,
and `aimeat-crewai>=0.22.0` serves that queue: `run_crew_daemon(on_invoke=...)` polls from the moment
the agent starts, runs handlers in a small pool, answers HANDLER_ERROR when one raises, and reports
an older serve daemon once instead of spinning on 404s. This module wrote all of that by hand for a
day and it is deleted: the package's version polls from startup for the same reason (the daemon
answers the node NO_HANDLER for an agent nobody has polled in 90 s) and is BETTER, because a
minutes-long `crew.try` runs in the pool instead of blocking the `crew.validate` behind it.

What stays here is the part the package cannot know: what a crewaimeat definition means. `handle()`
is that, and `CrewSpec.on_invoke` is where it plugs in.

A TRIAL LEAVES NOTHING BEHIND. No task, no memory write, no offer — the same promise `crewaimeat try`
makes, because it is the same code path. The node holds the result in memory for a quarter of an hour
and never stores it.

FAILURE IS AN ANSWER TOO. Every capability replies — a build that raises, a model that errors, an
unknown capability — because a button that spins forever is worse than one that says why.
"""

from __future__ import annotations

import time
from typing import Any

# The node's own ceilings (spec: validate 30 s, try AIMEAT_CREW_TRY_TIMEOUT_MS, default 5 min). Ours
# are the same numbers seen from this side: a reply the node has stopped waiting for is wasted work.
_POLL_WAIT_MS = 25_000  # long-poll; the daemon answers 204 when nothing arrives
_RETRY_S = 5.0  # after a transport error, before parking again
_CAPABILITIES = ("crew.validate", "crew.try", "crew.menu")


def handle(capability: str, payload: dict, *, agent_name: str) -> tuple[bool, dict]:
    """Answer one invoke. Returns `(ok, result)` exactly as the daemon wants to post it back.

    Pure apart from the model call inside `crew.try`, so the whole contract is unit-testable without
    a node: the transport is somebody else's problem, this is the meaning.
    """
    # WHAT THIS RUNTIME OFFERS, asked rather than copied. The node kept its own hand-written list of
    # tool names and its own idea of which models exist, and both drifted: measured 2026-09-08, the
    # Crew tab offered ten tools where TOOL_REGISTRY resolved twelve, so two real tools could not be
    # picked. A list the node does not own can only ever be behind, so it asks. Takes no `doc`, which
    # is why it is answered before the doc check below.
    if capability == "crew.menu":
        from crewaimeat.agent_scopes import FIELD_NEEDS, SELECTOR_NEEDS, SPEC, runtime_scopes, tool_need
        from crewaimeat.crew_def import BROWSER_TOOL, TOOL_PURPOSES, offered_tools
        from crewaimeat.llm import available_models, known_profiles
        from crewaimeat.llm_choice import default_is_node_road
        from crewaimeat.runtime_features import BROWSER_FEATURE, denied_tools, features, tool_denied

        honoured = features()
        # A tool this computer cannot run is not offered: the browser needs a browser installed here,
        # and a definition given one on a computer without it would only ever answer "could not run".
        # Nor is one its owner switched off here (CREW_TOOLS_DENY): the validator refuses it.
        offered = [n for n in sorted(offered_tools()) if n != BROWSER_TOOL or BROWSER_FEATURE in honoured]
        # EACH TOOL'S WORDS, so the node can add a definition's permissions up itself: required_scopes, then
        # every tool's `scopes`, then `field_scopes` for the fields the definition sets. The same rows
        # `crewaimeat scopes` prints (agent_scopes.TOOL_NEEDS); a tool with no row raises here, and
        # tests/test_agent_scopes.py fails before such a tool ships.
        tools = [_tool_row(name, TOOL_PURPOSES.get(name, ""), tool_need(name)) for name in offered]
        return True, {
            "spec": "aimeat.crew-menu/1",
            "tools": tools + [row for row in _decide_rule_rows(agent_name) if not tool_denied(row["id"])],
            "scopes_spec": SPEC,
            # `mcp:<server>`, `function:<id>`, `decide:<rule>`: the head's words, whatever the selector names.
            "selector_tools": {
                head: {"scopes": list(row.scopes), "because": row.why}
                for head, row in SELECTOR_NEEDS.items()
                if head not in denied_tools()  # one denied selector leaves the others usable
            },
            "field_scopes": {f: {"scopes": list(row.scopes), "because": row.why} for f, row in FIELD_NEEDS.items()},
            "llm": {"profiles": known_profiles(), "models": available_models()},
            # What EVERY agent this runtime runs writes with, whatever its job -- so a proposer reads it
            # from the runtime instead of the node's guidance carrying a copy that can fall behind. Measured
            # 2026-10-02: a proposal holding memory:read alone failed its first run on its deliverable write.
            # A NEW agent takes the owner's default road, so `ai:use` is in it when that default is the node.
            "required_scopes": runtime_scopes(node_road=default_is_node_road(agent_name)),
            # The definition fields this runtime acts on (runtime_features.features()). Asked for by the node's
            # new-agent page 2026-10-12: an older runtime ignores `record_spaces`, and an agent made
            # with it there would never be woken, with nothing on any screen to say why.
            "features": list(honoured),
        }

    doc = payload.get("doc") if isinstance(payload, dict) else None
    if not isinstance(doc, dict):
        return False, {"code": "BAD_INPUT", "message": "input.doc must be the crew definition object"}

    if capability == "crew.validate":
        from crewaimeat.crew_def import validate_crew_doc

        return True, {"errors": validate_crew_doc(doc)}

    if capability == "crew.try":
        from crewaimeat.crew_def import validate_crew_doc

        errors = validate_crew_doc(doc)
        if errors:
            # Running an invalid definition would fail somewhere deep in crewai with a worse message
            # than the one the validator already has.
            return False, {"code": "INVALID", "message": "; ".join(errors), "errors": errors}
        prompt = str((payload or {}).get("prompt") or "").strip()
        if not prompt:
            return False, {"code": "BAD_INPUT", "message": "input.prompt is required to run a trial"}
        return _run_trial(doc, prompt, agent_name=agent_name)

    return False, {"code": "UNKNOWN_CAPABILITY", "message": f"{capability!r} is not one of {list(_CAPABILITIES)}"}


def _tool_row(tool_id: str, purpose: str, need) -> dict:
    """One `crew.menu` tool row with its node words. A tool the permission table has no row for is a
    bug that would let the node approve an agent short of a word, so it raises instead of sending []."""
    if need is None:
        raise KeyError(f"no permission row for the tool {tool_id!r}: add it to agent_scopes.TOOL_NEEDS")
    return {"id": tool_id, "purpose": purpose, "scopes": list(need.scopes), "scopes_because": need.why}


def _decide_rule_rows(agent_name: str) -> list[dict]:
    """One `decide:<ruleId>` row per DECISION RULE the owner allows this agent, for the Crew tab.

    ASKED, NOT LISTED, for the same reason the rest of this menu is: these rows cannot live in
    TOOL_REGISTRY. A rule is the OWNER's -- written on their node, named by them, different for
    every owner and changed whenever they like -- so any list compiled here would be a copy of
    somebody else's vocabulary, which is the drift this whole capability exists to end. The runtime
    holds the agent's own credential, so it is the one thing that can answer "which rules may THIS
    agent run" truthfully.

    The purpose line is the owner's own words: the rule's title and what they said it decides. That
    is what a person picking a tool in the Crew tab needs to read, and nothing here can write it
    better than they did.

    DEGRADES RATHER THAN FAILS, and this is the one place in the decide work where that is right.
    The menu's job is to let a person pick a tool; a node that cannot be reached, an owner with no
    TypeSafe key, or a runtime older than the decide doors must cost the DECISION rows and nothing
    else. Failing the whole invoke would empty the picker of memory, web and every other tool over a
    feature the owner may not even use -- and the node's own fallback would then serve its stale
    copy of the list, which is exactly what asking was meant to replace. The reason is printed, so a
    missing group is never silent.
    """
    try:
        from aimeat_crewai.decide import rules as _decide_rules
    except ImportError:
        # Below aimeat-crewai 0.27.0. The `decide` row itself still resolves (crew_def names the
        # version in its own refusal); only the per-rule rows are missing.
        return []
    try:
        allowed = _decide_rules(agent_name=agent_name)
    except Exception as exc:  # noqa: BLE001 -- every reason is the same answer here: no rule rows
        print(f"[crew.menu:{agent_name}] decision rules not listed: {exc}")
        return []
    from crewaimeat.agent_scopes import tool_need

    rows: list[dict] = []
    for r in allowed:
        rule_id = str(r.get("id") or "").strip()
        if not rule_id:
            continue
        title = str(r.get("title") or rule_id).strip()
        decides = str(r.get("decides") or "").strip()
        rows.append(
            _tool_row(
                f"decide:{rule_id}",
                f"{title} — decides {decides}" if decides else title,
                tool_need(f"decide:{rule_id}"),
            )
        )
    return rows


def _run_trial(doc: dict, prompt: str, *, agent_name: str) -> tuple[bool, dict]:
    """Build the crew and run it ONCE. The identity is this agent's own — the invoke arrived on its
    tunnel — so the definition under trial may use node tools without borrowing anybody."""
    from crewai import Crew, Process

    from crewaimeat.aimeat_crew import BuildContext, _now_context
    from crewaimeat.crew_def import build_domain_from_json
    from crewaimeat.llm import get_llm, resolved_model

    started = time.monotonic()
    try:
        llm = get_llm(
            for_tool_use=bool(any((a or {}).get("tools") for a in doc.get("agents") or [])),
            temperature=doc.get("temperature"),
            agent_name=agent_name,
        )
        # The trial runs the DOCUMENT's crew under THIS agent's credentials: the tools must call the
        # node as somebody, and the only identity we may use is the one the invoke came in on.
        ctx = BuildContext(
            task={"id": "crew.try", "title": "trial", "description": prompt},
            prompt=prompt,
            llm=llm,
            today=_now_context(),
            directives="",
        )
        agents, tasks = build_domain_from_json(dict(doc, agent_name=agent_name), ctx)
        crew = Crew(
            agents=agents,
            tasks=tasks,
            process=Process.hierarchical if doc.get("process") == "hierarchical" else Process.sequential,
            verbose=False,
        )
        output = str(crew.kickoff())
        if ctx.tool_limits is not None:
            output = ctx.tool_limits.under(output)
    except Exception as exc:  # noqa: BLE001 — the failure IS the answer; a spinning button is worse
        return False, {
            "code": "TRIAL_FAILED",
            "message": f"{type(exc).__name__}: {exc}",
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    return True, {
        "output": output,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "model": resolved_model(llm),
    }


def on_invoke(capability: str, payload: Any, invoke: dict | None = None) -> tuple[bool, dict]:
    """`CrewSpec.on_invoke` adapter — the package's handler signature, our meaning.

    `(capability, input, invoke) -> (ok, result)`. The agent name comes from the frame rather than a
    closure: the daemon serves one agent per listener, and reading it from the frame keeps this a
    plain function that the fleet can pass straight through.
    """
    agent_name = str((invoke or {}).get("agent") or "")
    return handle(capability, payload if isinstance(payload, dict) else {}, agent_name=agent_name)
