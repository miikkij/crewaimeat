"""A wake the connector describes starts a worker only for a kind the agent listens for.

Suositus 01 vaihe B (docs/internal/2026-12-20-suositus-01-spawner-kysyy-ennen-kaynnistysta.md). A
connector built from aimeat-protocol cd3fd4bdd8 onward answers `/local/wake/next` with
`data.wake.kinds` (per kind: `live`, `backlog`, `new`); aimeat 4.7.0 and older answer `{"woke": true}`
only, and for those the vaihe A check (tests/test_spawner_wake_precheck.py) still decides.

Deterministic: no node, no socket, no process. The wake loop is driven by `wake_fn`, which returns
the report the way `_park` hands it on, and `_park`'s own reading of the HTTP answer is tested with a
fake `requests.get`.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from crewaimeat import spawn_state

AGENT = "solo#owner1@node1"
KINDS = ("task", "record", "dm", "message", "definition", "cancelled", "v2", "reaction")


@pytest.fixture(autouse=True)
def _own_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "home"))


class FakeProc:
    def __init__(self, pid: int) -> None:
        self.pid = pid

    def poll(self):
        return None


def report(source: str = "backlog", **counts: tuple[int, int]) -> dict:
    """A wake report in the shape the connector documents: every kind present, zeros included.
    `counts` maps a kind to (live, backlog)."""
    kinds = {k: {"live": 0, "backlog": 0, "new": 0} for k in KINDS}
    for kind, (live, backlog) in counts.items():
        kinds[kind] = {"live": live, "backlog": backlog, "new": live}
    return {"source": source, "new": 0, "since": "2026-12-20T10:44:54.239Z", "kinds": kinds, "reconnects": 2}


def _note(agent: str, listen) -> None:
    payload: dict = {"spaces": []}
    if listen is not None:
        payload["listen"] = listen
    spawn_state.write_json(spawn_state.subscribed_file(agent), payload)


def _crew_file(root: Path, name: str = "solo") -> None:
    crews = root / "crews"
    crews.mkdir(parents=True, exist_ok=True)
    (crews / f"{name}_crew.py").write_text(
        f'AGENT_NAME = "{name}"\nRUN_MODE = "spawn"\ndef build_domain(ctx):\n    return [], []\n', encoding="utf-8"
    )


def _spawner(root: Path, wakes: list, *, open_tasks=(), definition=None, queued=None):
    """A spawner whose single agent is woken once per item of `wakes` (each what `_park` returns).
    `queued` is the node's queued task rows (None: not read)."""
    from crewaimeat.spawner import Spawner

    started: list[float] = []
    asked: list[tuple] = []
    woke_at: list[float] = []
    queue = list(wakes)

    def wake_fn(agent, timeout_s):
        if not queue:
            sp._stop.set()
            return False
        woke_at.append(time.monotonic())
        return queue.pop(0)

    def spawn_fn(agent, run_id):
        started.append(time.monotonic())
        return FakeProc(9200 + len(started))

    def open_tasks_fn(agent, statuses):
        asked.append(tuple(statuses))
        return list(open_tasks) if open_tasks is not None else None

    sp = Spawner(
        agents=[AGENT],
        root=root,
        spawn_fn=spawn_fn,
        wake_fn=wake_fn,
        open_tasks_fn=open_tasks_fn,
        queued_tasks_fn=lambda agent: (asked.append(("queued",)), queued)[1],
        definition_fn=lambda agent: definition if definition is not None else {"listen_for": ["tasks"]},
        debounce_s=0.0,
    )
    return sp, started, asked, woke_at


def _skipped_lines(capsys) -> list[str]:
    return [ln for ln in capsys.readouterr().err.splitlines() if "wake skipped" in ln]


