"""A spawned worker ends as soon as its last work is done, and that work is all done (2026-12-20).

Measured on a Solo test place and again on a local node: every spawned worker lived 30 s after its task.
The package's one-shot cycle leaves its poll loop with a `break` that sets no stop flag, so the invoke
listener it started for `on_invoke` goes on long-polling and `run_crew_daemon` waits out
`invoke_thread.join(timeout=30)` before it returns (aimeat-crewai 0.22.0 to 0.45.0). A spawned run does
not need that listener: the spawner holds the agent's invoke poll and answers in a worker of its own.

The first test runs the whole path: crewaimeat's real `run_crew` start, the package's real
`run_crew_daemon` for one cycle, the run answered in code, and the offer sample after the run. Only the
node side is replaced (the task list, the serve daemon's loopback answers, the liaison load), and the
loopback `/local/invoke/next` answers the way the real one does, by holding the request for its wait.
"""

from __future__ import annotations

import contextlib
import signal
import time

import pytest

pytest.importorskip("crewai")

AGENT = "tailer"
OFFER = {
    "id": "one-sentence",
    "title": "One sentence about your topic",
    "ask": "Give me a topic and I write one plain sentence about it.",
    "example": "topic: rain",
    "cost": "cheap",
    "latency": "seconds",
    "repeatability": "accumulative",
    "verification": "ungated",
    "consequences": [],
}
TASK = {
    "id": "t-tail",
    "title": "one sentence",
    "description": "topic: rain",
    "status": "active",
    "todos": [{"title": "write it", "status": "pending"}],
}


class _Resp:
    def __init__(self, data):
        self.status_code = 200
        self._data = data

    def json(self):
        return {"ok": True, "data": self._data}


class _Node:
    """The node and the serve daemon as one cycle sees them, with the time of each call."""

    def __init__(self):
        self.calls: list[tuple[float, str, object]] = []
        self.latest_output = "the sample the start put on"
        self.invoke_polls = 0

    def call(self, agent, tool, payload, **_kw):
        self.calls.append((time.monotonic(), tool, payload))
        if tool == "aimeat_onboarding_status":
            return {"summary": {"completable": True}}
        if tool == "aimeat_memory_list":
            return {"items": [{"key": f"crews.{AGENT}.x.latest_output", "value": self.latest_output}]}
        return {"ok": True}

    def rest(self, agent, method, path, body=None, **_kw):
        kind = "offers" if method == "PUT" and path.endswith("/offers") else f"{method} {path}"
        self.calls.append((time.monotonic(), kind, body))
        return {"refusals": []} if "/refusals" in path else {"ok": True}

    def loopback_get(self, path, params=None, timeout=None, **_kw):
        if path == "/local/invoke/next":
            # The real long-poll: nothing arrives, so the daemon holds the request for its whole wait.
            self.invoke_polls += 1
            time.sleep(min(float((params or {}).get("wait", 0)) / 1000.0, 25.0))
            return _Resp(None)
        return _Resp({})

    def first(self, kind: str) -> float | None:
        return next((t for t, k, _ in self.calls if k == kind), None)


@contextlib.contextmanager
def _fake_liaison(**_kw):
    class _Liaison:
        tools: list = []

    yield _Liaison()


