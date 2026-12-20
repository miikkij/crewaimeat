"""A node-defined agent with no definition yet WAITS for one, and the Crew tab can still reach it.

Found by following the README on a fresh computer: `crewaimeat new-json-agent` wrote the loader, the
agent was registered, and the fleet host restarted the loader five times on "holds no crew
definition". Nothing polled the agent's invoke queue, so the Crew tab's Validate answered
CREW_RUNTIME_MISSING, and Publish needs a validation: the first definition could never be published.

No node and no model: the registry read, the node calls and `run_crew` are stubbed, so every
assertion is about what the runtime decides.
"""

from __future__ import annotations

import json
import os
import threading
from types import SimpleNamespace

import pytest

import crewaimeat.json_agent as ja
from crewaimeat import lifecycle

DOC = {
    "agent_name": "node-agent",
    "agents": [{"name": "w", "role": "Writer", "goal": "Answer", "backstory": "Plainly."}],
    "tasks": [{"id": "t", "agent": "w", "description": "Do:\n{{ctx.prompt}}", "expected_output": "A line."}],
}


@pytest.fixture
def node(monkeypatch, tmp_path):
    """The registry key answers `value` (None = empty); `writes` records the node calls."""
    state: dict = {"value": None, "writes": [], "released": []}

    monkeypatch.setattr(ja, "read_owner_key_strict", lambda agent, key, **_kw: state["value"])
    monkeypatch.setattr(
        "crewaimeat.aimeat_crew._aimeat_call",
        lambda a, tool, payload, **_kw: state["writes"].append({"agent": a, "tool": tool, **payload}) or {"ok": True},
    )
    monkeypatch.setattr("crewaimeat.forge._project_root", lambda: tmp_path)  # nothing staged on disk
    monkeypatch.setattr("crewaimeat.llm_choice.publish_catalog", lambda agent: None)
    monkeypatch.setattr(
        "crewaimeat.aimeat_crew._release_single_instance",
        lambda name: state["released"].append(name),
        raising=False,
    )
    return state


def _publish(node):
    node["value"] = {"version": 1, "agent_name": DOC["agent_name"], "doc": DOC, "revision": 1}


def _runs(monkeypatch, *steps):
    """Stub `run_crew`: the n-th start calls steps[n](spec). Returns the specs it was given."""
    specs: list = []

    def _run_crew(spec):
        specs.append(spec)
        if len(specs) <= len(steps) and steps[len(specs) - 1] is not None:
            steps[len(specs) - 1](spec)

    monkeypatch.setattr("crewaimeat.aimeat_crew.run_crew", _run_crew)
    return specs


def test_an_agent_with_no_definition_starts_and_answers_the_crew_tab(node, monkeypatch):
    """THE DEFECT. It raised before any daemon started, so nothing answered crew.validate."""
    from crewaimeat.crew_invoke import on_invoke

    specs = _runs(monkeypatch)
    ja.run_json_agent("node-agent")  # no CrewDocError

    assert len(specs) == 1
    spec = specs[0]
    assert spec.on_invoke is on_invoke, "Validate, Try and the menu are answered while it waits"
    assert "records" in tuple(spec.listen_for), "the publish wake (crew.def_updated) comes on the records queue"
    assert spec.stop_event is not None
    status = [w for w in node["writes"] if w["key"] == ja.runtime_key("node-agent")]
    assert status and status[-1]["value"]["ok"] is False
    assert "not yet defined" in status[-1]["value"]["errors"][0], "the Crew tab says why it does no work"


def test_a_task_that_arrives_before_the_definition_is_failed_in_code(node, monkeypatch):
    specs = _runs(monkeypatch)
    ja.run_json_agent("node-agent")

    agents, tasks = specs[0].build_domain(SimpleNamespace(task={"id": "task-1"}, prompt="hi"))

    assert (agents, tasks) == ([], []), "no domain task, so no model runs"
    failed, message = lifecycle.take_outcome("task-1")
    assert failed is True and "not yet defined" in message
    assert not specs[0].stop_event.is_set(), "still nothing to start on"


