"""What the owner of a computer switches off on it: CREW_TOOLS_DENY and CREW_DEFINITIONS_ONLY.

Both are off by default, and the last test of each half says that. No node, no model, no process.
"""

from __future__ import annotations

import copy
import json

import pytest

from crewaimeat import agent_manifest, concierge_propose, crew_def, crew_invoke, fleet_host, run_once, spawner
from crewaimeat import json_agent as ja
from crewaimeat import runtime_features as rf

DOC = {
    "agent_name": "node-agent",
    "agents": [{"name": "w", "role": "Writer", "goal": "Answer", "backstory": "Plainly.", "tools": ["memory"]}],
    "tasks": [{"id": "t", "agent": "w", "description": "Do:\n{{ctx.prompt}}", "expected_output": "A line."}],
}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(rf.TOOLS_DENY_ENV, raising=False)
    monkeypatch.delenv(rf.DEFINITIONS_ONLY_ENV, raising=False)
    monkeypatch.setattr("crewaimeat.llm_choice.default_is_node_road", lambda agent_name: False)
    monkeypatch.setattr(rf, "browser_installed", lambda: True)


def _doc_with(*tools: str) -> dict:
    doc = copy.deepcopy(DOC)
    doc["agents"][0]["tools"] = list(tools)
    return doc


# ── tools ─────────────────────────────────────────────────────────────────────────────────────────
def test_a_definition_with_a_denied_tool_is_refused_in_plain_words(monkeypatch):
    monkeypatch.setenv("CREW_TOOLS_DENY", " Stream_Record , app_build")
    ok, result = crew_invoke.handle("crew.validate", {"doc": _doc_with("memory", "stream_record")}, agent_name="a")
    assert ok is True
    [error] = result["errors"]
    assert "'stream_record' is switched off on this computer" in error and "CREW_TOOLS_DENY" in error
    assert "unknown tool" not in error
    assert crew_def.validate_crew_doc(_doc_with("memory")) == [], "another tool is not touched"


def test_a_denied_tool_does_not_resolve(monkeypatch):
    monkeypatch.setenv("CREW_TOOLS_DENY", "memory")
    assert crew_def.resolve_tool("memory") is None
    assert crew_def.resolve_tool("web") is not None


@pytest.mark.parametrize(
    ("deny", "refused", "allowed"),
    [
        ("mcp", ["mcp", "mcp:orders"], ["decide:sort"]),
        ("mcp:orders", ["mcp:orders", "mcp"], ["mcp:wiki"]),  # bare `mcp` would give `orders` too
        ("function", ["function:aifn:alice/rate"], ["mcp:wiki"]),
        ("exchange", ["exchange", "exchange_accept"], ["web"]),
        ("exchange_accept", ["exchange_accept", "exchange"], ["web"]),
        ("workspace", ["workspace", "workspace_write"], ["memory"]),
        ("workspace_write", ["workspace_write"], ["workspace"]),
    ],
)
def test_a_denied_tool_has_no_second_name(monkeypatch, deny, refused, allowed):
    monkeypatch.setenv("CREW_TOOLS_DENY", deny)
    assert [t for t in refused if rf.tool_denied(t)] == refused
    assert [t for t in refused if crew_def.resolve_tool(t) is not None] == []
    assert [t for t in allowed if rf.tool_denied(t)] == []


def _menu(monkeypatch) -> dict:
    import importlib

    decide = importlib.import_module("aimeat_crewai.decide")
    monkeypatch.setattr(decide, "rules", lambda agent_name=None, **kw: [{"id": "sort", "title": "Sort"}])
    ok, result = crew_invoke.handle("crew.menu", {}, agent_name="node-agent")
    assert ok is True
    return result


def test_the_menu_does_not_offer_a_denied_tool(monkeypatch):
    monkeypatch.setenv("CREW_TOOLS_DENY", "stream_record,decide,function,browser")
    menu = _menu(monkeypatch)
    ids = {t["id"] for t in menu["tools"]}
    assert "memory" in ids
    assert not ids & {"stream_record", "decide", "decide:sort", "browser"}
    assert set(menu["selector_tools"]) == {"mcp"}
    assert not {"ai_functions", "browser_domains"} & set(menu["features"])
    assert "stream_record" not in crew_def.render_tool_catalog()


def test_one_denied_server_leaves_the_others_in_the_menu(monkeypatch):
    monkeypatch.setenv("CREW_TOOLS_DENY", "mcp:orders")
    assert "mcp" in _menu(monkeypatch)["selector_tools"]