# ------------------------------------------------------------------------------- the new answer --- #
def test_a_message_in_the_backlog_of_a_tasks_only_agent_starts_nothing_and_asks_the_node_nothing(tmp_path, capsys):
    """The case of probability-creator and sanity-checker: an unread owner message re-sent at every
    reconnect to an agent that listens for tasks only."""
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, asked, _ = _spawner(tmp_path, [report(message=(0, 1))])
    sp._wake_loop(AGENT)
    assert started == []
    assert asked == []  # the report decided: no node read
    assert sp.state[AGENT].wakes_skipped == 1
    assert sp.state[AGENT].wakes == 0
    lines = _skipped_lines(capsys)
    assert len(lines) == 1
    assert "came for message 1" in lines[0] and "['tasks']" in lines[0]


def test_a_task_in_the_report_starts_a_worker_within_a_second_without_a_node_read(tmp_path):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, asked, woke_at = _spawner(tmp_path, [report("live", task=(1, 0))])
    sp._wake_loop(AGENT)
    assert len(started) == 1
    assert started[0] - woke_at[0] < 1.0
    assert asked == []


PLANNED = {"id": "t-wait", "status": "queued", "todos": [{"id": "todo-1", "status": "pending"}]}
UNPLANNED = {"id": "t-new", "status": "queued", "todos": []}


def test_a_resent_task_that_waits_for_a_person_starts_nothing(tmp_path, capsys):
    """web-researcher 2026-12-20: its contract-check task held at the owner's start (exchange:write),
    planned at 04:01, re-sent in every reconnect's backlog: 23 worker starts in one day."""
    _crew_file(tmp_path)
    _note(AGENT, ["tasks", "records"])
    sp, started, asked, _ = _spawner(tmp_path, [report(task=(0, 1), message=(0, 1))], open_tasks=[], queued=[PLANNED])
    sp._wake_loop(AGENT)
    assert started == []
    assert asked == [("active", "stalled"), ("queued",)]
    assert sp.state[AGENT].wakes_skipped == 1
    line = _skipped_lines(capsys)[0]
    assert "re-sent tasks it had already told" in line and "wait for a person" in line


@pytest.mark.parametrize(
    "open_tasks, queued",
    [
        (["t-active"], [PLANNED]),  # an active or stalled task: EXECUTE has work (the last worker may have left it)
        ([], [PLANNED, UNPLANNED]),  # a queued task with no plan: PROPOSE has work
        (None, [PLANNED]),  # the active/stalled list was not read
        ([], None),  # the queued list was not read
    ],
)
def test_a_resent_task_a_worker_could_act_on_or_could_not_be_read_starts(tmp_path, open_tasks, queued):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, _, _ = _spawner(tmp_path, [report(task=(0, 1))], open_tasks=open_tasks, queued=queued)
    sp._wake_loop(AGENT)
    assert len(started) == 1


def test_a_task_new_to_the_connector_starts_without_a_node_read(tmp_path):
    """After a connector restart every backlog item is new: the first worker plans what it finds."""
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    r = report(task=(0, 1))
    r["kinds"]["task"]["new"] = 1
    sp, started, asked, _ = _spawner(tmp_path, [r], open_tasks=[], queued=[PLANNED])
    sp._wake_loop(AGENT)
    assert len(started) == 1
    assert asked == []


def test_a_resent_task_beside_a_record_starts_without_a_node_read(tmp_path):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks", "records"])
    sp, started, asked, _ = _spawner(tmp_path, [report(task=(0, 1), record=(1, 0))], open_tasks=[], queued=[PLANNED])
    sp._wake_loop(AGENT)
    assert len(started) == 1
    assert asked == []


def test_a_report_without_new_is_not_read_as_resent(tmp_path):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    r = report(task=(0, 1))
    del r["kinds"]["task"]["new"]
    sp, started, asked, _ = _spawner(tmp_path, [r], open_tasks=[], queued=[PLANNED])
    sp._wake_loop(AGENT)
    assert len(started) == 1
    assert asked == []


def test_a_resent_waiting_task_while_a_worker_runs_does_not_mark_it_dirty(tmp_path):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, _, _ = _spawner(tmp_path, [report(task=(0, 1))], open_tasks=[], queued=[PLANNED])
    sp.on_wake(AGENT, trigger="poll")
    sp.state[AGENT].started_at -= 10
    sp._wake_loop(AGENT)
    assert len(started) == 1
    assert sp.state[AGENT].dirty is False


