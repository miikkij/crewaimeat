"""The spawner's retention of run logs and audit records (suositus 12, part A).

The owner's numbers (2026-12-21): logs 60 days, audit records 180 days. An old file goes, a fresh one
stays, and a run that is still going keeps its files whatever their age. No real process, no node:
the files are made in this test's own AIMEAT_HOME and aged with os.utime.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

from crewaimeat import spawn_retention, spawn_state

DAY = 86400.0


def _file(path, days_old: float, body: str = "x" * 100):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    t = time.time() - days_old * DAY
    os.utime(path, (t, t))
    return path


def _run(agent: str, run_id: str, days_old: float):
    """One finished run as the spawner leaves it: a log and an audit record."""
    return (
        _file(spawn_state.log_file(agent, run_id), days_old),
        _file(spawn_state.audit_file(agent, run_id), days_old, '{"agent": "a"}'),
    )


def test_the_defaults_are_the_owners_numbers(monkeypatch):
    monkeypatch.delenv(spawn_retention.LOG_DAYS_ENV, raising=False)
    monkeypatch.delenv(spawn_retention.AUDIT_DAYS_ENV, raising=False)
    assert spawn_retention.retention_days(spawn_retention.LOG_DAYS_ENV, spawn_retention.LOG_DAYS_DEFAULT) == 60
    assert spawn_retention.retention_days(spawn_retention.AUDIT_DAYS_ENV, spawn_retention.AUDIT_DAYS_DEFAULT) == 180


@pytest.mark.parametrize(
    ("raw", "expected"), [("14", 14), (" 30 ", 30), ("0", 0), ("", 60), ("6o", None), ("-1", None)]
)
def test_retention_is_read_from_the_environment(monkeypatch, raw, expected):
    monkeypatch.setenv(spawn_retention.LOG_DAYS_ENV, raw)
    assert spawn_retention.retention_days(spawn_retention.LOG_DAYS_ENV, 60) == expected


def test_an_old_log_goes_and_a_fresh_one_stays():
    old_log, old_audit = _run("news-fetcher", "news-fetcher-1a0", days_old=61)
    new_log, new_audit = _run("news-fetcher", "news-fetcher-1a1", days_old=59)
    offers = _file(spawn_state.spawn_dir() / "logs" / "offers-20261001-000000.log", days_old=90)

    result = spawn_retention.sweep(60, 180)

    assert not old_log.exists() and not offers.exists(), "older than 60 days: removed"
    assert new_log.exists(), "younger than 60 days: kept"
    assert old_audit.exists() and new_audit.exists(), "audit records keep for 180 days"
    assert result.logs == 2 and result.log_bytes == 200 and result.audits == 0


def test_an_old_audit_record_goes_after_its_own_retention():
    _, old_audit = _run("postman", "postman-1a0", days_old=181)
    _, kept_audit = _run("postman", "postman-1a1", days_old=179)

    result = spawn_retention.sweep(60, 180)

    assert not old_audit.exists() and kept_audit.exists()
    assert result.audits == 1
    assert old_audit.parent.is_dir(), "the agent's audit folder stays: a worker may be writing into it"


def test_a_running_runs_files_are_kept_whatever_their_age():
    """The pid file names the run (the spawner writes it at start); its log and audit stay."""
    agent = "recorder#happydude500001@aimeat-finland-001-genesis"
    run_id = f"{agent}-1a0"
    log, audit = _run(agent, run_id, days_old=400)
    spawn_state.write_json(spawn_state.pid_file(agent), {"pid": 1, "run_id": run_id, "manager_pid": 2})
    other_log, _ = _run(agent, f"{agent}-0ff", days_old=400)

    result = spawn_retention.sweep(60, 180)

    assert log.exists() and audit.exists(), "a run still going keeps its log and its audit record"
    assert not other_log.exists(), "the same agent's finished run is removed"
    assert result.kept_running == 2


def test_a_run_the_spawner_holds_is_kept_without_a_pid_file():
    log, audit = _run("a", "a-1a0", days_old=400)
    spawn_retention.sweep(60, 180, running=[("a", "a-1a0")])
    assert log.exists() and audit.exists()


def test_retention_zero_keeps_everything_and_a_bad_value_removes_nothing(monkeypatch):
    log, audit = _run("a", "a-1a0", days_old=400)
    said: list[str] = []

    monkeypatch.setenv(spawn_retention.LOG_DAYS_ENV, "0")
    monkeypatch.setenv(spawn_retention.AUDIT_DAYS_ENV, "sixty")
    spawn_retention.run_pass(list, said.append)

    assert log.exists() and audit.exists()
    assert len(said) == 1
    assert "run logs all kept" in said[0] and "audit records NOT CLEANED" in said[0]
    assert "SPAWN_AUDIT_RETENTION_DAYS='sixty' is not a whole number of days" in said[0]


def test_one_line_says_how_many_and_how_much(monkeypatch):
    monkeypatch.delenv(spawn_retention.LOG_DAYS_ENV, raising=False)
    monkeypatch.delenv(spawn_retention.AUDIT_DAYS_ENV, raising=False)
    for i in range(3):
        _run("a", f"a-{i}", days_old=200)
    said: list[str] = []

    spawn_retention.run_pass(list, said.append)

    assert said == [
        "[spawner] retention: removed 3 run logs (0.0 MB, older than 60 d), "
        "removed 3 audit records (0.0 MB, older than 180 d)"
    ]


def test_the_spawner_runs_a_pass_at_start_in_its_own_thread_and_protects_its_workers():
    from crewaimeat.spawner import AgentState, Spawner

    log, audit = _run("a", "a-1a0", days_old=400)
    gone, _ = _run("b", "b-1a0", days_old=400)
    sp = Spawner(agents=["a"], spawn_fn=lambda *_: None, wake_fn=lambda *_: None, roster_fn=lambda: ["a"])
    sp.state["a"] = AgentState("a", proc=object(), run_id="a-1a0")

    thread = sp.start_retention()
    try:
        deadline = time.monotonic() + 5
        while gone.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert thread.name == "retention" and thread.daemon
        assert not gone.exists(), "the start's pass removed the old run"
        assert log.exists() and audit.exists(), "the worker the spawner is running kept its files"
    finally:
        sp._stop.set()
        thread.join(timeout=5)
    assert not thread.is_alive(), "the thread ends with the spawner"


def test_the_loop_passes_again_after_its_interval():
    passes: list[str] = []
    stop = threading.Event()
    t = threading.Thread(target=spawn_retention.loop, args=(stop, list, passes.append, 0.05), daemon=True)
    t.start()
    deadline = time.monotonic() + 5
    while len(passes) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.set()
    t.join(timeout=5)
    assert len(passes) >= 2