def test_the_concierge_does_not_propose_a_denied_tool(monkeypatch):
    tool = sorted(concierge_propose.PROPOSABLE_TOOLS)[0]
    monkeypatch.setenv("CREW_TOOLS_DENY", tool)
    reply = concierge_propose.propose(
        "concierge",
        name="helper",
        display_name="Helper",
        purpose="Answers questions about the garden.",
        instructions="Answer briefly.",
        tools=tool,
    )
    refused, offered = reply.split("The tools I can give:")
    assert tool in refused
    assert tool not in offered.split(";")[0].replace(" ", "").split(",")


def test_without_the_setting_the_menu_is_whole(monkeypatch):
    ids = {t["id"] for t in _menu(monkeypatch)["tools"]}
    assert set(crew_def.TOOL_REGISTRY) <= ids and "decide:sort" in ids
    assert rf.features() == (*rf.FEATURES, rf.BROWSER_FEATURE)


def test_a_name_that_is_no_tool_is_said(monkeypatch):
    """A spelling mistake leaves the tool open, so the spawner names it at its start."""
    monkeypatch.setenv("CREW_TOOLS_DENY", "stream-record,web,mcp:orders,function")
    [line] = spawner.policy_lines(spawner.Path("."))
    assert "web" in line and "no tool: stream-record" in line
    assert "mcp:orders" not in line.split("no tool:")[1]


# ── definitions only ──────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A folder with one Python crew that would leave a mark if it ran."""
    (tmp_path / "crews").mkdir()
    (tmp_path / "crews" / "writer_crew.py").write_text(
        'from pathlib import Path\n\nAGENT_NAME = "writer"\nRUN_MODE = "spawn"\nRUN_TIMEOUT_S = 60\n'
        "Path(__file__).with_name('ran').touch()\n\n"
        "def build_domain(ctx):\n    ...\n\n\ndef run():\n    ...\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / ".aimeat"))
    return tmp_path


@pytest.mark.parametrize("value", ["true", "1", "YES"])
def test_a_worker_runs_the_definition_and_never_the_file(repo, monkeypatch, value):
    monkeypatch.setenv("CREW_DEFINITIONS_ONLY", value)
    ran = []
    monkeypatch.setattr(run_once, "_run_node_backed", lambda agent, quiet=False: ran.append(agent) or 0)
    assert run_once.run_once("writer#alice@node", root=repo) == 0
    assert ran == ["writer#alice@node"]
    assert not (repo / "crews" / "ran").exists()


def test_the_spawner_and_the_host_read_no_crew_file(repo, monkeypatch):
    assert spawner.local_spawn_agents(repo) == ["writer"]
    assert [p.name for p in fleet_host._live_crew_files()] == ["writer_crew.py"]
    sp = spawner.Spawner(agents=["writer"], root=repo, spawn_fn=lambda *_: None, wake_fn=lambda *_: False)
    assert sp.run_timeout_for("writer") == 60

    monkeypatch.setenv("CREW_DEFINITIONS_ONLY", "true")
    assert spawner.local_spawn_agents(repo) == []
    assert fleet_host._live_crew_files() == []
    assert sp.run_timeout_for("writer") == float(sp.run_timeout_s), "the file's limit is not read either"
    [line] = spawner.policy_lines(repo)
    assert "CREW_DEFINITIONS_ONLY" in line and "writer_crew.py" in line


def test_an_agent_with_only_a_file_is_refused_with_the_reason(repo, monkeypatch):
    monkeypatch.setenv("CREW_DEFINITIONS_ONLY", "true")
    reason = ja.not_yet_defined("writer#alice@node")
    assert reason.startswith(ja.NOT_YET_DEFINED)
    assert "writer_crew.py" in reason and "CREW_DEFINITIONS_ONLY" in reason
    assert ja.not_yet_defined("other") == ja.NOT_YET_DEFINED


def test_a_staged_file_is_not_published_as_the_definition(repo, monkeypatch):
    """crew_defs/<name>.json is a file on the disk too: publishing it would turn it into a definition."""
    (repo / "crew_defs").mkdir()
    monkeypatch.setattr("crewaimeat.forge._project_root", lambda: repo)
    ja.staged_path("node-agent").write_text(json.dumps(DOC), encoding="utf-8")
    monkeypatch.setattr("crewaimeat.crew_registry.publish_crew_def", lambda *a, **k: pytest.fail("published"))
    monkeypatch.setenv("CREW_DEFINITIONS_ONLY", "true")
    assert ja.seed_from_staged("node-agent") is None


@pytest.mark.parametrize("value", ["", "false", "0", "no", "off"])
def test_the_setting_is_off_by_default_and_by_these_words(repo, monkeypatch, value):
    monkeypatch.setenv("CREW_DEFINITIONS_ONLY", value)
    assert [m.agent for m in agent_manifest.all_manifests(repo)] == ["writer"]
    assert agent_manifest.ignored_crew_file("writer", repo) is None
    assert spawner.policy_lines(repo) == []
