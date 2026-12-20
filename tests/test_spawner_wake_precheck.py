"""A wake for an agent that listens for tasks only starts a worker only when the node holds a task.

Suositus 01 (docs/internal/2026-12-20-suositus-01-spawner-kysyy-ennen-kaynnistysta.md). Measured on
this machine 2026-12-06..20: probability-creator and sanity-checker had 370 worker starts each and not
one run. Each holds one unread owner message from 2026-05-30, the node sends it again in the backlog
of every reconnect, the connector wakes the agent for it, and neither agent listens for messages.

Deterministic: no node, no socket, no process. The wake loop is driven by `wake_fn`, the task list by
`open_tasks_fn`, a node definition by `definition_fn`.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from crewaimeat import spawn_state

AGENT = "solo#owner1@node1"


@pytest.fixture(autouse=True)
def _own_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "home"))


class FakeProc:
    def __init__(self, pid: int) -> None:
        self.pid = pid

    def poll(self):
        return None


def _note(agent: str, listen, *, age_s: float = 0.0) -> Path:
    """The note a worker leaves at its start (spawn_state.note_subscribed)."""
    path = spawn_state.subscribed_file(agent)
    payload: dict = {"spaces": []}
    if listen is not None:
        payload["listen"] = listen
    spawn_state.write_json(path, payload)
    if age_s:
        then = time.time() - age_s
        os.utime(path, (then, then))
    return path


def _crew_file(root: Path, name: str = "solo", body: str = "") -> Path:
    crews = root / "crews"
    crews.mkdir(parents=True, exist_ok=True)
    path = crews / f"{name}_crew.py"
    path.write_text(
        f'AGENT_NAME = "{name}"\nRUN_MODE = "spawn"\n{body}\ndef build_domain(ctx):\n    return [], []\n',
        encoding="utf-8",
    )
    return path


def _spawner(root: Path, *, open_tasks, definition=None, wakes: int = 1):
    """A spawner whose single agent is woken `wakes` times, then the loop stops."""
    from crewaimeat.spawner import Spawner

    started: list[tuple[str, float]] = []
    asked: list[tuple[str, tuple]] = []
    woke_at: list[float] = []
    left = {"n": wakes}

    def wake_fn(agent, timeout_s):
        if left["n"] <= 0:
            sp._stop.set()
            return False
        left["n"] -= 1
        woke_at.append(time.monotonic())
        return True

    def spawn_fn(agent, run_id):
        started.append((agent, time.monotonic()))
        return FakeProc(9100 + len(started))

    def open_tasks_fn(agent, statuses):
        asked.append((agent, tuple(statuses)))
        return open_tasks(agent, statuses) if callable(open_tasks) else open_tasks

    sp = Spawner(
        agents=[AGENT],
        root=root,
        spawn_fn=spawn_fn,
        wake_fn=wake_fn,
        open_tasks_fn=open_tasks_fn,
        definition_fn=(lambda agent: definition)
        if definition is not None
        else (lambda agent: {"listen_for": ["tasks"]}),
        debounce_s=0.0,
    )
    return sp, started, asked, woke_at


def _run_wakes(sp) -> None:
    sp._wake_loop(AGENT)  # returns once wake_fn has set the stop


# --------------------------------------------------------------------------- the four asked for --- #
def test_a_wake_with_no_open_task_starts_no_worker_and_says_why(tmp_path, capsys):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, asked, _ = _spawner(tmp_path, open_tasks=[])
    _run_wakes(sp)
    assert started == []
    assert asked == [(AGENT, ("active", "stalled", "queued"))]
    assert sp.state[AGENT].wakes_skipped == 1
    assert sp.state[AGENT].wakes == 0  # on_wake was never reached
    lines = [ln for ln in capsys.readouterr().err.splitlines() if "wake skipped" in ln]
    assert len(lines) == 1
    assert "listens for tasks only" in lines[0] and "active/stalled/queued" in lines[0]
    assert sp.snapshot()["agents"][AGENT]["wakes_skipped"] == 1


def test_a_wake_with_an_open_task_starts_a_worker_within_a_second(tmp_path):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, _, woke_at = _spawner(tmp_path, open_tasks=["task-1"])
    _run_wakes(sp)
    assert [a for a, _ in started] == [AGENT]
    assert started[0][1] - woke_at[0] < 1.0
    assert sp.state[AGENT].trigger == "wake"
    assert sp.state[AGENT].wakes_skipped == 0


def test_a_task_list_that_was_not_read_starts_the_worker_as_before(tmp_path, capsys):
    """Not seen is not "none there"."""
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, asked, _ = _spawner(tmp_path, open_tasks=None)
    _run_wakes(sp)
    assert [a for a, _ in started] == [AGENT]
    assert asked  # it did ask
    assert "could not be read" in capsys.readouterr().err


@pytest.mark.parametrize("listen", [["tasks", "messages"], ["tasks", "dms"], ["tasks", "records"], ["dms"]])
def test_an_agent_that_listens_for_more_than_tasks_starts_as_before(tmp_path, listen):
    _crew_file(tmp_path)
    _note(AGENT, listen)
    sp, started, asked, _ = _spawner(tmp_path, open_tasks=[])
    _run_wakes(sp)
    assert [a for a, _ in started] == [AGENT]
    assert asked == []  # the node is not even asked


# ------------------------------------------------------------------------------- not known = start --- #
def test_no_note_of_what_it_listens_for_starts_as_before(tmp_path):
    """A worker older than the field (or one that never ran here) left no `listen`."""
    _crew_file(tmp_path)
    _note(AGENT, None)
    sp, started, asked, _ = _spawner(tmp_path, open_tasks=[])
    _run_wakes(sp)
    assert [a for a, _ in started] == [AGENT]
    assert asked == []


def test_a_note_older_than_a_crew_file_is_not_trusted(tmp_path):
    """The crew may have added "messages" since; only its next worker can say."""
    _note(AGENT, ["tasks"], age_s=60)
    _crew_file(tmp_path)  # written after the note
    sp, started, asked, _ = _spawner(tmp_path, open_tasks=[])
    _run_wakes(sp)
    assert [a for a, _ in started] == [AGENT]
    assert asked == []


def test_a_node_defined_agent_whose_definition_now_listens_for_messages_starts(tmp_path):
    """No crew file: the definition on the node is read at the wake, because the owner can change it
    there without anything on this computer changing."""
    _note(AGENT, ["tasks"])
    sp, started, asked, _ = _spawner(tmp_path, open_tasks=[], definition={"listen_for": ["tasks", "messages"]})
    _run_wakes(sp)
    assert [a for a, _ in started] == [AGENT]
    assert asked == []


def test_a_node_defined_agent_whose_definition_was_not_read_starts(tmp_path):
    _note(AGENT, ["tasks"])
    sp, started, asked, _ = _spawner(tmp_path, open_tasks=[])
    sp.definition_fn = lambda agent: None
    _run_wakes(sp)
    assert [a for a, _ in started] == [AGENT]
    assert asked == []


def test_a_node_defined_tasks_only_agent_with_no_task_is_skipped(tmp_path):
    _note(AGENT, ["tasks"])
    sp, started, asked, _ = _spawner(tmp_path, open_tasks=[], definition={"name": "solo"})  # listen_for absent = tasks
    _run_wakes(sp)
    assert started == []
    assert asked == [(AGENT, ("active", "stalled", "queued"))]


# ------------------------------------------------------------------ the spawner's own starts stay --- #
@pytest.mark.parametrize("trigger", ["poll", "records", "dirty", "queued"])
def test_the_spawners_own_starts_are_not_checked(tmp_path, trigger):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, asked, _ = _spawner(tmp_path, open_tasks=[], wakes=0)
    sp.on_wake(AGENT, trigger=trigger)
    assert [a for a, _ in started] == [AGENT]
    assert sp.state[AGENT].trigger == trigger
    assert asked == []


def test_a_wake_while_a_worker_runs_is_still_queued_behind_it(tmp_path):
    """A busy agent goes to on_wake untouched: the dirty re-run is the spawner's own start."""
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, asked, _ = _spawner(tmp_path, open_tasks=[], wakes=1)
    sp.on_wake(AGENT, trigger="poll")  # a worker is running
    sp.state[AGENT].started_at -= 10  # outside the coalescing window
    _run_wakes(sp)
    assert len(started) == 1
    assert sp.state[AGENT].dirty is True
    assert asked == []


