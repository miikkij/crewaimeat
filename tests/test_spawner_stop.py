"""An ordered stop of the spawner: SIGTERM and Ctrl+C take no new work, drain, and exit 0.

A container is stopped with SIGTERM for an image update. No real process and no socket: the workers are
the `FakeProc` of test_spawner, and the signal is raised inside this process (`signal.raise_signal`), which
runs the installed handler on every platform.
"""

from __future__ import annotations

import signal
import threading
import time

import pytest
from test_spawner import FakeProc, make_spawner

from crewaimeat import spawn_state, spawner

pytestmark = pytest.mark.skipif(not hasattr(signal, "SIGTERM"), reason="no SIGTERM on this platform")


@pytest.fixture
def quiet(monkeypatch):
    """serve_forever without its background passes and without waiting between two looks."""
    monkeypatch.setattr(spawner.Spawner, "forget_deleted_while_away", lambda self: None)
    monkeypatch.setattr(spawner.Spawner, "publish_offers_at_start", lambda self: None)
    monkeypatch.setattr(spawner.Spawner, "start_retention", lambda self: None)
    monkeypatch.setattr(spawner, "STATUS_INTERVAL_S", 0.01)
    monkeypatch.setattr(spawner, "DRAIN_INTERVAL_S", 0.01)


def _serving(agents, on_look, **kw):
    """A spawner whose main loop calls `on_look(sp, n)` at its n-th look."""
    sp, spawned = make_spawner(agents, roster_fn=lambda: list(agents), **kw)
    reap, looks = sp.reap, []

    def look():
        reap()
        looks.append(1)
        on_look(sp, len(looks))

    sp.reap = look
    return sp, spawned


def test_sigterm_lets_a_running_worker_finish_and_exits_0(quiet):
    seen: list[dict] = []
    procs: list[FakeProc] = []

    def on_look(sp, n):
        if n == 1:
            sp.on_wake("a")
            procs.append(sp.state["a"].proc)
            signal.raise_signal(signal.SIGTERM)
        elif sp.stopping:
            seen.append(spawn_state.read_json(spawn_state.status_file()) or {})
            if len(seen) == 3:
                procs[0].finish(0)

    sp, spawned = _serving(["a"], on_look, stop_grace_s=30.0)
    assert sp.serve_forever() == 0
    assert len(spawned) == 1
    assert not procs[0].terminated, "the worker ended by itself inside the grace period"
    assert seen[-1]["stopping"] is True and seen[-1]["live_workers"] == 1
    assert not spawn_state.status_file().exists(), "a stopped spawner leaves no status file"


def test_sigterm_during_the_pause_does_not_wait_for_the_pause(quiet, monkeypatch):
    monkeypatch.setattr(spawner, "STATUS_INTERVAL_S", 20.0)
    sp, _ = _serving(["a"], lambda sp, n: None)
    began = time.monotonic()
    real_sleep = time.sleep

    def sleep(seconds):  # the signal arrives while the main thread sleeps
        if seconds == 20.0:
            signal.raise_signal(signal.SIGTERM)
        real_sleep(seconds)

    monkeypatch.setattr(spawner.time, "sleep", sleep)
    assert sp.serve_forever() == 0
    assert time.monotonic() - began < 10
    assert sp.stopping


def test_the_handler_is_given_back_after_the_stop(quiet):
    before = signal.getsignal(signal.SIGTERM)
    inside = []

    def on_look(sp, n):
        inside.append(signal.getsignal(signal.SIGTERM))
        signal.raise_signal(signal.SIGTERM)

    sp, _ = _serving(["a"], on_look)
    sp.serve_forever()
    assert inside[0] is not before
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_spawner_outside_the_main_thread_installs_no_handler(quiet):
    """`signal.signal` raises there, and the thread's owner decides about signals."""
    before = signal.getsignal(signal.SIGTERM)
    result = []
    sp, _ = _serving(["a"], lambda sp, n: sp._stop.set())
    t = threading.Thread(target=lambda: result.append(sp.serve_forever()))
    t.start()
    t.join(timeout=20)
    assert result == [0]
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_wake_after_the_stop_starts_no_worker_and_answers_nothing(monkeypatch):
    calls: list[tuple] = []
    sp, spawned = make_spawner(["a"], open_tasks_fn=lambda *a: calls.append(a) or [])
    monkeypatch.setattr("requests.post", lambda *a, **k: calls.append(a))
    monkeypatch.setattr("requests.get", lambda *a, **k: calls.append(a))
    sp.stopping = True
    sp.on_wake("a")
    assert spawned == []
    assert calls == [], "nothing is read, acknowledged or closed: the node keeps the work"
    assert sp.state["a"].dirty is False and sp._queue == []


def test_a_wake_held_during_a_run_starts_nothing_while_stopping():
    sp, spawned = make_spawner(["a"])
    sp.on_wake("a")
    sp.on_wake("a")
    assert sp.state["a"].dirty is True
    sp.stopping = True
    spawned[0][2].finish(0)
    sp.reap()
    assert len(spawned) == 1


def test_an_agent_waiting_for_a_slot_is_not_started_while_stopping():
    sp, spawned = make_spawner(["a", "b"], max_workers=1)
    sp.on_wake("a")
    sp.on_wake("b")
    sp.stopping = True
    spawned[0][2].finish(0)
    sp.reap()
    assert [s[0] for s in spawned] == ["a"]


def test_what_is_left_after_the_grace_is_ended_and_not_run_again(monkeypatch):
    monkeypatch.setattr(spawner, "DRAIN_INTERVAL_S", 0.01)
    sp, spawned = make_spawner(["a", "b"], stop_grace_s=0.05)
    sp.on_wake("a")
    sp.on_wake("b")
    sp.stopping = True
    sp._shutdown()
    assert len(spawned) == 2, "an ended worker gets no re-run from a spawner that stops"
    assert all(p.terminated for _, _, p in spawned)
    run = spawn_state.read_json(spawn_state.audit_file("a", spawned[0][1]))
    assert run["killed"] is True


def test_a_button_pressed_during_the_stop_gets_a_reason(monkeypatch):
    posted = []
    sp, _ = make_spawner(["a"], invoke_fn=lambda *a: pytest.fail("no worker may start"))
    sp._port = 1
    monkeypatch.setattr("requests.post", lambda url, **k: posted.append(k["json"]))
    sp.stopping = True
    sp._answer_invoke("a", {"id": "i1", "capability": "crew.menu"})
    assert posted[0]["ok"] is False
    assert "stopping" in posted[0]["result"]["message"]


def test_the_grace_period_is_the_kill_grace_by_default():
    assert spawner.STOP_GRACE_S == spawner.KILL_GRACE_S == 10.0
    sp, _ = make_spawner(["a"])
    assert sp.stop_grace_s == 10.0
    assert sp.snapshot()["stopping"] is False
