"""One lent worker slot for the agent a waiting coordinator waits for.

Incident 2026-12-20: on a hosted Solo place SPAWN_MAX_WORKERS is 1, so a coordinator that delegates and
waits held the only slot, the agent it gave the work to stayed QUEUED behind it, the wait ran to its end
(1800 s, workflow-manager 3600 s) and the subtask was cancelled. The number stays the owner's; while a
running worker only waits, ONE more worker may run, and only the agent it waits for.

Deterministic: no node, no LLM, no process. The spawner half is driven through its own seams
(tests/test_spawner.py), the coordinator half through a faked node (tests/test_workflow_rerun.py).
"""

from __future__ import annotations

import pytest

from crewaimeat import spawn_state, workflow
from tests.test_spawner import make_spawner
from tests.test_workflow_rerun import COORD, KEY, Node


@pytest.fixture(autouse=True)
def _own_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "home"))
    for name in ("AIMEAT_SPAWN_RUN_ID", spawn_state.SPAWN_AGENT_ENV, spawn_state.LENT_SLOT_ENV):
        monkeypatch.delenv(name, raising=False)


def _waits(sp, waiter: str, *agents: str, run_id: str | None = None) -> None:
    """What the waiting worker leaves for the spawner."""
    spawn_state.write_json(
        spawn_state.waiting_file(waiter), {"run_id": run_id or sp.state[waiter].run_id, "agents": list(agents)}
    )


def _names(spawned) -> list[str]:
    return [s[0] for s in spawned]


# --- the spawner ------------------------------------------------------------------------------ #
def test_the_awaited_agent_gets_the_lent_slot_on_a_one_worker_place():
    sp, spawned = make_spawner(["coord", "worker"], max_workers=1)
    sp.on_wake("coord")
    sp.on_wake("worker")
    sp.reap()
    assert _names(spawned) == ["coord"]  # the coordinator is working, not waiting: nothing is lent
    _waits(sp, "coord", "worker")
    sp.reap()
    assert _names(spawned) == ["coord", "worker"]
    assert sp.snapshot()["lent_slot"] == "worker" and sp.snapshot()["max_workers"] == 1


def test_only_the_awaited_agent_is_taken_and_the_queue_keeps_its_order():
    sp, spawned = make_spawner(["coord", "x", "worker", "y"], max_workers=1)
    for a in ("coord", "x", "worker", "y"):
        sp.on_wake(a)
    _waits(sp, "coord", "worker")
    sp.reap()
    assert _names(spawned) == ["coord", "worker"] and sp._queue == ["x", "y"]
    spawned[1][2].finish(0)
    sp.reap()
    assert _names(spawned) == ["coord", "worker"]  # x is nobody's subtask: it waits for an ordinary slot
    spawned[0][2].finish(0)
    sp.reap()
    assert _names(spawned) == ["coord", "worker", "x"]


def test_never_more_than_one_over_the_cap():
    sp, spawned = make_spawner(["coord", "w1", "w2"], max_workers=1)
    for a in ("coord", "w1", "w2"):
        sp.on_wake(a)
    _waits(sp, "coord", "w1", "w2")
    sp.reap()
    sp.reap()
    assert _names(spawned) == ["coord", "w1"]
    spawned[1][2].finish(0)
    sp.reap()
    assert _names(spawned) == ["coord", "w1", "w2"]  # one after the other, in the same lent slot


def test_nothing_new_starts_while_the_lent_run_outlives_the_coordinator():
    sp, spawned = make_spawner(["coord", "worker", "x"], max_workers=1)
    for a in ("coord", "worker", "x"):
        sp.on_wake(a)
    _waits(sp, "coord", "worker")
    sp.reap()
    spawned[0][2].finish(0)
    sp.reap()
    assert _names(spawned) == ["coord", "worker"] and sp._live_workers() == 1


def test_a_note_of_an_ended_run_lends_nothing():
    """A run killed during its wait leaves its note; the agent's next run is not waiting."""
    sp, spawned = make_spawner(["coord", "worker"], max_workers=1)
    sp.on_wake("coord")
    sp.on_wake("worker")
    _waits(sp, "coord", "worker", run_id="coord-an-earlier-run")
    sp.reap()
    assert _names(spawned) == ["coord"]


def test_the_note_goes_with_the_run():
    sp, spawned = make_spawner(["coord"], max_workers=1)
    sp.on_wake("coord")
    _waits(sp, "coord", "worker")
    spawned[0][2].finish(-9)
    sp.reap()
    assert not spawn_state.waiting_file("coord").exists()


def test_two_owners_agents_of_one_name_are_told_apart():
    mine, theirs = "worker#alice@n", "worker#bob@n"
    sp, spawned = make_spawner(["coord#alice@n", theirs, mine], max_workers=1)
    for a in ("coord#alice@n", theirs, mine):
        sp.on_wake(a)
    _waits(sp, "coord#alice@n", "worker")  # a coordinator names its peers by their bare name
    sp.reap()
    assert _names(spawned) == ["coord#alice@n", mine]


def test_the_worker_is_told_that_its_slot_is_lent(monkeypatch):
    monkeypatch.setenv(spawn_state.LENT_SLOT_ENV, "1")  # whatever the spawner itself was started with
    sp, _ = make_spawner(["coord", "worker"], max_workers=1)
    assert spawn_state.LENT_SLOT_ENV not in sp._worker_env("coord", "r")
    sp.state["worker"].lent = True
    assert sp._worker_env("worker", "r")[spawn_state.LENT_SLOT_ENV] == "1"


