"""A coordinator whose run is killed or run again: it waits less than its run may last, it cancels what
it stops waiting for, it never gives the same subtask twice, and it stops when the node has ended its
own task.

Organisation node, 4.-7.12.2026: the coordinator's `delegate_and_wait` waited 3600 s and its run was
allowed 3600 s, so the spawner killed every run. The wait wrote no cancel marker, and each new run
built the same publish key and created a new subtask: one status-report task was given 76 times, 22 of
them after the goal had expired and the node had failed the coordinator's own task.

Deterministic: every node call is faked, no LLM, no network, and `time.sleep` is counted, not slept.
"""

from __future__ import annotations

import time

import pytest

from crewaimeat import workflow

COORD = "goal-coordinator#alice@node-a"
TID = "11111111-2222-3333-4444-555555555555"
KEY = "agents.tag.workflow.task-1.reporter.1"


class Node:
    """The node as the coordinator sees it through `_aimeat_call`: memory, task creation, its own task."""

    def __init__(self) -> None:
        self.memory: dict[str, object] = {}
        self.calls: list[tuple[str, dict]] = []
        self.created: list[dict] = []
        self.own_status: list[str] = ["active"]  # successive answers for the coordinator's own task
        # The subtasks' own answers, by task id: a list of successive `aimeat_task_get` answers (the
        # last one repeats). A subtask with no entry answers None, which is what `_aimeat_call` gives
        # for a node before aimeat-protocol 21110f9b1 (403 ACCESS_DENIED to the ordering agent).
        self.sub_reads: dict[str, list] = {}
        self.sleeps = 0
        self.on_sleep = None  # a hook: the worker answering while the coordinator waits
        self.on_sub_read = None  # a hook: something happening as a subtask's status is read

    def call(self, agent_name, tool, payload=None):
        payload = payload or {}
        self.calls.append((tool, payload))
        if tool == "aimeat_agents_list":
            return {"agents": [{"name": "reporter", "gaii": "reporter#alice@node-a", "mode": "task-runner"}]}
        if tool == "aimeat_task_create":
            self.created.append(payload)
            return {"id": TID if len(self.created) == 1 else f"{len(self.created):08d}-2222-3333-4444-555555555555"}
        if tool == "aimeat_task_get" and payload.get("task_id") != "task-1":
            reads = self.sub_reads.get(payload.get("task_id"))
            if not reads:
                return None
            answer = reads.pop(0) if len(reads) > 1 else reads[0]
            if self.on_sub_read:
                self.on_sub_read(self)
            return answer
        if tool == "aimeat_task_get":
            status = self.own_status.pop(0) if len(self.own_status) > 1 else self.own_status[0]
            return {"task": {"id": payload.get("task_id"), "status": status}}
        if tool == "aimeat_memory_read":
            return {"key": payload["key"], "value": self.memory.get(payload["key"])}
        if tool == "aimeat_memory_write":
            self.memory[payload["key"]] = payload["value"]
            return {"ok": True}
        if tool == "aimeat_memory_list":
            prefix = payload.get("prefix") or ""
            return {"items": [{"key": k} for k in self.memory if k.startswith(prefix)]}
        return {}

    def values(self, _agent, keys):
        return {k: self.memory[k] for k in keys or [] if k in self.memory and self.memory[k] is not None}

    def sleep(self, _s):
        self.sleeps += 1
        if self.on_sleep:
            self.on_sleep(self)

    def tasks_created(self) -> int:
        return len(self.created)


@pytest.fixture
def node(monkeypatch):
    n = Node()
    monkeypatch.setattr(workflow, "_aimeat_call", n.call)
    monkeypatch.setattr("crewaimeat.memory_tools.owner_scope_values", n.values)
    monkeypatch.setattr(workflow.time, "sleep", n.sleep)
    monkeypatch.setattr(workflow, "POLL_SECONDS", 1)  # NOT 0: `waited += POLL_SECONDS` must reach the end
    monkeypatch.setattr(workflow, "_crew_roster", lambda: [])
    monkeypatch.setattr(workflow, "_reputation", lambda *a, **k: ("", None, None))
    monkeypatch.delenv("AIMEAT_SPAWN_RUN_DEADLINE", raising=False)
    monkeypatch.delenv("AIMEAT_SPAWN_RUN_TIMEOUT_S", raising=False)
    return n


