"""The permissions an agent asks for at approval.

Three traps these tests hold shut, each one found by reading the node rather than the wish:

  --scopes REPLACES the node's default for a NEW agent (device-auth.ts v1.9.0), so a request that named
    only what the scaffold needs beyond the defaults would approve an agent with no memory access;
  on a RE-approval it replaces what the agent holds, so asking again would cut an agent the owner gave
    `*` down to this list -- forge asks only when it has no credential for the agent yet;
  forge_catalog declared `schedule` and `generator`, which are not scopes the node knows at all.
"""

from __future__ import annotations

import re

from crewaimeat import agent_scopes, forge_catalog

# The shape of every scope word the node's routes check (`requireScope('memory:write')`, ...).
_SCOPE_WORD = re.compile(r"^[a-z]+:[a-z-]+$")


def test_the_request_starts_with_the_node_defaults():
    asked = agent_scopes.requested_scopes()
    assert asked[:4] == ["memory:read", "memory:write", "memory:delete", "catalogue:read"], (
        "without these a NEW agent is approved with no memory access, where every deliverable goes"
    )
    assert set(agent_scopes.REQUIRED_SCOPES) <= set(asked)


def test_extra_scopes_are_appended_once():
    asked = agent_scopes.requested_scopes(["app:write", "task:write", " app:write ", ""])
    assert asked.count("task:write") == 1
    assert asked.count("app:write") == 1 and asked[-2:] == ["app:write", "task:write"]
    assert "" not in asked


def test_the_argv_is_one_flag_and_one_comma_list():
    args = agent_scopes.scopes_args(["app:write"])
    assert args[0] == "--scopes"
    assert args[1].split(",") == agent_scopes.requested_scopes(["app:write"])


def test_every_scope_asked_for_is_a_word_the_node_knows_the_shape_of():
    for s in agent_scopes.requested_scopes():
        assert _SCOPE_WORD.match(s), s


def test_every_catalog_capability_declares_real_scope_words():
    # `schedule` and `generator` were here: labels, not scopes. The node grants neither, and a node whose
    # operator restricted the maximum would have refused the whole registration over them.
    for cap in forge_catalog.CATALOG:
        for s in cap.scopes:
            assert _SCOPE_WORD.match(s), f"{cap.id} declares {s!r}, which is not a node scope"


def test_the_scopes_a_forged_crew_asks_for_come_from_the_tools_it_wired():
    # forge_catalog's own reader of a forge-emitted `_tools(ctx)` block, the authoritative record of what
    # the crew wired; registration turns those capabilities into the scopes they need.
    source = forge_catalog.emit_tools_function("schedule")[0]
    wired = forge_catalog.capabilities_in_source(source)
    assert wired == ["schedule"], wired
    assert forge_catalog.required_scopes(wired) == ["workflow:read", "task:write"]
    assert forge_catalog.capabilities_in_source("AGENT_NAME = 'x'\n") == []


def test_a_run_of_every_agent_needs_nothing_beyond_the_defaults():
    # Measured against the routes a run calls (aimeat-protocol main, 2026-10-02): the deliverable is a
    # memory write (a default), the agent's own tags, capabilities, runtime and tasks take no word.
    # agent:write in particular: the word that lets an agent approve a new agent by itself.
    assert agent_scopes.REQUIRED_SCOPES == ()
    assert "agent:write" not in agent_scopes.requested_scopes()
    # memory:read since 2026-12-20: every run reads the owner's model choice and its own records, and the
    # node gives the word to every proposal itself (data/crew-runtime-scopes.ts).
    assert agent_scopes.runtime_scopes(node_road=False) == ["memory:read", "memory:write"]
    assert agent_scopes.runtime_scopes(node_road=True) == ["memory:read", "memory:write", "ai:use"]