def test_the_publish_wake_starts_the_agent_on_its_definition_without_a_restart(node, monkeypatch):
    def _published_while_waiting(spec):
        _publish(node)
        spec.on_record({"type": "crew.def_updated"})
        assert spec.stop_event.is_set(), "the waiting daemon is asked to end"

    specs = _runs(monkeypatch, _published_while_waiting)
    ja.run_json_agent("node-agent")

    assert len(specs) == 2, "it started again, in the same call, on the definition"
    full = specs[1]
    assert full.task_scope is True and full.on_invoke is not None
    assert node["released"] == ["node-agent"], "its own lock is given back before the second start"
    status = [w["value"] for w in node["writes"] if w["key"] == ja.runtime_key("node-agent")]
    assert status[-1]["ok"] is True and status[-1]["revision"] == 1


def test_a_publish_alone_starts_the_waiting_agent(node, monkeypatch):
    """THE WSL PROOF: publish answered revision 1 and the waiting agent logged nothing until a task.
    aimeat-crewai drains the record queue only for an agent with record spaces, so the connector's
    `crew.def_updated` stayed there; the runtime takes it on its idle cycle."""
    queue: list = []
    monkeypatch.setattr(ja, "drain_record_queue", lambda agent: [queue.pop(0)] if queue else [])

    def _publish_and_idle(spec):
        assert spec.record_spaces in (None, [], ()), "a waiting agent subscribes no space"
        spec.idle_hook()  # an idle cycle with nothing on the queue
        assert not spec.stop_event.is_set()
        _publish(node)
        queue.append({"type": "crew.def_updated", "agent_name": "node-agent"})
        spec.idle_hook()  # the cycle the connector's wake starts
        assert spec.stop_event.is_set(), "the publish ended the wait with no task"

    specs = _runs(monkeypatch, _publish_and_idle)
    ja.run_json_agent("node-agent")
    assert len(specs) == 2 and specs[0].idle_hook_seconds == 0


def test_a_defined_agent_without_record_spaces_takes_the_publish_wake_too(node, monkeypatch):
    """The same queue, after the start: the Crew tab's 'loaded revision' follows a publish at once."""
    _publish(node)
    queue: list = []
    monkeypatch.setattr(ja, "drain_record_queue", lambda agent: [queue.pop(0)] if queue else [])
    specs = _runs(monkeypatch)
    ja.run_json_agent("node-agent")

    node["value"] = {"version": 1, "agent_name": "node-agent", "doc": {**DOC, "temperature": 0.2}, "revision": 2}
    queue.append({"type": "crew.def_updated"})
    specs[0].idle_hook()
    status = [w["value"] for w in node["writes"] if w["key"] == ja.runtime_key("node-agent")]
    assert status[-1]["ok"] is True and status[-1]["revision"] == 2


def test_the_record_queue_is_read_from_the_connector_until_it_is_empty(monkeypatch):
    calls: list = []
    events = [{"type": "crew.def_updated"}, {"type": "workspace.record"}]

    class _Resp:
        def __init__(self, event):
            self.status_code = 200 if event else 204
            self._event = event

        def json(self):
            return {"data": {"event": self._event}}

    class _Session:
        def get(self, url, params=None, timeout=None):
            calls.append((url, dict(params or {})))
            return _Resp(events.pop(0) if events else None)

    monkeypatch.setattr("crewaimeat.aimeat_crew._serve_api", lambda: ("http://127.0.0.1:9", _Session()))
    got = ja.drain_record_queue("node-agent#alice@node-1")
    assert [e["type"] for e in got] == ["crew.def_updated", "workspace.record"]
    assert calls[0] == ("http://127.0.0.1:9/local/records/next", {"wait": 0, "agent": "node-agent#alice@node-1"})
    assert len(calls) == 3, "it stops at the first empty answer"