def test_the_queued_read_keeps_the_rows_and_a_refusal_is_not_none(tmp_path, monkeypatch):
    import requests

    from crewaimeat.spawner import Spawner

    class Resp:
        status_code = 200

        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    monkeypatch.setattr(requests, "post", lambda *a, **k: Resp({"ok": True, "data": {"tasks": [PLANNED, UNPLANNED]}}))
    sp = Spawner(agents=[AGENT], root=tmp_path, wake_fn=lambda *_: False)
    sp._allow_http_in_tests = True
    sp._port = 12345
    assert sp._unplanned_queued(AGENT) == ["t-new"]
    monkeypatch.setattr(requests, "post", lambda *a, **k: Resp({"ok": False, "error": {"code": "FORBIDDEN"}}))
    assert sp._unplanned_queued(AGENT) is None


def test_a_cancellation_alone_starts_nothing(tmp_path, capsys):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, _, _ = _spawner(tmp_path, [report("live", cancelled=(1, 0))])
    sp._wake_loop(AGENT)
    assert started == []
    assert "came for cancelled 1" in _skipped_lines(capsys)[0]


@pytest.mark.parametrize("kind", ["v2", "reaction"])
def test_a_v2_notice_or_a_mark_alone_starts_nothing(tmp_path, capsys, kind):
    """The connector counts an agent v2 turn or task and a mark on the agent's message (aimeat-protocol,
    suositus 12 part D); no crew here reads them, so they start no worker for any listener."""
    _crew_file(tmp_path)
    _note(AGENT, ["tasks", "records", "dms", "messages"])
    sp, started, _, _ = _spawner(tmp_path, [report("live", **{kind: (1, 0)})])
    sp._wake_loop(AGENT)
    assert started == []
    assert f"came for {kind} 1" in _skipped_lines(capsys)[0]


@pytest.mark.parametrize(
    "listen, kind",
    [
        (["tasks", "messages"], "message"),
        (["tasks", "dms"], "dm"),
        (["tasks", "records"], "record"),
        (["tasks", "records"], "definition"),
        (["dms"], "dm"),
    ],
)
def test_a_kind_the_agent_listens_for_starts_a_worker(tmp_path, listen, kind):
    _crew_file(tmp_path)
    _note(AGENT, listen)
    sp, started, asked, _ = _spawner(tmp_path, [report(**{kind: (0, 1)})])
    sp._wake_loop(AGENT)
    assert len(started) == 1
    assert asked == []


@pytest.mark.parametrize(
    "listen, kind",
    [(["dms"], "message"), (["dms"], "task"), (["tasks", "dms"], "record"), (["tasks", "messages"], "definition")],
)
def test_a_kind_the_agent_does_not_listen_for_starts_nothing(tmp_path, listen, kind):
    _crew_file(tmp_path)
    _note(AGENT, listen)
    sp, started, _, _ = _spawner(tmp_path, [report(**{kind: (1, 0)})])
    sp._wake_loop(AGENT)
    assert started == []
    assert sp.state[AGENT].wakes_skipped == 1


def test_no_note_of_what_it_listens_for_starts_as_before(tmp_path):
    _crew_file(tmp_path)
    _note(AGENT, None)
    sp, started, _, _ = _spawner(tmp_path, [report(message=(0, 1))])
    sp._wake_loop(AGENT)
    assert len(started) == 1


def test_a_published_definition_that_now_listens_for_messages_starts_the_node_defined_agent(tmp_path):
    """No crew file: the definition is read at the wake, and a surface the note lacks makes what the
    agent listens for unknown, so the definition-only wake starts the worker that will hear it."""
    _note(AGENT, ["tasks"])
    sp, started, _, _ = _spawner(
        tmp_path, [report("live", definition=(1, 0))], definition={"listen_for": ["tasks", "messages"]}
    )
    sp._wake_loop(AGENT)
    assert len(started) == 1


def test_a_node_defined_tasks_only_agent_skips_a_message_wake(tmp_path):
    _note(AGENT, ["tasks"])
    sp, started, _, _ = _spawner(tmp_path, [report(message=(0, 1))], definition={"listen_for": ["tasks"]})
    sp._wake_loop(AGENT)
    assert started == []


