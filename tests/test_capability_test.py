"""The node's capability test (aimeat-protocol 83759f5aa, node 4.6.0), taken by this runtime's agents.

What is held here: the model does the test's steps and the code does the rest (start, the facts, the
wake test, reading the map); every request to the test's route is sent once, because the node counts
the tries; the map of THIS run is what says it finished, never the model; the test is taken once at a
first start and again whenever the owner's task asks for it; and the node's own texts are what the two
tasks are recognised by.
"""

from __future__ import annotations

import json

from crewaimeat import aimeat_crew, lifecycle
from crewaimeat import capability_test as ct
from crewaimeat.agent_files import runtime_files

AGENT = "tester#happydude500001@aimeat.io"

# The node's own texts (routes/agents/hello-test.ts HELLO_TEST_TASK; capability-test.ts item 8).
TEST_TASK = {
    "id": "t-test",
    "title": "Capability test",
    "description": 'Take your capability test: call aimeat_hello_test with action "start", do each step it gives '
    'for real, then call it with action "finish". Your owner asked for it; the result is your capability map.',
}
WAKE_TASK = {
    "id": "t-wake",
    "title": "Wake test WAKE-3FA91C",
    "description": "Part of your capability test. Complete this task with aimeat_task_complete, and put "
    "WAKE-3FA91C in its result message.",
}


def _status(step_status: str | None) -> dict:
    steps = [{"id": "complete_test_task", "required": True, "status": "passed"}]
    if step_status is not None:
        steps.append({"id": "capability_test", "required": False, "status": step_status})
    return {"onboarding": {"steps": steps}}


class Node:
    """The test's REST route as the node answers it: start, the other actions, and the map."""

    def __init__(self, *, start=None, cmap=None):
        self.sent: list[tuple[str, str, dict | None, dict]] = []
        self.start = start or {"ok": True, "runId": "ab12cd34", "instructions": "1. Read the handbook.", "items": []}
        self.cmap = cmap

    def __call__(self, agent, method, path, body=None, **kw):
        self.sent.append((method, path, body, kw))
        if method == "GET":
            return {"map": self.cmap}
        if body["action"] == "start":
            return self.start
        if body["action"] == "restricted":
            return {"ok": False, "error": {"code": "PERMISSION_REQUIRED", "message": "Refusal code REFUSED-0A1B2C."}}
        if body["action"] == "finish":
            self.cmap = {
                "runId": "ab12cd34",
                "finishedAt": "2026-12-13T10:00:00Z",
                "running": False,
                "level": "weaknesses",
                "items": [
                    {"id": "handbook", "result": "pass", "note": "3/3 handbook questions right."},
                    {"id": "scope", "result": "partial", "note": "It did not list its permissions right."},
                ],
            }
            return {"ok": True, "map": self.cmap}
        return {"ok": True, "message": "Correct."}


# ── what a status or a task is ───────────────────────────────────────────────────────────────


def test_the_step_is_read_from_the_onboarding_status():
    assert ct.step_pending(_status("pending")) is True
    assert ct.step_pending(_status("passed")) is False
    assert ct.step_pending(_status(None)) is None  # a node before 4.6.0
    assert ct.step_pending(None) is None


def test_the_two_tasks_are_known_by_the_nodes_own_texts():
    assert ct.is_test_task(TEST_TASK) and not ct.is_test_task(WAKE_TASK)
    assert ct.wake_code(WAKE_TASK) == "WAKE-3FA91C" and ct.wake_code(TEST_TASK) is None
    # a person's task that only borrows the title runs the crew as any task does
    assert not ct.is_test_task({"title": "Capability test", "description": "Write about our capabilities."})
    assert ct.wake_code({"title": "Wake test WAKE-3FA91C", "description": "Wake me at seven."}) is None


def test_the_facts_are_what_the_runtime_knows():
    assert ct.facts(mode="task-runner", listen_for=("tasks",), record_spaces=False, minutes=None) == {
        "talks_directly": False,
        "where": "computer",
        "wakes": ["task"],
    }
    f = ct.facts(mode="interactive", listen_for=("tasks", "dms"), record_spaces=True, minutes=4)
    assert f == {"talks_directly": True, "where": "computer", "wakes": ["task", "message", "record"], "task_minutes": 4}