def _tools(timeout=5, task_id="task-1"):
    return workflow.make_workflow_tools(coordinator_name=COORD, run_id="task-1", task_id=task_id, timeout=timeout)


def _tool(tools, name):
    return next(t for t in tools if getattr(t, "name", "") == name)


def _delegate(tools):
    return _tool(tools, "delegate_and_wait").run(target_agent="reporter", title="Status report", instruction="report")


# --------------------------------------------------------------------------- #
# The wait is shorter than the run
# --------------------------------------------------------------------------- #
def test_the_wait_ends_before_the_spawner_ends_the_run(node, monkeypatch):
    """The run is told when it ends; a wait that outlasts it is a run the spawner kills."""
    monkeypatch.setattr(workflow, "RUN_CLOSE_RESERVE_S", 0)
    monkeypatch.setenv("AIMEAT_SPAWN_RUN_DEADLINE", str(time.time() + 3))
    out = _delegate(_tools(timeout=3600))
    assert node.sleeps <= 3, f"the wait ran {node.sleeps} polls past a run that ends in 3 s"
    assert "no result" in out


def test_the_wait_leaves_the_run_its_close(node, monkeypatch):
    """After the last wait the coordinator still has to write its answer and close its task."""
    monkeypatch.setattr(workflow, "RUN_CLOSE_RESERVE_S", 300)
    monkeypatch.setenv("AIMEAT_SPAWN_RUN_DEADLINE", str(time.time() + 305))
    _delegate(_tools(timeout=3600))
    assert node.sleeps <= 5


def test_a_run_with_no_time_left_to_wait_gives_no_subtask(node, monkeypatch):
    """A subtask nobody is left to read is the one that was given 76 times."""
    monkeypatch.setattr(workflow, "RUN_CLOSE_RESERVE_S", 300)
    monkeypatch.setenv("AIMEAT_SPAWN_RUN_DEADLINE", str(time.time() + 10))
    out = _delegate(_tools(timeout=3600))
    assert node.tasks_created() == 0
    assert "Refused" in out


def test_the_run_limit_alone_also_bounds_the_wait(node, monkeypatch):
    """A worker started without the deadline still has the limit it was told."""
    monkeypatch.setattr(workflow, "RUN_CLOSE_RESERVE_S", 0)
    monkeypatch.setattr(workflow, "_RUN_STARTED", time.time())
    monkeypatch.setenv("AIMEAT_SPAWN_RUN_TIMEOUT_S", "3")
    _delegate(_tools(timeout=3600))
    assert node.sleeps <= 3


def test_no_run_limit_keeps_the_coordinators_own_timeout(node):
    """A resident thread (no spawner, no limit) waits what the crew asked for."""
    _delegate(_tools(timeout=4))
    assert node.sleeps == 4


def test_the_spawner_tells_the_worker_when_its_run_ends(monkeypatch, tmp_path):
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "home"))
    from crewaimeat.spawner import Spawner

    sp = Spawner(agents=["a"], root=tmp_path, spawn_fn=lambda *a: None, wake_fn=lambda *_: False, run_timeout_s=900)
    before = time.time()
    env = sp._worker_env("a", "r1")
    assert before + 899 <= float(env["AIMEAT_SPAWN_RUN_DEADLINE"]) <= time.time() + 901


# --------------------------------------------------------------------------- #
# A wait that runs out cancels what it stops waiting for
# --------------------------------------------------------------------------- #
def test_a_wait_that_runs_out_writes_the_cancel_marker(node):
    _delegate(_tools(timeout=2))
    assert node.memory.get("agents.cancel.run.task-1") == [TID]


def test_the_cancel_marker_keeps_the_ids_an_earlier_run_cancelled(node):
    node.memory["agents.cancel.run.task-1"] = ["99999999-2222-3333-4444-555555555555"]
    _delegate(_tools(timeout=2))
    assert set(node.memory["agents.cancel.run.task-1"]) == {"99999999-2222-3333-4444-555555555555", TID}