def test_a_kind_this_code_does_not_know_starts_as_before(tmp_path):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    r = report(message=(0, 1))
    r["kinds"]["something_new"] = {"live": 1, "backlog": 0, "new": 1}
    sp, started, _, _ = _spawner(tmp_path, [r])
    sp._wake_loop(AGENT)
    assert len(started) == 1


def test_a_report_with_nothing_counted_starts_as_before(tmp_path):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, _, _ = _spawner(tmp_path, [report()])
    sp._wake_loop(AGENT)
    assert len(started) == 1


@pytest.mark.parametrize("bad", [{"kinds": "task"}, {"kinds": {"task": 1}}, {"kinds": {"task": {"live": "1"}}}, {}])
def test_a_report_of_another_shape_is_read_as_the_old_answer(tmp_path, bad):
    """Not the documented shape: the vaihe A check decides, so the node is asked."""
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, asked, _ = _spawner(tmp_path, [bad or True], open_tasks=[])
    sp._wake_loop(AGENT)
    assert started == []
    assert asked == [("active", "stalled", "queued")]


def test_a_report_for_nobody_while_a_worker_runs_does_not_mark_it_dirty(tmp_path):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, _, _ = _spawner(tmp_path, [report(message=(0, 1))])
    sp.on_wake(AGENT, trigger="poll")  # a worker is running
    sp.state[AGENT].started_at -= 10
    sp._wake_loop(AGENT)
    assert len(started) == 1
    assert sp.state[AGENT].dirty is False


def test_a_task_while_a_worker_runs_marks_it_dirty(tmp_path):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, _, _ = _spawner(tmp_path, [report("live", task=(1, 0))])
    sp.on_wake(AGENT, trigger="poll")
    sp.state[AGENT].started_at -= 10
    sp._wake_loop(AGENT)
    assert len(started) == 1
    assert sp.state[AGENT].dirty is True


# ------------------------------------------------------------------------------- the old answer --- #
def test_the_old_answer_still_asks_the_node(tmp_path, capsys):
    """aimeat 4.7.0: `{"woke": true}`, which `_park` hands on as True."""
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, asked, _ = _spawner(tmp_path, [True], open_tasks=[])
    sp._wake_loop(AGENT)
    assert started == []
    assert asked == [("active", "stalled", "queued")]
    assert "the node holds no active/stalled/queued task" in _skipped_lines(capsys)[0]


def test_the_old_answer_with_a_task_on_the_node_starts(tmp_path):
    _crew_file(tmp_path)
    _note(AGENT, ["tasks"])
    sp, started, _, _ = _spawner(tmp_path, [True], open_tasks=["t1"])
    sp._wake_loop(AGENT)
    assert len(started) == 1


# ------------------------------------------------------------------------------ _park reads HTTP --- #
class _Resp:
    def __init__(self, status: int, body=None) -> None:
        self.status_code = status
        self._body = body
        self.text = "" if body is None else str(body)

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


@pytest.mark.parametrize(
    "resp, expected",
    [
        (_Resp(204), False),
        (_Resp(200, {"ok": True, "data": {"agent": "solo", "woke": True}}), True),
        (_Resp(200, None), True),
        (_Resp(200, {"ok": True, "data": {"woke": True, "wake": {}}}), True),
        (_Resp(200, {"ok": True, "data": {"woke": True, "wake": report(message=(0, 1))}}), report(message=(0, 1))),
    ],
)
def test_park_hands_on_the_report_when_the_connector_sends_one(tmp_path, monkeypatch, resp, expected):
    import requests

    from crewaimeat.spawner import Spawner

    seen: list[dict] = []

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.append({"url": url, "params": params})
        return resp

    monkeypatch.setattr(requests, "get", fake_get)
    sp = Spawner(agents=[AGENT], root=tmp_path)
    sp._allow_http_in_tests = True
    sp._port = 12345
    assert sp._park(AGENT, 1.0) == expected
    assert seen[0]["url"].endswith("/local/wake/next")
