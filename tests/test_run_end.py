"""Why a run ended: RUN_TIME_LIMIT, RUN_OUT_OF_MEMORY, RUN_DISK_FULL in the audit record and on the task.

The memory rule is POSIX only. Its parts are tested here on every platform with files that have the
shape of /proc and /sys/fs/cgroup; a real kill by the kernel is not.
"""

from __future__ import annotations

import errno
import sqlite3

import pytest
from test_spawner import make_spawner

from crewaimeat import lifecycle, run_end, run_once, spawn_state, spawner


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(spawner.FAIL_ENDED_ENV, raising=False)
    monkeypatch.setattr(run_end, "_disk_full_seen", False)
    monkeypatch.setattr(run_end, "disk_is_full", lambda path: False)


class Node:
    """The two tools the spawner uses, with what was failed."""

    def __init__(self, *tasks: tuple[str, str]) -> None:
        self.tasks = [{"id": tid, "status": status} for tid, status in tasks]
        self.failed: dict[str, str] = {}

    def __call__(self, agent: str, tool: str, args: dict):
        if tool == "aimeat_task_list":
            return {"tasks": self.tasks}
        assert tool == "aimeat_task_fail"
        self.failed[args["task_id"]] = args["message"]
        return {"ok": True}


def _audit(spawned, n: int = 0) -> dict:
    agent, run_id, _ = spawned[n]
    return spawn_state.read_json(spawn_state.audit_file(agent, run_id)) or {}


def _time_out(sp) -> None:
    sp.state["a"].started_at -= 31
    sp.reap()


# ── the time limit ────────────────────────────────────────────────────────────────────────────────
def test_a_run_ended_at_its_time_limit_says_so_in_its_record():
    sp, spawned = make_spawner(["a"], run_timeout_s=30)
    sp.on_wake("a")
    _time_out(sp)
    run = _audit(spawned)
    assert run["end_code"] == "RUN_TIME_LIMIT"
    assert "30 seconds" in run["end_reason"] and "smaller job" in run["end_reason"]


def test_an_ordinary_end_has_no_code():
    sp, spawned = make_spawner(["a"])
    sp.on_wake("a")
    spawned[0][2].finish(1)
    sp.reap()
    assert "end_code" not in _audit(spawned)


def test_the_task_is_failed_after_the_last_re_run(monkeypatch):
    monkeypatch.setenv("SPAWN_FAIL_ENDED_TASKS", "true")
    node = Node(("t1", "active"), ("t2", "active"), ("t3", "completed"))
    sp, spawned = make_spawner(["a"], run_timeout_s=30, call_fn=node)
    sp.on_wake("a")
    _time_out(sp)
    assert node.failed == {}, "the first timeout gets its one re-run, so the task is not failed yet"
    spawn_state.merge_audit("a", spawned[1][1], {"tasks": ["t1"]})  # what the worker notes
    _time_out(sp)
    assert list(node.failed) == ["t1"], "a task this run did not start stays open"
    assert node.failed["t1"].startswith("RUN_TIME_LIMIT: ")
    assert len(spawned) == 2


def test_without_the_setting_the_task_stays_for_a_person():
    node = Node(("t1", "active"))
    sp, spawned = make_spawner(["a"], run_timeout_s=30, call_fn=node)
    sp.on_wake("a")
    _time_out(sp)
    _time_out(sp)
    assert node.failed == {}
    assert _audit(spawned, 1)["end_code"] == "RUN_TIME_LIMIT"


def test_a_run_ended_by_the_stop_of_the_spawner_has_no_code_and_keeps_its_task(monkeypatch):
    monkeypatch.setenv("SPAWN_FAIL_ENDED_TASKS", "true")
    node = Node(("t1", "active"))
    sp, spawned = make_spawner(["a"], call_fn=node, stop_grace_s=0.0)
    sp.on_wake("a")
    sp.stopping = True
    sp._shutdown()
    assert node.failed == {} and "end_code" not in _audit(spawned)


# ── memory ────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("code", [-9, 137])
def test_a_run_the_system_ended_for_memory(monkeypatch, code):
    monkeypatch.setattr(run_end, "POSIX", True)
    counts = iter([3, 4])
    monkeypatch.setattr(run_end, "oom_kills", lambda: next(counts))
    monkeypatch.setenv("SPAWN_FAIL_ENDED_TASKS", "1")
    node = Node(("t1", "active"))
    sp, spawned = make_spawner(["a"], call_fn=node)
    sp.on_wake("a")
    spawned[0][2].finish(code)
    sp.reap()
    assert _audit(spawned)["end_code"] == "RUN_OUT_OF_MEMORY"
    assert node.failed["t1"].startswith("RUN_OUT_OF_MEMORY: ") and "more memory" in node.failed["t1"]


@pytest.mark.parametrize(
    ("posix", "code", "before", "after", "said"),
    [
        (True, -9, 3, 4, True),
        (True, 137, None, None, True),  # the count is not readable: the signal is what there is
        (True, -9, 3, 3, False),  # somebody else sent it
        (True, -15, 3, 4, False),
        (False, -9, None, None, False),  # Windows has no such end
    ],
)
def test_when_a_kill_counts_as_memory(monkeypatch, posix, code, before, after, said):
    monkeypatch.setattr(run_end, "POSIX", posix)
    assert run_end.ended_for_memory(code, before, after) is said