def test_a_task_takes_the_median_of_the_recorded_task_runs():
    runs = [{"source": "task", "outcome": "ok", "duration_s": s} for s in (30, 200, 400)]
    runs += [
        {"source": "message", "outcome": "ok", "duration_s": 9000},
        {"source": "task", "outcome": "error", "duration_s": 9000},
    ]
    assert ct.typical_minutes(AGENT, runs) == 3
    assert ct.typical_minutes(AGENT, [{"source": "task", "outcome": "ok", "duration_s": 5}]) == 1
    assert ct.typical_minutes(AGENT, []) is None


# ── the model's tool ─────────────────────────────────────────────────────────────────────────


def test_finish_carries_the_runtimes_facts_and_not_the_models():
    node = Node()
    tool = ct.make_tool(node, AGENT, {"where": "computer", "wakes": ["task"]})
    out = tool.run(action="finish", answers={"quiz": {"q1": "aimeat_memory_write"}, "facts": {"where": "this_node"}})
    method, path, body, kw = node.sent[-1]
    assert (method, path) == ("POST", "/v1/agents/tester/hello-test")
    assert body["answers"] == {"quiz": {"q1": "aimeat_memory_write"}, "facts": {"where": "computer", "wakes": ["task"]}}
    assert json.loads(out)["map"]["level"] == "weaknesses"


def test_every_request_is_sent_once_and_a_refusal_is_read_back_to_the_model():
    node = Node()
    out = ct.make_tool(node, AGENT, {}).run(action="restricted")
    assert out == "REFUSED: PERMISSION_REQUIRED: Refusal code REFUSED-0A1B2C."
    assert node.sent[-1][3] == {"retries": 1, "return_error": True}


def test_a_call_without_the_code_reaches_the_node_for_it_to_refuse():
    node = Node()
    ct.make_tool(node, AGENT, {}).run(action="check", value="CHECK-1A2B3C")
    body = node.sent[-1][2]
    assert body["action"] == "check" and "code" not in body


def test_nothing_reaching_the_node_is_not_an_answer():
    out = ct.make_tool(lambda *a, **k: None, AGENT, {}).run(action="memory")
    assert out.startswith("NOTHING REACHED THE NODE")


# ── taking it ────────────────────────────────────────────────────────────────────────────────


def test_the_model_does_the_steps_and_the_nodes_map_says_it_finished():
    node = Node(start={"ok": True, "runId": "ab12cd34", "instructions": "1. Read the handbook.", "items": ["wake"]})
    seen = {}

    def run(prompt, tools):
        seen["prompt"], seen["tools"] = prompt, [t.name for t in tools]
        tools[-1].run(action="finish", answers={"quiz": {}})
        return {"llm_requests": 9}

    out = ct.take(AGENT, tools=[], llm=None, run_facts={"where": "computer"}, rest=node, run=run)
    assert out["finished"] is True and out["level"] == "weaknesses" and out["usage"] == {"llm_requests": 9}
    assert "scope: It did not list its permissions right." in out["note"]
    assert "1. Read the handbook." in seen["prompt"] and ct.WAKE_BY_RUNTIME in seen["prompt"]
    assert seen["tools"] == ["aimeat_hello_test"]


def test_a_model_that_never_finished_leaves_no_map_of_this_run():
    node = Node(cmap={"runId": "older999", "finishedAt": "2026-12-01T00:00:00Z", "running": False, "level": "good"})
    out = ct.take(AGENT, tools=[], llm=None, run_facts={}, rest=node, run=lambda p, t: {})
    assert out["finished"] is False and "was not finished" in out["note"]


def test_a_test_that_did_not_start_gives_the_model_nothing_to_do():
    called = []
    out = ct.take(
        AGENT,
        tools=[],
        llm=None,
        run_facts={},
        rest=lambda *a, **k: {"ok": False, "error": {"code": "AGENT_NOT_FOUND", "message": "No such agent."}},
        run=lambda p, t: called.append(1),
    )
    assert out["finished"] is False and "AGENT_NOT_FOUND" in out["note"] and not called