def test_an_answered_wait_cancels_nothing(node):
    node.on_sleep = lambda n: n.memory.__setitem__(KEY, "all well")
    out = _delegate(_tools(timeout=5))
    assert "all well" in out
    assert "agents.cancel.run.task-1" not in node.memory


# --------------------------------------------------------------------------- #
# The same publish key is the same subtask
# --------------------------------------------------------------------------- #
def test_a_run_again_does_not_give_the_same_subtask_twice(node):
    """The second run builds the same key; it waits for the subtask the first one gave."""
    _delegate(_tools(timeout=2))
    assert node.tasks_created() == 1
    _delegate(_tools(timeout=2))
    assert node.tasks_created() == 1, "a run again created a second subtask under the same publish key"


def test_a_run_again_returns_the_answer_the_first_runs_subtask_left(node):
    _delegate(_tools(timeout=2))
    node.memory[KEY] = "the report, written after the first run had gone"
    out = _delegate(_tools(timeout=2))
    assert "the report, written after the first run had gone" in out
    assert node.tasks_created() == 1


def test_a_run_again_waits_for_a_subtask_still_working(node):
    """Killed while it waited (no timeout of its own, so no cancel): the subtask is still the one."""
    tools = _tools(timeout=2)
    workflow_state_key = workflow._delegations_key(COORD, "task-1")
    _delegate(tools)
    record = dict(node.memory[workflow_state_key])
    record[KEY] = {**record[KEY], "cancelled": False}  # as if the run had been killed mid-wait
    node.memory[workflow_state_key] = record
    node.memory.pop("agents.cancel.run.task-1", None)
    node.on_sleep = lambda n: n.memory.__setitem__(KEY, "done now")
    out = _delegate(_tools(timeout=5))
    assert "done now" in out
    assert node.tasks_created() == 1


def test_a_cancelled_subtask_with_no_answer_is_not_given_again(node):
    _delegate(_tools(timeout=2))
    out = _delegate(_tools(timeout=2))
    assert node.tasks_created() == 1
    assert "cancelled" in out.lower()


def test_runs_with_no_node_task_share_no_subtasks(node):
    """workflow-manager names a run with no task "manual"; two such runs are two pieces of work."""
    _delegate(_tools(timeout=1, task_id=None))
    _delegate(_tools(timeout=1, task_id=None))
    assert node.tasks_created() == 2


def test_a_value_left_from_before_any_record_is_still_not_the_answer(node):
    """Kept from 2026-09-02: a key with a value and no record of a subtask is a previous attempt."""
    node.memory[KEY] = "the FIRST attempt's answer"
    out = _delegate(_tools(timeout=1))
    assert "the FIRST attempt's answer" not in out


# --------------------------------------------------------------------------- #
# The node's word on the coordinator's own task
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("ended", ["failed", "declined", "done"])
def test_a_coordinator_whose_task_the_node_ended_gives_no_subtask(node, ended):
    """The node fails a goal's coordinator task when the goal expires, stops or is done."""
    node.own_status = [ended]
    out = _delegate(_tools(timeout=5))
    assert node.tasks_created() == 0
    assert ended in out


def test_a_coordinator_stops_waiting_when_the_node_ends_its_task(node):
    node.own_status = ["active", "active", "failed"]
    out = _delegate(_tools(timeout=3600))
    assert node.sleeps < 10
    assert "failed" in out
    assert node.memory.get("agents.cancel.run.task-1") == [TID]


def test_a_status_read_that_fails_does_not_stop_the_work(node, monkeypatch):
    """A hiccup is not the node's word: the work goes on."""
    real = node.call

    def flaky(agent_name, tool, payload=None):
        if tool == "aimeat_task_get":
            return {}
        return real(agent_name, tool, payload)

    monkeypatch.setattr(workflow, "_aimeat_call", flaky)
    node.on_sleep = lambda n: n.memory.__setitem__(KEY, "fine")
    out = _delegate(_tools(timeout=5))
    assert "fine" in out