def test_the_count_is_read_from_the_own_cgroup(tmp_path):
    proc, cgroup = tmp_path / "proc", tmp_path / "cgroup"
    (proc / "self").mkdir(parents=True)
    (cgroup / "box").mkdir(parents=True)
    assert run_end.oom_kills(proc, cgroup) is None
    (proc / "self" / "cgroup").write_text("0::/box\n", encoding="utf-8")
    (cgroup / "memory.events").write_text("low 0\noom 9\noom_kill 9\n", encoding="utf-8")
    assert run_end.oom_kills(proc, cgroup) == 9, "a path the mount does not hold: its root is the container"
    (cgroup / "box" / "memory.events").write_text("low 0\nhigh 0\noom 2\noom_kill 2\n", encoding="utf-8")
    assert run_end.oom_kills(proc, cgroup) == 2
    (proc / "self" / "cgroup").write_text("5:memory:/x\n", encoding="utf-8")
    assert run_end.oom_kills(proc, cgroup) is None, "cgroup v1"


# ── disk ──────────────────────────────────────────────────────────────────────────────────────────
def _full() -> OSError:
    return OSError(errno.ENOSPC, "No space left on device")


def test_a_full_disk_inside_a_run_gives_the_task_the_code():
    @run_end.disk_full_said
    def work():
        try:
            raise _full()
        except OSError as exc:
            raise RuntimeError("the tool failed") from exc

    with pytest.raises(run_end.DiskFull, match="^RUN_DISK_FULL: .*Free space"):
        work()
    assert run_end.disk_full_seen()


def test_another_error_is_not_touched():
    @run_end.disk_full_said
    def work():
        raise OSError(errno.EACCES, "Permission denied")

    with pytest.raises(PermissionError):
        work()
    assert not run_end.disk_full_seen()


def test_a_full_database_file_is_a_full_disk():
    exc = sqlite3.OperationalError("database or disk is full")
    exc.sqlite_errorcode = 13
    assert run_end.is_disk_full(exc)


def test_the_crews_own_kickoff_says_it(monkeypatch):
    """The daemon fails the task with this exception's text, so the code has to be in it."""
    from crewaimeat import aimeat_crew

    class Crew:
        def kickoff(self):
            raise _full()

    monkeypatch.setattr(aimeat_crew, "_record_run", lambda *a, **k: None)
    monkeypatch.setattr("crewaimeat.run_stats.snapshot", lambda crew: None)
    monkeypatch.setattr("crewaimeat.run_stats.usage_of", lambda crew, before: {})
    crew = aimeat_crew._ClosingCrew(Crew(), None, agent_name="a", task_id="t", timer=None)
    with pytest.raises(run_end.DiskFull, match="RUN_DISK_FULL"):
        crew.kickoff()


def test_a_worker_that_cannot_start_for_it_fails_its_task_with_the_code():
    assert run_once._cannot_start_reason(_full()).startswith("RUN_DISK_FULL: ")


@pytest.mark.parametrize(("code", "exits"), [(0, 4), (1, 4), (2, 2), (3, 3)])
def test_the_worker_exits_4_after_a_full_disk(monkeypatch, code, exits):
    """0 too: the daemon fails the task and goes on, so its cycle ends well."""
    run_end.note_disk_full(_full())
    assert run_once._finish("a", 0.0, code) == exits


def test_the_spawner_names_a_full_disk(monkeypatch):
    sp, spawned = make_spawner(["a"])
    sp.on_wake("a")
    spawned[0][2].finish(run_end.EXIT_DISK_FULL)
    sp.reap()
    assert _audit(spawned)["end_code"] == "RUN_DISK_FULL"


@pytest.mark.parametrize(("code", "named"), [(1, True), (120, True), (0, False), (2, False)])
def test_a_worker_that_could_not_even_write_its_log(monkeypatch, code, named):
    """Python exits 120 when the last flush of its output fails, and it says nothing more."""
    monkeypatch.setattr(run_end, "disk_is_full", lambda path: True)
    sp, spawned = make_spawner(["a"])
    sp.on_wake("a")
    spawned[0][2].finish(code)
    sp.reap()
    assert (_audit(spawned).get("end_code") == "RUN_DISK_FULL") is named


def test_the_spawner_goes_on_when_its_own_files_cannot_be_written(monkeypatch, capsys):
    sp, spawned = make_spawner(["a"])

    def full(*a, **k):
        raise _full()

    monkeypatch.setattr(spawn_state, "write_json", full)
    sp.on_wake("a")
    assert sp.state["a"].busy, "the worker runs although its pid file could not be written"
    spawned[0][2].finish(0)
    sp.reap()
    sp.write_status()
    assert not sp.state["a"].busy
    assert "No space left on device" in capsys.readouterr().err


# ── what the worker notes ─────────────────────────────────────────────────────────────────────────
def test_a_worker_notes_the_tasks_it_starts(monkeypatch):
    monkeypatch.setenv(spawn_state.SPAWN_AGENT_ENV, "a")
    monkeypatch.setenv("AIMEAT_SPAWN_RUN_ID", "a-1")
    monkeypatch.setattr(spawn_state, "_started_tasks", [])
    spawn_state.note_task_started("t1")
    spawn_state.note_task_started("t2")
    spawn_state.note_task_started("t1")
    spawn_state.note_task_started(None)
    assert (spawn_state.read_json(spawn_state.audit_file("a", "a-1")) or {})["tasks"] == ["t1", "t2"]


def test_the_one_path_that_fails_open_tasks_still_says_cannot_start():
    """`fail_open_tasks` got a message and a choice of tasks; its first use is unchanged."""
    node = Node(("t1", "active"), ("t2", "stalled"))
    assert lifecycle.fail_open_tasks(node, "a", "no definition") == ["t1", "t2"]
    assert node.failed["t1"] == lifecycle.cannot_start_message("no definition")