def test_another_record_or_a_wake_with_nothing_published_keeps_it_waiting(node, monkeypatch):
    def _noise(spec):
        spec.on_record({"type": "workspace.record"})
        spec.on_record({"type": "crew.def_updated"})  # the key is still empty
        assert not spec.stop_event.is_set()

    specs = _runs(monkeypatch, _noise)
    ja.run_json_agent("node-agent")
    assert len(specs) == 1


def test_a_task_that_finds_the_definition_is_built_from_it(node, monkeypatch):
    built: list = []
    monkeypatch.setattr(ja, "build_domain_from_json", lambda doc, ctx: built.append(doc) or (["a"], ["t"]))
    specs = _runs(monkeypatch)
    ja.run_json_agent("node-agent")

    _publish(node)
    assert specs[0].build_domain(SimpleNamespace(task={"id": "task-2"}, prompt="hi")) == (["a"], ["t"])
    assert built == [DOC] and specs[0].stop_event.is_set()
    assert lifecycle.take_outcome("task-2") is None, "a task that ran is not failed"


def test_the_hosts_stop_ends_the_wait_and_nothing_starts_again(node, monkeypatch):
    outer = threading.Event()

    def _host_stops(spec):
        outer.set()
        assert spec.stop_event.is_set(), "the host's handle ends the waiting daemon too"

    specs = _runs(monkeypatch, _host_stops)
    ja.run_json_agent("node-agent", stop_event=outer)
    assert len(specs) == 1


def test_one_spawned_cycle_stays_one_cycle(node, monkeypatch):
    def _published_in_the_cycle(spec):
        _publish(node)
        spec.on_record({"type": "crew.def_updated"})

    specs = _runs(monkeypatch, _published_in_the_cycle)
    ja.run_json_agent("node-agent", one_shot=True)
    assert len(specs) == 1 and specs[0].one_shot is True, "the next wake's worker starts on the definition"


def test_a_definition_that_does_not_validate_still_fails_loud(node, monkeypatch):
    from crewaimeat.crew_def import CrewDocError

    node["value"] = {**DOC, "temperature": 9}
    _runs(monkeypatch)
    with pytest.raises(CrewDocError):
        ja.run_json_agent("node-agent")


def test_the_lock_can_be_taken_again_in_the_same_process_after_release(tmp_path, monkeypatch):
    """Why `_release_single_instance` exists: the lock is per open file, so this process cannot take
    the agent's lock a second time while it holds the first handle."""
    from crewaimeat import aimeat_crew

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(aimeat_crew, "_SINGLE_INSTANCE_HANDLES", [])
    assert aimeat_crew._acquire_single_instance("lock-agent") is True
    assert aimeat_crew._acquire_single_instance("lock-agent") is False
    aimeat_crew._release_single_instance("lock-agent")
    assert aimeat_crew._acquire_single_instance("lock-agent") is True
    aimeat_crew._release_single_instance("lock-agent")
    aimeat_crew._release_single_instance("not-held")  # a lock it does not hold is left alone
    assert os.path.isdir(tmp_path / "logs" / ".locks")


def test_a_failed_publish_never_says_published(tmp_path, monkeypatch, capsys):
    """`crewaimeat publish` printed "FAILED to publish ..." and then "Published as 'x'." on one run."""
    from crewaimeat import crew_publish

    path = tmp_path / "def.json"
    path.write_text(json.dumps(DOC), encoding="utf-8")
    monkeypatch.setattr(
        "crewaimeat.crew_registry.publish_crew_def_live",
        lambda doc, agent: (False, "crews.registry.node-agent", "FAILED to publish 'node-agent' through the node"),
    )

    assert crew_publish.cmd_publish(str(path), "node-agent", public=False) == 1
    out = capsys.readouterr()
    assert "Published" not in out.err + out.out
    assert "Nothing was published" in out.err