def test_the_agency_builds_on_the_runtimes_list_and_names_what_its_features_call():
    from crewaimeat.aimeatagency import connect

    assert set(agent_scopes.REQUIRED_SCOPES) <= set(connect.REQUIRED_SCOPES)
    # schedules (POST/GET /v1/schedules) and costs (GET /v1/ledger/usage), made as every agent it manages
    assert set(connect.AGENCY_SCOPES) == {"task:write", "workflow:read", "wallet:read"}
    assert "agent:write" not in connect.REQUIRED_SCOPES


def test_an_old_bundled_connector_is_not_handed_an_option_it_would_refuse(monkeypatch):
    # An older CLI refuses an undeclared option, and then the whole registration fails. So the flow runs
    # as before and the state row tells the person to tick the scopes themselves.
    from crewaimeat.aimeatagency import connect, engine

    monkeypatch.setattr(engine, "bundled", lambda: True)
    monkeypatch.setattr(engine, "connector_version", lambda: "3.20.0")
    args, note = connect._scopes_argv()
    assert args == []
    assert note and "3.20.0" in note and "task:write" in note


def test_a_current_bundled_connector_asks_for_the_scopes(monkeypatch):
    from crewaimeat.aimeatagency import connect, engine

    monkeypatch.setattr(engine, "bundled", lambda: True)
    monkeypatch.setattr(engine, "connector_version", lambda: "3.21.0")
    args, note = connect._scopes_argv()
    assert args == agent_scopes.scopes_args(connect.AGENCY_SCOPES) and note is None


def test_the_machines_own_connector_asks_for_the_scopes(monkeypatch):
    from crewaimeat.aimeatagency import connect, engine

    monkeypatch.setattr(engine, "bundled", lambda: False)
    args, _note = connect._scopes_argv()
    assert args[0] == "--scopes"


# ── ONE ANSWER (suositus 05, 2026-12-20) ──────────────────────────────────────────────────────────
#
# agent_scopes.agent_needs is the one function every place that names an agent's permissions calls:
# crew.menu, the concierge's proposals, forge's registration and `crewaimeat scopes`, which a sold
# place's first start runs before any agent exists. Two promises are held here: the command and
# crew.menu give the same answer, and a tool with no permission row fails a test before it ships.

import json  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def test_every_tool_a_definition_can_name_has_a_permission_row():
    # THE GATE. A tool added to TOOL_REGISTRY without a row in agent_scopes.TOOL_NEEDS would reach a
    # proposal with no words and an agent approved short of the one its first call needs.
    from crewaimeat.crew_def import _SELECTOR_TOOLS, TOOL_REGISTRY

    assert agent_scopes.missing_rows(TOOL_REGISTRY) == []
    assert set(_SELECTOR_TOOLS) <= set(agent_scopes.SELECTOR_NEEDS)
    assert agent_scopes.missing_rows(c.id for c in forge_catalog.CATALOG) == []
    assert set(agent_scopes.PROPOSABLE_TOOL_IDS) <= set(TOOL_REGISTRY)


def test_a_new_tool_without_a_permission_row_fails(monkeypatch):
    # What the gate above catches, shown: a tool registered with no row is named by missing_rows, refused
    # by the command, and makes crew.menu raise rather than send the node an empty list for it.
    from crewaimeat import crew_def
    from crewaimeat import crew_invoke as ci

    monkeypatch.setitem(crew_def.TOOL_REGISTRY, "brand_new_tool", lambda agent_name, ctx: [])
    assert agent_scopes.missing_rows(crew_def.TOOL_REGISTRY) == ["brand_new_tool"]
    with pytest.raises(agent_scopes.UnknownTool):
        agent_scopes.agent_needs(tools=["brand_new_tool"], node_road=False)
    monkeypatch.setattr(ci, "_decide_rule_rows", lambda agent_name: [])
    with pytest.raises(KeyError, match="brand_new_tool"):
        ci.handle("crew.menu", {}, agent_name="node-agent")


def test_every_row_names_real_words_and_says_why():
    rows = {
        **agent_scopes.TOOL_NEEDS,
        **agent_scopes.SELECTOR_NEEDS,
        **agent_scopes.ROLE_NEEDS,
        **agent_scopes.FIELD_NEEDS,
    }
    for tid, row in rows.items():
        assert row.why.strip(), f"{tid} has no reason"
        assert len(set(row.scopes)) == len(row.scopes), f"{tid} names a word twice"
        for s in row.scopes:
            assert _SCOPE_WORD.match(s), f"{tid} names {s!r}"