@pytest.fixture
def worker(monkeypatch, tmp_path):
    """crewaimeat's start with the node replaced, and the package's daemon with its node side replaced."""
    import aimeat_crewai.daemon as d

    from crewaimeat import aimeat_crew as ac
    from crewaimeat import llm, llm_choice, llm_road, offers, run_stats

    monkeypatch.chdir(tmp_path)
    node = _Node()

    def get_llm(*_a, **_k):
        raise AssertionError("a run answered in code chooses no model")

    # crewaimeat's side of the start (as in test_published_on_change)
    monkeypatch.setattr(run_stats, "stats_dir", lambda: tmp_path / "stats")
    monkeypatch.setattr(ac, "_aimeat_call", lambda *a, **k: node.call(*a, **k))
    monkeypatch.setattr(offers, "_aimeat_call", lambda *a, **k: node.call(*a, **k))
    monkeypatch.setattr(ac, "_aimeat_rest", lambda *a, **k: node.rest(*a, **k))
    monkeypatch.setattr(ac, "get_llm", get_llm)
    monkeypatch.setattr(llm, "get_llm", get_llm)
    monkeypatch.setattr(llm, "_node_road_choice", lambda _agent: None)
    monkeypatch.setattr(ac, "_acquire_single_instance", lambda *_a: True)
    monkeypatch.setattr(ac, "_wait_for_auth", lambda *_a: None)
    monkeypatch.setattr(ac, "_serve_attach_bridge", lambda *_a: None)
    monkeypatch.setattr(ac, "_wait_for_serve", lambda *_a: None)
    monkeypatch.setattr(ac, "ensure_serve", lambda **_k: {"port": 1})
    monkeypatch.setattr(ac, "_onboarding_state", lambda *_a: (True, 0))
    monkeypatch.setattr(ac, "_onboarding_attempted_recently", lambda *_a: True)
    monkeypatch.setattr(ac, "_run_onboarding_only", lambda *_a, **_k: None)
    monkeypatch.setattr(ac, "_maybe_take_capability_test", lambda *_a, **_k: None)
    llm_road.forget()
    llm_choice.forget()

    # the package's node side (as in aimeat-crewai's own tests/test_lazy_liaison.py)
    monkeypatch.setattr(
        d, "resolve_agent_identity", lambda name, owner=None: d.AgentIdentity(name, "alice", f"{name}#alice@node")
    )
    monkeypatch.setattr(d, "_read_token", lambda name, owner=None: ("token", "http://node.invalid"))
    monkeypatch.setattr(d, "ensure_serve", lambda **_kw: {"port": 9, "secret": "s", "agents": []})
    monkeypatch.setattr(d, "install_usage_telemetry", lambda *_a, **_kw: None)
    monkeypatch.setattr(d, "_serve_agent_status", lambda _api: {})
    monkeypatch.setattr(d, "_poll_tasks", lambda _api, status="queued": [dict(TASK)] if status == "active" else [])
    monkeypatch.setattr(d, "_gate_before_kickoff", lambda _api, _tid, _done: True)
    monkeypatch.setattr(d, "_pre_kickoff_check", lambda _api, _tid: ("run", "active"))
    monkeypatch.setattr(d, "_check_run_refusals", lambda _api, _since: None)
    monkeypatch.setattr(d, "serve_params", lambda **_kw: {})
    monkeypatch.setattr(d, "create_liaison_agent", _fake_liaison)
    monkeypatch.setattr(d._Api, "get", lambda _self, path, **kw: node.loopback_get(path, **kw))
    monkeypatch.setattr(d._Api, "post", lambda _self, path, **_kw: _Resp({}))
    monkeypatch.setattr(signal, "signal", lambda *_a: None)  # the daemon installs handlers in the main thread
    return node


def _spec(node: _Node, invokes: list, **over):
    from crewaimeat.aimeat_crew import CrewSpec

    def on_task(task):
        node.latest_output = "this run's deliverable"  # the run's deliverable is the new sample
        return "this run's deliverable"

    def on_invoke(capability, payload, invoke):
        invokes.append(capability)
        return {"ok": True}

    def build_domain(ctx):
        # Built even for a run answered in code: the deliverable's publish chain hangs on its last task.
        from crewai import Agent, Task

        a = Agent(role="w", goal="g", backstory="b", llm=ctx.llm)
        return [a], [Task(description=ctx.prompt, expected_output="x", agent=a)]

    fields = dict(
        agent_name=AGENT,
        build_domain=build_domain,
        on_task=on_task,
        on_invoke=on_invoke,
        offer=OFFER,
        max_concurrent_tasks=1,
        one_shot=True,
    )
    fields.update(over)
    return CrewSpec(**fields)


def test_a_spawned_worker_ends_within_a_second_of_its_last_work_and_the_sample_is_written(worker):
    from crewaimeat import aimeat_crew as ac

    invokes: list = []
    ac.run_crew(_spec(worker, invokes))
    returned = time.monotonic()

    completed = worker.first("aimeat_task_complete")
    assert completed is not None, "the task was completed on the node"
    # Ordered by the call list, not the clock: Windows' monotonic clock ticks in about 15 ms, and the
    # completion and the sample can land in one tick.
    kinds = [k for _t, k, _b in worker.calls]
    after = worker.calls[kinds.index("aimeat_task_complete") + 1 :]
    sample = [body for _t, k, body in after if k == "offers"]
    assert sample, "the offer sample after the run was written"
    assert sample[-1]["offers"][0]["deliverable"]["sample"] == "this run's deliverable"
    last_work = max(t for t, _k, _b in worker.calls)
    assert returned - completed < 1.0, (
        f"the worker ended {returned - completed:.1f} s after its task was completed: "
        "the daemon waited for an invoke listener a spawned run does not need"
    )
    assert returned - last_work < 1.0
    assert worker.invoke_polls == 0, "the spawner holds this agent's invoke poll; the worker does not race it"


def test_only_a_spawned_run_leaves_the_invoke_poll_to_the_spawner(worker, monkeypatch):
    """A daemon that keeps running (a fleet host's thread, a lone crew) still answers the Crew tab itself."""
    from crewaimeat import aimeat_crew as ac

    seen: list = []
    monkeypatch.setattr(ac, "run_crew_daemon", lambda **kw: seen.append(kw))  # a real one would run on
    invokes: list = []
    for one_shot in (False, True):
        ac.run_crew(_spec(worker, invokes, one_shot=one_shot))
    assert callable(seen[0]["on_invoke"]), "the daemon that keeps running polls the invoke queue itself"
    assert seen[1]["on_invoke"] is None, "a spawned run leaves the poll to the spawner"