def test_collect_results_stops_when_the_node_ends_the_coordinators_task(node):
    tools = _tools(timeout=3600)
    _tool(tools, "delegate_subtask").run(target_agent="reporter", title="Status report", instruction="report")
    node.own_status = ["failed"]
    out = _tool(tools, "collect_results").run()
    assert node.sleeps < 10
    assert "failed" in out


# --------------------------------------------------------------------------- #
# The node's word on the subtask itself (aimeat-protocol 21110f9b1)
# --------------------------------------------------------------------------- #
def _task(status, message=None):
    """An `aimeat_task_get` answer as the node gives it: the task, and for an ended one its outcome,
    whose message is the one of the task's `failed` / `declined` / completion event."""
    answer = {"task": {"id": TID, "status": status}}
    if message is not None:
        answer["outcome"] = {"state": status, "message": message}
    return answer


def test_a_subtask_the_node_reports_failed_ends_the_wait_before_the_budget(node):
    """Until the node let the ordering agent read its subtask, a failed subtask was learnt of only
    when the wait ran out: up to the run's whole limit, waiting for an answer that could not come."""
    node.sub_reads[TID] = [_task("active"), _task("failed", "the feed did not answer")]
    out = _delegate(_tools(timeout=3600))
    assert node.sleeps <= 2, f"the wait went on {node.sleeps} polls after the subtask had failed"
    assert "failed" in out
    assert "the feed did not answer" in out


def test_a_declined_subtask_returns_the_reason_the_node_gives(node):
    node.sub_reads[TID] = [_task("declined", "this agent does not write status reports")]
    out = _delegate(_tools(timeout=3600))
    assert node.sleeps == 0
    assert "declined" in out
    assert "this agent does not write status reports" in out


def test_a_subtask_that_already_ended_is_not_cancelled(node):
    """Completing and failing stay with the agent doing the work; a cancel of an ended task says nothing."""
    node.sub_reads[TID] = [_task("failed", "it broke")]
    _delegate(_tools(timeout=3600))
    assert "agents.cancel.run.task-1" not in node.memory


def test_a_done_subtask_has_its_answer_read_once_more(node):
    """The deliverable may land a moment after the status: done reads the result again at once."""
    node.sub_reads[TID] = [_task("done", "report written")]
    node.on_sub_read = lambda n: n.memory.__setitem__(KEY, "the report")
    out = _delegate(_tools(timeout=3600))
    assert "the report" in out
    assert node.sleeps == 0


def test_a_done_subtask_with_no_answer_ends_the_wait_and_says_so(node):
    node.sub_reads[TID] = [_task("done", "report written")]
    out = _delegate(_tools(timeout=3600))
    assert node.sleeps == 0
    assert "done" in out and "no answer" in out
    assert "agents.cancel.run.task-1" not in node.memory


def test_a_refused_subtask_read_keeps_todays_wait(node):
    """A node before 21110f9b1 answers the ordering agent 403 (None here): not the node's word."""
    out = _delegate(_tools(timeout=3))
    assert node.sleeps == 3
    assert node.memory.get("agents.cancel.run.task-1") == [TID]
    assert "no result" in out


def test_a_subtask_read_with_no_status_keeps_waiting(node):
    node.sub_reads[TID] = [{"task": {"id": TID}}]
    node.on_sleep = lambda n: n.memory.__setitem__(KEY, "late but here") if n.sleeps == 2 else None
    out = _delegate(_tools(timeout=5))
    assert "late but here" in out


def test_collect_results_stops_waiting_for_a_subtask_that_failed(node):
    tools = _tools(timeout=3600)
    _tool(tools, "delegate_subtask").run(target_agent="reporter", title="Status report", instruction="report")
    node.sub_reads[TID] = [_task("active"), _task("failed", "the feed did not answer")]
    out = _tool(tools, "collect_results").run()
    assert node.sleeps <= 2
    assert "failed" in out and "the feed did not answer" in out
    assert "agents.cancel.run.task-1" not in node.memory