def test_the_tool_modules_read_the_one_table():
    from crewaimeat import connections_tools, function_tools, mcp_tools, notify_tool, workspace_tools

    assert workspace_tools.READ_SCOPES is agent_scopes.TOOL_NEEDS["workspace"].scopes
    assert workspace_tools.WRITE_SCOPES is agent_scopes.TOOL_NEEDS["workspace_write"].scopes
    assert mcp_tools.USE_SCOPES is agent_scopes.TOOL_NEEDS["mcp"].scopes
    assert connections_tools.READ_SCOPES is agent_scopes.TOOL_NEEDS["connections"].scopes
    assert notify_tool.SCOPES is agent_scopes.TOOL_NEEDS["notify"].scopes
    assert function_tools.USE_SCOPES is agent_scopes.SELECTOR_NEEDS["function"].scopes
    assert forge_catalog.get("exchange").scopes == agent_scopes.TOOL_NEEDS["exchange"].scopes


def test_each_word_says_what_brought_it():
    needs = agent_scopes.agent_needs(tools=["dm", "workspace"], roles=["roster"], node_road=True, defaults=True)
    by = {(n.scope, n.source) for n in needs}
    assert ("memory:read", "default") in by and ("memory:read", "runtime") in by
    assert ("ai:use", "node-road") in by
    assert ("messages:read", "tool:dm") in by and ("organism:read", "tool:workspace") in by
    assert ("agent:read", "role:roster") in by
    assert agent_scopes.scope_list(needs).count("memory:read") == 1


def test_the_proposer_holds_every_word_a_proposal_may_ask_for_and_no_word_outside_the_wildcard():
    ceiling = set(agent_scopes.ROLE_NEEDS["proposer"].scopes)
    for tid in agent_scopes.PROPOSABLE_TOOL_IDS:
        assert set(agent_scopes.TOOL_NEEDS[tid].scopes) - agent_scopes.OUTSIDE_WILDCARD <= ceiling, tid
    assert not ceiling & agent_scopes.OUTSIDE_WILDCARD
    assert "ai:use" in ceiling, "a proposal onto the node road carries it"


def _run_command(*args: str) -> subprocess.CompletedProcess:
    # A child process, as a place's first start runs it, and it proves no crewai is imported on the way.
    code = (
        "import sys\n"
        "from crewaimeat.scaffold import main\n"
        f"rc = main({['scopes', *args]!r})\n"
        "assert not [m for m in sys.modules if m.split('.')[0] in ('crewai', 'litellm')], 'crewai imported'\n"
        "sys.exit(rc)\n"
    )
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)


def _menu_scopes(menu: dict, doc: dict) -> list[str]:
    """What the NODE would add up from crew.menu alone: required_scopes, each tool's row (a selector
    tool by its head), then the fields the definition sets."""
    rows = {t["id"]: t["scopes"] for t in menu["tools"]}
    out = list(menu["required_scopes"])
    for a in doc["agents"]:
        for t in a.get("tools") or []:
            words = rows.get(t)
            if words is None:
                words = menu["selector_tools"][t.split(":", 1)[0]]["scopes"]
            out += words
    if doc.get("record_spaces"):
        out += menu["field_scopes"]["record_spaces"]["scopes"]
    return list(dict.fromkeys(out))


DOC = {
    "agent_name": "proof-agent",
    "record_spaces": [{"organism_id": "o", "ws": "w", "space": "shared.requests"}],
    "listen_for": ["tasks", "records"],
    "agents": [
        {"role": "Reader", "goal": "g", "backstory": "b", "tools": ["workspace", "mcp:orders", "web"]},
        {
            "role": "Writer",
            "goal": "g",
            "backstory": "b",
            "tools": ["memory", "notify", "function:aifn:alice/sum", "exchange_bid"],
        },
    ],
    "tasks": [{"description": "{{ctx.prompt}}", "expected_output": "x", "agent": "Reader"}],
}