# ---------------------------------------------------------------------------- the note and the read --- #
def test_the_worker_notes_what_it_listens_for(monkeypatch):
    monkeypatch.setenv(spawn_state.SPAWN_AGENT_ENV, AGENT)
    spawn_state.note_subscribed([], listen=("tasks", "messages"))
    assert spawn_state.read_json(spawn_state.subscribed_file(AGENT)) == {"spaces": [], "listen": ["tasks", "messages"]}
    spawn_state.note_subscribed([{"space": "s"}])  # an older caller: no listen field, spaces as before
    assert spawn_state.read_json(spawn_state.subscribed_file(AGENT)) == {"spaces": [{"space": "s"}]}


def test_the_task_list_read_stops_at_the_first_status_with_a_task_and_a_refusal_is_not_none(tmp_path, monkeypatch):
    import requests

    from crewaimeat.spawner import PRECHECK_STATUSES, Spawner

    asked: list[str] = []

    class Resp:
        status_code = 200

        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    def has_active(url, json=None, headers=None, timeout=None):
        asked.append(json["status"])
        return Resp({"ok": True, "data": {"tasks": [{"id": "t1"}] if json["status"] == "active" else []}})

    monkeypatch.setattr(requests, "post", has_active)
    sp = Spawner(agents=[AGENT], root=tmp_path, wake_fn=lambda *_: False)
    sp._allow_http_in_tests = True
    sp._port = 12345
    assert sp._open_tasks(AGENT, PRECHECK_STATUSES, first=True) == ["t1"]
    assert asked == ["active"]

    asked.clear()
    monkeypatch.setattr(
        requests,
        "post",
        lambda url, json=None, **k: asked.append(json["status"]) or Resp({"ok": True, "data": {"tasks": []}}),
    )
    assert sp._open_tasks(AGENT, PRECHECK_STATUSES, first=True) == []
    assert asked == list(PRECHECK_STATUSES)

    monkeypatch.setattr(requests, "post", lambda *a, **k: Resp({"ok": False, "error": {"code": "FORBIDDEN"}}))
    assert sp._open_tasks(AGENT, PRECHECK_STATUSES, first=True) is None

    class Refused:
        status_code = 403

    monkeypatch.setattr(requests, "post", lambda *a, **k: Refused())
    assert sp._open_tasks(AGENT, PRECHECK_STATUSES, first=True) is None


def test_the_check_covers_every_state_a_worker_acts_on():
    """aimeat-crewai's cycle: PROPOSE reads queued and active, EXECUTE reads active and stalled."""
    from crewaimeat.spawner import OPEN_WORK_STATUSES, PRECHECK_STATUSES

    assert set(PRECHECK_STATUSES) == {"queued", "active", "stalled"}
    assert set(OPEN_WORK_STATUSES) <= set(PRECHECK_STATUSES)
