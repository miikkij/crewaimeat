"""The workspace tools turn a name into ids without listing every workspace again on every call.

The owner has 67 organisms on aimeat.io, and each call read their workspace lists one after another:
9-10 s before the read itself (measured 2026-12-22). The double refuses as the node did that day: an
organism the agent is not an active member of answers ACCESS_DENIED, which is normal and not a missing
answer, and the connector gives it as HTTP 400, the same as a fault."""

from __future__ import annotations

import json
import threading

import pytest

from crewaimeat import workspace_tools

REFUSED = {
    "ok": False,
    "error": {"code": "ACCESS_DENIED", "message": "Not an active member of this organism"},
    "http_status": 400,
}
DOWN = {"ok": False, "error": {"code": "TUNNEL_DOWN", "message": "No tunnel."}, "http_status": 400}


class Node:
    def __init__(self, *rows):
        self.orgs: dict[str, object] = {}
        for org, ws, name in rows:
            self.orgs.setdefault(org, []).append({"id": ws, "name": name})
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, agent, tool, payload, **kw):
        self.calls.append((tool, payload))
        if tool == "aimeat_organism_list":
            return None if self.orgs is None else {"organisms": [{"id": o, "name": o.title()} for o in self.orgs]}
        if tool == "aimeat_workspace_list":
            got = self.orgs[payload["organism_id"]]
            if isinstance(got, list):
                return {"workspaces": list(got)}
            return got if kw.get("return_error") else None
        if tool == "aimeat_workspace_read":
            return {"mode": "index", "ws": payload["ws"]}
        if tool == "aimeat_workspace_rows_append":
            return {"written": 1, "row_ids": ["r-1"]}
        raise AssertionError(f"unexpected tool {tool}")

    @property
    def scans(self) -> int:
        return sum(t == "aimeat_organism_list" for t, _ in self.calls)

    @property
    def opened(self) -> list[str]:
        return [p["ws"] for t, p in self.calls if t == "aimeat_workspace_read"]


@pytest.fixture
def tools(monkeypatch):
    def install(*rows, make=workspace_tools.make_workspace_tools):
        node = Node(*rows)
        monkeypatch.setattr(workspace_tools, "_aimeat_call", node)
        return node, {t.name: t for t in make("crm")}

    return install


def test_a_run_lists_the_workspaces_once(tools):
    node, t = tools(("o1", "ws-1", "CADENCE"), ("o2", "ws-2", "ORIGAMI"))
    for name in ("CADENCE", "cadence", "ws-2"):
        t["read_workspace"].run(workspace=name)
    assert node.scans == 1 and node.opened == ["ws-1", "ws-1", "ws-2"]


def test_the_list_a_model_just_read_is_the_one_its_next_call_uses(tools):
    node, t = tools(("o1", "ws-1", "CADENCE"))
    t["list_workspaces"].run()
    t["read_workspace"].run(workspace="CADENCE")
    assert node.scans == 1
    t["list_workspaces"].run()
    assert node.scans == 2, "asking for the list reads it"


def test_the_writing_tools_share_the_list_with_the_reading_ones(tools):
    node, t = tools(("o1", "ws-1", "CADENCE"), make=workspace_tools.make_workspace_write_tools)
    t["read_workspace"].run(workspace="CADENCE")
    out = t["append_workspace_rows"].run(workspace="CADENCE", space="mail", rows_json='[{"body": {"a": 1}}]')
    assert "Wrote 1 row(s)" in out and node.scans == 1


def test_two_sets_of_tools_do_not_share_a_list(tools):
    node, t = tools(("o1", "ws-1", "CADENCE"))
    other = {x.name: x for x in workspace_tools.make_workspace_tools("someone-else")}
    t["read_workspace"].run(workspace="CADENCE")
    other["read_workspace"].run(workspace="CADENCE")
    assert node.scans == 2


def test_a_workspace_made_during_the_run_is_found(tools):
    node, t = tools(("o1", "ws-1", "CADENCE demo"))
    t["read_workspace"].run(workspace="CADENCE demo")
    node.orgs["o1"].append({"id": "ws-2", "name": "CADENCE"})
    t["read_workspace"].run(workspace="CADENCE")
    assert node.opened == ["ws-1", "ws-2"], "a part of a kept name does not win over a new exact one"