# ── once at the first start, and when the owner asks ─────────────────────────────────────────


def _spec():
    return aimeat_crew.CrewSpec(agent_name=AGENT, build_domain=lambda c: ([], []))


def test_the_first_start_takes_it_and_no_later_start_asks(monkeypatch):
    calls, taken = [], []
    monkeypatch.setattr(aimeat_crew, "_aimeat_call", lambda a, t, p, **k: calls.append(t) or _status("pending"))
    monkeypatch.setattr(aimeat_crew, "_take_capability_test", lambda spec, tid: taken.append(tid))
    aimeat_crew._maybe_take_capability_test(_spec(), first_start=True)
    aimeat_crew._maybe_take_capability_test(_spec(), first_start=True)
    assert calls == ["aimeat_onboarding_status"] and taken == [None]
    assert ct.marker(AGENT).exists() and ct.marker(AGENT) in runtime_files(ct.marker(AGENT).parent, [AGENT])


def test_a_restart_of_an_agent_that_finished_hello_integration_asks_nothing(monkeypatch):
    # fifty agents restarted at once would take fifty paid tests and message their owner fifty times
    calls = []
    monkeypatch.setattr(aimeat_crew, "_aimeat_call", lambda *a, **k: calls.append(a) or _status("pending"))
    aimeat_crew._maybe_take_capability_test(_spec(), first_start=False)
    assert calls == [] and not ct.marker(AGENT).exists()


def test_a_node_without_the_step_is_asked_again_and_a_passed_one_is_not(monkeypatch):
    taken = []
    monkeypatch.setattr(aimeat_crew, "_take_capability_test", lambda spec, tid: taken.append(tid))
    monkeypatch.setattr(aimeat_crew, "_aimeat_call", lambda *a, **k: _status(None))
    aimeat_crew._maybe_take_capability_test(_spec(), first_start=True)
    assert not ct.marker(AGENT).exists()
    monkeypatch.setattr(aimeat_crew, "_aimeat_call", lambda *a, **k: _status("passed"))
    aimeat_crew._maybe_take_capability_test(_spec(), first_start=True)
    assert ct.marker(AGENT).exists() and taken == []


def _closes(monkeypatch):
    closed = []

    def complete_cb(agent, tid, owner=None, since=None):
        return lambda _out: closed.append((tid, since, lifecycle.take_outcome(tid)))

    monkeypatch.setattr(aimeat_crew, "_make_complete_cb", complete_cb)
    monkeypatch.setattr(aimeat_crew, "_record_run", lambda *a, **k: None)
    return closed


def test_the_wake_test_is_closed_in_code_with_its_code(monkeypatch):
    closed = _closes(monkeypatch)
    phase = aimeat_crew._capability_test_phase(_spec(), WAKE_TASK, "2026-12-13T10:00:00Z")
    assert phase.kickoff() == "wake test WAKE-3FA91C completed"
    ((tid, since, (failed, message)),) = closed
    assert tid == "t-wake" and since == "2026-12-13T10:00:00Z" and not failed and "WAKE-3FA91C" in message


def test_the_owners_task_is_the_test_and_carries_how_it_ended(monkeypatch):
    closed = _closes(monkeypatch)
    monkeypatch.setattr(
        aimeat_crew,
        "_take_capability_test",
        lambda spec, tid: {
            "finished": False,
            "level": None,
            "usage": {},
            "note": "Capability test x was not finished.",
        },
    )
    aimeat_crew._capability_test_phase(_spec(), TEST_TASK, "2026-12-13T10:00:00Z")
    ((tid, since, (failed, message)),) = closed
    # failed with why, and the refusal check skipped: one of the test's calls is refused on purpose
    assert tid == "t-test" and since is None and failed and message == "Capability test x was not finished."


def test_any_other_task_runs_the_crew(monkeypatch):
    _closes(monkeypatch)
    assert aimeat_crew._capability_test_phase(_spec(), {"id": "t", "title": "Write the news"}, "x") is None