@pytest.mark.local_process
@pytest.mark.parametrize("road", ["node", "local"])
def test_the_command_and_crew_menu_give_the_same_answer(road, tmp_path, monkeypatch):
    from crewaimeat import crew_invoke as ci
    from crewaimeat import llm_choice

    path = tmp_path / "def.json"
    path.write_text(json.dumps(DOC), encoding="utf-8")
    done = _run_command("--def", str(path), "--road", road)
    assert done.returncode == 0, done.stderr
    printed = json.loads(done.stdout)
    assert printed["spec"] == agent_scopes.SPEC and printed["agent"] == "proof-agent"

    monkeypatch.setattr(llm_choice, "default_is_node_road", lambda agent: road == "node")
    monkeypatch.setattr(ci, "_decide_rule_rows", lambda agent_name: [])
    ok, menu = ci.handle("crew.menu", {}, agent_name="node-agent")
    assert ok
    assert printed["scopes"] == _menu_scopes(menu, DOC)
    sources = {r["from"] for n in printed["needs"] for r in n["reasons"]}
    assert ("node-road" in sources) is (road == "node"), "the road brings ai:use only on the node"
    assert "ai:use" in printed["scopes"], "the AI function's model call needs it on either road"
    assert "organism:read" in printed["scopes"], "record_spaces reads the space"
    assert printed["task_start_floor"] == ["exchange:write"], "the owner is told what holds every task"


@pytest.mark.local_process
def test_a_crew_files_tools_and_a_places_roles(tmp_path):
    done = _run_command("--crew", "concierge", "--road", "node", "--role", "roster", "--role", "anchor", "--defaults")
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["agent"] == "concierge"
    for word in (
        "storage:write",
        "messages:read",
        "messages:send",
        "agent:read",
        "ai:use",
        "organism:read",
        "agent:write",
    ):
        assert word in out["scopes"], word
    assert out["scopes"][: len(agent_scopes.NODE_DEFAULT_SCOPES)] == list(agent_scopes.NODE_DEFAULT_SCOPES)
    reasons = {n["scope"]: [r["from"] for r in n["reasons"]] for n in out["needs"]}
    assert "role:roster" in reasons["agent:read"] and "tool:delegate_dm" in reasons["agent:read"]

    wm = json.loads(_run_command("--crew", "workflow-manager", "--road", "local").stdout)
    assert {"agent:read", "task:write", "workflow:read", "messages:read"} <= set(wm["scopes"])
    assert "ai:use" not in wm["scopes"]


@pytest.mark.local_process
@pytest.mark.parametrize(
    "args, says",
    [
        (["--tools", "memory,no_such_tool", "--road", "node"], "no_such_tool"),
        (["--tools", "memory", "--road", "node", "--role", "janitor"], "role:janitor"),
        (["--crew", "news-fetcher", "--road", "local"], "declares no TOOLS"),
        (["--crew", "nobody-here", "--road", "local"], "no crew file"),
        (["--tools", "memory"], "--road"),
    ],
)
def test_a_question_the_table_cannot_answer_fails_with_nothing_on_stdout(args, says):
    # An empty list is not a list: a first start that wrote "[]" into a device-authorize would approve
    # the agent with the node's bare minimum and no word of why.
    done = _run_command(*args)
    assert done.returncode == 2
    assert done.stdout == ""
    assert says in done.stderr


def test_forge_registers_a_crew_with_the_words_its_tools_need(monkeypatch):
    from crewaimeat import forge

    monkeypatch.setattr(forge, "_project_root", lambda: ROOT)
    words = forge._crew_capability_scopes("workflow-manager")
    assert {"agent:read", "task:write", "workflow:read", "messages:read", "messages:send"} <= set(words)
    assert forge._crew_capability_scopes("news-fetcher") == [], "a crew that names nothing asks the defaults alone"