def test_a_miss_reads_the_list_once_and_shows_it_whole(tools):
    node, t = tools(("o1", "ws-1", "CADENCE"), ("o2", "ws-2", "ORIGAMI"))
    out = t["read_workspace"].run(workspace="CADENCE", organism="O2")
    assert "no workspace 'CADENCE' here" in out and "CADENCE (workspace ws-1)" in out
    assert node.scans == 1 and node.opened == []


def test_a_kept_list_still_tells_two_of_one_name_apart(tools):
    node, t = tools(("o1", "ws-1", "CRM"), ("o2", "ws-2", "CRM"))
    assert "More than one workspace" in t["read_workspace"].run(workspace="CRM")
    t["read_workspace"].run(workspace="CRM", organism="O2")
    assert node.scans == 1 and node.opened == ["ws-2"]


def test_an_organism_that_refuses_is_normal_and_the_list_is_kept(tools):
    node, t = tools(("o1", "ws-1", "CADENCE"))
    node.orgs["o2"] = REFUSED
    t["read_workspace"].run(workspace="CADENCE")
    t["read_workspace"].run(workspace="CADENCE")
    assert node.scans == 1
    assert "no workspace 'X' here" in t["read_workspace"].run(workspace="X")


@pytest.mark.parametrize("answer", [None, DOWN, {"ok": False, "error": "no tunnel"}])
def test_a_list_that_is_not_whole_is_not_kept(tools, answer):
    """The organism that did not answer has a CADENCE too, so a kept list would write to the wrong one."""
    node, t = tools(("o1", "ws-1", "CADENCE"))
    node.orgs["o2"] = answer
    t["read_workspace"].run(workspace="CADENCE")
    node.orgs["o2"] = [{"id": "ws-2", "name": "CADENCE"}]
    assert "More than one workspace" in t["read_workspace"].run(workspace="CADENCE")


@pytest.mark.parametrize("answer", [None, DOWN, {"ok": False, "error": "no tunnel"}])
def test_a_miss_says_when_an_organism_did_not_answer(tools, answer):
    node, t = tools(("o1", "ws-1", "CADENCE"))
    node.orgs["o2"] = answer
    out = t["read_workspace"].run(workspace="ORIGAMI")
    assert "did not answer for every organism" in out and "There is no workspace" not in out


def test_no_list_of_organisms_is_not_an_empty_one(tools):
    node, t = tools()
    node.orgs = None
    assert "did not answer for every organism" in t["read_workspace"].run(workspace="CADENCE")


def test_a_list_is_not_used_past_its_time(tools, monkeypatch):
    node, t = tools(("o1", "ws-1", "CADENCE"))
    clock = [1000.0]
    monkeypatch.setattr(workspace_tools.time, "monotonic", lambda: clock[0])
    t["read_workspace"].run(workspace="CADENCE")
    clock[0] += workspace_tools.KEEP_SECONDS
    t["read_workspace"].run(workspace="CADENCE")
    assert node.scans == 1
    clock[0] += 1
    t["read_workspace"].run(workspace="CADENCE")
    assert node.scans == 2


def test_the_organisms_are_asked_side_by_side_and_keep_their_order(monkeypatch):
    """Two requests are in flight at once (the barrier breaks if they come one by one), and the answers
    come back in the node's order whichever is first."""
    together = threading.Barrier(2, timeout=5)

    def call(agent, tool, payload, **kw):
        if tool == "aimeat_organism_list":
            return {"organisms": [{"id": f"o{i}"} for i in range(4)]}
        together.wait()
        return {"workspaces": [{"id": f"ws-{payload['organism_id']}"}]}

    monkeypatch.setattr(workspace_tools, "_aimeat_call", call)
    assert [w["ws"] for w in workspace_tools.list_workspaces("crm")] == ["ws-o0", "ws-o1", "ws-o2", "ws-o3"]


def test_a_read_still_answers_with_the_nodes_own_content(tools):
    _node, t = tools(("o1", "ws-1", "CADENCE"))
    assert json.loads(t["read_workspace"].run(workspace="CADENCE"))["ws"] == "ws-1"
