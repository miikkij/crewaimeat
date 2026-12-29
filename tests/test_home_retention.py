"""The files beside `spawn/` that grew without a limit: `stats/`, `media/` and the connector's `serve.log`."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from crewaimeat import spawn_retention
from crewaimeat._home import aimeat_home

SETTINGS = ("SPAWN_STATS_RETENTION_DAYS", "SPAWN_MEDIA_RETENTION_DAYS", "SERVE_LOG_MAX_MB")


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)


def _file(folder: str, name: str, days_old: float, body: bytes = b"x") -> Path:
    path = Path(aimeat_home()) / folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    then = time.time() - days_old * 86400
    os.utime(path, (then, then))
    return path


def _pass() -> str:
    said: list[str] = []
    spawn_retention.run_pass(list, said.append)
    return "\n".join(said)


def _serve_log(body: bytes) -> Path:
    path = Path(aimeat_home()) / "serve.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


MB = 1_000_000


# --- stats and media --------------------------------------------------------------------------------


def test_without_a_setting_no_stats_and_no_media_are_removed():
    kept = [_file("stats", "runs-2015-10.jsonl", 4000), _file("media", "only-copy.png", 4000)]
    said = _pass()
    assert all(p.exists() for p in kept)
    assert "stats" not in said and "media" not in said


def test_old_stats_and_media_go_and_the_newer_stay(monkeypatch):
    monkeypatch.setenv("SPAWN_STATS_RETENTION_DAYS", "400")
    monkeypatch.setenv("SPAWN_MEDIA_RETENTION_DAYS", "365")
    old = [_file("stats", "runs-2025-10.jsonl", 401), _file("media", "old.png", 366)]
    new = [_file("stats", "runs-2025-12.jsonl", 399), _file("media", "new.png", 364)]
    said = _pass()
    assert [p.exists() for p in old] == [False, False]
    assert [p.exists() for p in new] == [True, True]
    assert "removed 1 stats files (0.0 MB, older than 400 d)" in said
    assert "removed 1 media files (0.0 MB, older than 365 d)" in said


def test_a_file_that_the_package_did_not_write_stays(monkeypatch):
    monkeypatch.setenv("SPAWN_STATS_RETENTION_DAYS", "1")
    monkeypatch.setenv("SPAWN_MEDIA_RETENTION_DAYS", "1")
    kept = [_file("stats", "my-notes.txt", 900), _file("media", "clip.mp4", 900)]
    _pass()
    assert all(p.exists() for p in kept)


def test_the_memory_databases_are_never_touched(monkeypatch):
    monkeypatch.setenv("SPAWN_STATS_RETENTION_DAYS", "1")
    monkeypatch.setenv("SPAWN_MEDIA_RETENTION_DAYS", "1")
    home = Path(aimeat_home())
    kept = [_file(".", "local_memory.db", 2000), _file(".", "brains.db", 2000), _file("crew_memory", "a.db", 2000)]
    _pass()
    assert all(p.exists() for p in kept), home


def test_the_days_can_be_set_and_zero_keeps_everything(monkeypatch):
    stats, media = _file("stats", "runs-2025-10.jsonl", 20), _file("media", "m.png", 2000)
    monkeypatch.setenv("SPAWN_STATS_RETENTION_DAYS", "10")
    monkeypatch.setenv("SPAWN_MEDIA_RETENTION_DAYS", "0")
    _pass()
    assert not stats.exists()
    assert media.exists()


def test_a_value_that_is_no_number_removes_nothing_and_says_so(monkeypatch):
    stats = _file("stats", "runs-2025-10.jsonl", 2000)
    monkeypatch.setenv("SPAWN_STATS_RETENTION_DAYS", "one year")
    said = _pass()
    assert stats.exists()
    assert "SPAWN_STATS_RETENTION_DAYS='one year' is not a whole number of days" in said


# --- serve.log --------------------------------------------------------------------------------------


def test_a_serve_log_over_its_limit_is_copied_and_emptied_in_place(monkeypatch):
    monkeypatch.setattr(spawn_retention, "CAN_TRIM_OPEN_LOG", True)
    monkeypatch.setenv("SERVE_LOG_MAX_MB", "1")
    log = _serve_log(b"a" * (MB + 5))
    before = log.stat().st_ino
    said = _pass()
    assert log.stat().st_size == 0
    assert log.stat().st_ino == before, "the same file: the connector holds it open"
    assert log.with_name("serve.log.1").stat().st_size == MB + 5
    assert "serve.log was over 1 MB" in said


def test_a_second_trim_replaces_the_first_copy(monkeypatch):
    monkeypatch.setattr(spawn_retention, "CAN_TRIM_OPEN_LOG", True)
    monkeypatch.setenv("SERVE_LOG_MAX_MB", "1")
    _serve_log(b"a" * (MB + 1))
    _pass()
    log = _serve_log(b"b" * (MB + 2))
    _pass()
    assert log.with_name("serve.log.1").read_bytes() == b"b" * (MB + 2)
    assert sorted(p.name for p in log.parent.glob("serve.log*")) == ["serve.log", "serve.log.1"]


@pytest.mark.parametrize("value", ["0", "lots", "-1"])
def test_off_or_not_a_number_leaves_the_serve_log(monkeypatch, value):
    monkeypatch.setattr(spawn_retention, "CAN_TRIM_OPEN_LOG", True)
    monkeypatch.setenv("SERVE_LOG_MAX_MB", value)
    log = _serve_log(b"a" * (2 * MB))
    said = _pass()
    assert log.stat().st_size == 2 * MB
    assert ("SERVE_LOG_MAX_MB" in said) is (value != "0")


def test_the_default_limit_is_a_hundred_megabytes(monkeypatch):
    monkeypatch.setattr(spawn_retention, "CAN_TRIM_OPEN_LOG", True)
    log = _serve_log(b"a" * (2 * MB))
    assert spawn_retention.SERVE_LOG_MB_DEFAULT == 100
    assert "serve.log" not in _pass()
    assert log.stat().st_size == 2 * MB


def test_where_an_open_log_cannot_be_emptied_it_is_left_and_named(monkeypatch):
    monkeypatch.setattr(spawn_retention, "CAN_TRIM_OPEN_LOG", False)
    monkeypatch.setenv("SERVE_LOG_MAX_MB", "1")
    log = _serve_log(b"a" * (2 * MB))
    said = _pass()
    assert log.stat().st_size == 2 * MB
    assert "serve.log is 2 MB, over its limit of 1 MB, and was left" in said


def test_a_full_disk_still_empties_the_log(monkeypatch):
    """The copy cannot be written on a full disk. The space matters more there than the old lines."""

    def no_room(*_a, **_k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(spawn_retention, "CAN_TRIM_OPEN_LOG", True)
    monkeypatch.setattr(spawn_retention.shutil, "copyfileobj", no_room)
    monkeypatch.setenv("SERVE_LOG_MAX_MB", "1")
    log = _serve_log(b"a" * (2 * MB))
    said = _pass()
    assert log.stat().st_size == 0
    assert "the disk is full" in said


def test_a_copy_that_fails_for_another_reason_leaves_the_log(monkeypatch):
    def refused(*_a, **_k):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(spawn_retention, "CAN_TRIM_OPEN_LOG", True)
    monkeypatch.setattr(spawn_retention.shutil, "copyfileobj", refused)
    monkeypatch.setenv("SERVE_LOG_MAX_MB", "1")
    log = _serve_log(b"a" * (2 * MB))
    said = _pass()
    assert log.stat().st_size == 2 * MB
    assert "serve.log could not be trimmed" in said


def test_the_loop_looks_at_the_serve_log_between_two_daily_passes(monkeypatch):
    monkeypatch.setattr(spawn_retention, "CAN_TRIM_OPEN_LOG", True)
    monkeypatch.setattr(spawn_retention, "SERVE_LOG_INTERVAL_S", 0.02)
    monkeypatch.setenv("SERVE_LOG_MAX_MB", "1")
    said: list[str] = []
    stop = threading.Event()
    t = threading.Thread(target=spawn_retention.loop, args=(stop, list, said.append, 3600.0), daemon=True)
    t.start()
    deadline = time.monotonic() + 5
    while not said and time.monotonic() < deadline:
        time.sleep(0.01)
    log = _serve_log(b"a" * (2 * MB))
    while not log.with_name("serve.log.1").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.set()
    t.join(timeout=5)
    assert log.stat().st_size == 0
    assert len([line for line in said if "removed" in line]) == 1, "one daily pass, not one per look"


@pytest.mark.local_process
@pytest.mark.skipif(os.name != "posix", reason="only POSIX keeps append on a handle that a child inherits")
def test_a_process_that_holds_the_log_open_writes_on_from_its_start(monkeypatch):
    """The connector's own case: a child that inherited the append handle."""
    monkeypatch.setenv("SERVE_LOG_MAX_MB", "1")
    log = _serve_log(b"a" * (2 * MB))
    code = "import sys\nfor line in sys.stdin:\n    sys.stdout.write(line)\n    sys.stdout.flush()\n"
    with log.open("ab") as handle:
        child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=handle)
    assert child.stdin is not None
    _pass()
    child.communicate(b"after\n", timeout=20)
    assert log.read_bytes() == b"after\n"