def test_an_ordinary_start_after_a_lent_one_is_ordinary():
    sp, spawned = make_spawner(["coord", "worker"], max_workers=1)
    sp.on_wake("coord")
    sp.on_wake("worker")
    _waits(sp, "coord", "worker")
    sp.reap()
    for s in spawned:
        s[2].finish(0)
    sp.reap()
    sp.on_wake("worker", trigger="poll")
    assert _names(spawned)[-1] == "worker" and sp.state["worker"].lent is False


# --- the coordinator -------------------------------------------------------------------------- #
@pytest.fixture
def node(monkeypatch):
    n = Node()
    monkeypatch.setattr(workflow, "_aimeat_call", n.call)
    monkeypatch.setattr("crewaimeat.memory_tools.owner_scope_values", n.values)
    monkeypatch.setattr(workflow.time, "sleep", n.sleep)
    monkeypatch.setattr(workflow, "POLL_SECONDS", 1)
    monkeypatch.setattr(workflow, "_crew_roster", lambda: [])
    monkeypatch.setattr(workflow, "_reputation", lambda *a, **k: ("", None, None))
    monkeypatch.delenv("AIMEAT_SPAWN_RUN_DEADLINE", raising=False)
    monkeypatch.delenv("AIMEAT_SPAWN_RUN_TIMEOUT_S", raising=False)
    monkeypatch.setenv(spawn_state.SPAWN_AGENT_ENV, COORD)
    monkeypatch.setenv("AIMEAT_SPAWN_RUN_ID", "run-1")
    return n


def _tool(name: str, **kw):
    tools = workflow.make_workflow_tools(coordinator_name=COORD, run_id="task-1", task_id="task-1", timeout=5, **kw)
    return next(t for t in tools if t.name == name), tools


def _note() -> dict | None:
    return spawn_state.read_json(spawn_state.waiting_file(COORD))


def test_a_wait_names_whom_it_waits_for_and_takes_the_note_away(node):
    seen = []

    def answer(n):
        seen.append(_note())
        n.memory[KEY] = "the report"

    node.on_sleep = answer
    tool, _ = _tool("delegate_and_wait")
    assert "the report" in tool.run(target_agent="reporter", title="Report", instruction="write it")
    assert seen == [{"run_id": "run-1", "agents": ["reporter"]}]
    assert _note() is None


def test_the_note_goes_also_when_the_wait_fails(node):
    def broken(_n):
        raise RuntimeError("the connector went away")

    node.on_sleep = broken
    tool, _ = _tool("delegate_and_wait")
    try:
        tool.run(target_agent="reporter", title="Report", instruction="write it")
    except RuntimeError:
        pass
    assert _note() is None


def test_collect_results_names_only_those_still_awaited(node):
    seen = []
    _, tools = _tool("collect_results")
    by = {t.name: t for t in tools}
    by["delegate_subtask"].run(target_agent="reporter", title="A", instruction="a")
    by["delegate_subtask"].run(target_agent="painter", title="B", instruction="b")

    def answer(n):
        seen.append((_note() or {}).get("agents"))
        n.memory[KEY if len(seen) == 1 else "agents.tag.workflow.task-1.painter.2"] = "done"

    node.on_sleep = answer
    by["collect_results"].run()
    assert seen == [["painter", "reporter"], ["painter"]]
    assert _note() is None


def test_a_run_outside_the_spawner_leaves_no_note(node, monkeypatch):
    monkeypatch.delenv("AIMEAT_SPAWN_RUN_ID")
    seen = []

    def answer(n):
        seen.append(_note())
        n.memory[KEY] = "x"

    node.on_sleep = answer
    tool, _ = _tool("delegate_and_wait")
    tool.run(target_agent="reporter", title="Report", instruction="write it")
    assert seen == [None]


def test_two_waits_in_one_process_are_both_named(monkeypatch):
    monkeypatch.setenv(spawn_state.SPAWN_AGENT_ENV, COORD)
    monkeypatch.setenv("AIMEAT_SPAWN_RUN_ID", "run-1")
    with spawn_state.waiting_for(["a"]):
        with spawn_state.waiting_for(["b"]):
            assert _note()["agents"] == ["a", "b"]
        assert _note()["agents"] == ["a"]
    assert _note() is None


@pytest.mark.parametrize("name", ["delegate_subtask", "delegate_and_wait"])
def test_a_run_in_the_lent_slot_gives_no_work_further(node, monkeypatch, name):
    monkeypatch.setenv(spawn_state.LENT_SLOT_ENV, "1")
    tool, _ = _tool(name)
    out = tool.run(target_agent="reporter", title="Report", instruction="write it")
    assert out == workflow._NO_ROOM
    assert node.tasks_created() == 0


def test_a_run_in_the_lent_slot_commissions_no_crew(node, monkeypatch):
    monkeypatch.setenv(spawn_state.LENT_SLOT_ENV, "1")
    tool, _ = _tool("commission_crew")
    assert tool.run(agent_name="new-one", capability="something") == workflow._NO_ROOM
    assert node.tasks_created() == 0
