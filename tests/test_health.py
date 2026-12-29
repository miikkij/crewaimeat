"""`python -m crewaimeat.health`: the container's health check, answered from the files crewaimeat and the
connector write (suositus 06, 2026-12-21).

The four cases the container has used since 2026-10-02, a stale spawner heartbeat, a serve.json naming a
pid that is gone or that belongs to another program, and the promise that makes the check affordable
every minute: no aimeat_crewai, hence no crewai, is imported on the way.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from crewaimeat import health, serve_guard

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)


def _agent(home: Path, kind: str = "keys") -> None:
    folder = home / kind
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ("concierge@alice" + (".key" if kind == "keys" else ".token"))).write_text("x", encoding="utf-8")


def _heartbeat(home: Path, age_s: float) -> None:
    path = home / "spawn" / ".spawner_status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"updated": (NOW - timedelta(seconds=age_s)).isoformat()}), encoding="utf-8")


def _serve(home: Path, pid: int, port: int = 40999) -> None:
    (home / "serve.json").write_text(json.dumps({"pid": pid, "port": port, "schema": 3}), encoding="utf-8")


@pytest.mark.parametrize(
    ("stat", "dead"),
    [
        ("812 (node) Z 1 812 812 0 -1", True),  # ended, and its parent has not read the exit code
        ("812 (node) S 1 812 812 0 -1", False),
        ("812 (a) Z (b) S 1 812 812 0 -1", False),  # a program name may hold a bracket
        ("", False),  # not readable: as before, alive
    ],
)
def test_a_process_that_ended_and_was_not_reaped_is_dead(tmp_path, stat, dead):
    """A container's first process may not reap: the pid of a dead connector then still answers signal 0."""
    (tmp_path / "812").mkdir()
    (tmp_path / "812" / "stat").write_text(stat, encoding="utf-8")
    assert health._ended_unreaped(812, proc=tmp_path) is dead
    assert health._ended_unreaped(813, proc=tmp_path) is False


def test_not_sold_and_no_agent_is_healthy(tmp_path):
    code, line = health.check(sold=False, home=tmp_path, now=NOW)
    assert code == 0 and line.startswith("idle:")


def test_a_smoke_boot_requires_the_spawner_even_with_no_agent(tmp_path):
    # An empty container's spawner still writes its heartbeat (measured on crew119, 2026-12-21), so an
    # image whose spawner never starts fails its smoke boot, not its first sale.
    code, line = health.check(sold=False, home=tmp_path, now=NOW, require_spawner=True)
    assert code == 1 and "spawner is not running" in line
    _heartbeat(tmp_path, health.SPAWNER_STALE_S + 50)
    code, line = health.check(sold=False, home=tmp_path, now=NOW, require_spawner=True)
    assert code == 1 and "350s old" in line
    _heartbeat(tmp_path, 20)
    code, line = health.check(sold=False, home=tmp_path, now=NOW, require_spawner=True)
    assert code == 0 and "the spawner runs (heartbeat 20s)" in line
    # main() reads the real clock, so the heartbeat it judges is written against it.
    (tmp_path / "spawn" / ".spawner_status.json").write_text(
        json.dumps({"updated": datetime.now(UTC).isoformat()}), encoding="utf-8"
    )
    assert health.main(["--home", str(tmp_path), "--not-sold", "--require-spawner"]) == 0


def test_sold_without_an_agent_is_unhealthy(tmp_path):
    code, line = health.check(sold=True, home=tmp_path, now=NOW)
    assert code == 1 and "first credential was never written" in line


def test_an_agent_with_a_fresh_heartbeat_and_a_live_serve_is_healthy(tmp_path, monkeypatch):
    _agent(tmp_path, "keys")
    _agent(tmp_path, "tokens")
    _heartbeat(tmp_path, 20)
    _serve(tmp_path, os.getpid())
    monkeypatch.setattr(serve_guard, "is_foreign_pid", lambda pid: False)  # this test process plays the daemon
    code, line = health.check(sold=True, home=tmp_path, now=NOW)
    assert code == 0, line
    assert line.startswith("ok: 2 agent(s), spawner 20s, serve pid") and "port 40999" in line


def test_an_agent_on_a_place_not_yet_sold_is_still_checked(tmp_path):
    # A credential and no sale is not "idle": whatever is there must run.
    _agent(tmp_path)
    code, line = health.check(sold=False, home=tmp_path, now=NOW)
    assert code == 1 and "no spawner heartbeat" in line


def test_a_stale_heartbeat_is_unhealthy(tmp_path):
    _agent(tmp_path)
    _heartbeat(tmp_path, health.SPAWNER_STALE_S + 1)
    _serve(tmp_path, os.getpid())
    code, line = health.check(sold=True, home=tmp_path, now=NOW)
    assert code == 1 and "spawner heartbeat is 301s old" in line


def test_an_unreadable_heartbeat_is_unhealthy(tmp_path):
    _agent(tmp_path)
    (tmp_path / "spawn").mkdir()
    (tmp_path / "spawn" / ".spawner_status.json").write_text("{not json", encoding="utf-8")
    code, line = health.check(sold=True, home=tmp_path, now=NOW)
    assert code == 1 and "no readable spawner heartbeat" in line


def test_no_serve_json_is_unhealthy(tmp_path):
    _agent(tmp_path)
    _heartbeat(tmp_path, 5)
    code, line = health.check(sold=True, home=tmp_path, now=NOW)
    assert code == 1 and "no serve.json" in line


def test_a_serve_json_naming_a_gone_pid_is_unhealthy(tmp_path, monkeypatch):
    _agent(tmp_path)
    _heartbeat(tmp_path, 5)
    _serve(tmp_path, 4_000_000)
    monkeypatch.setattr(health, "_pid_alive", lambda pid: False)
    code, line = health.check(sold=True, home=tmp_path, now=NOW)
    assert code == 1 and "pid 4000000, which is gone" in line


@pytest.mark.local_process
def test_a_serve_json_naming_another_program_is_unhealthy(tmp_path, monkeypatch):
    # The pid reuse of a restarted container: serve.json from the old one names a pid that is now some
    # other live process of the new one (guestkoe90ysx4, 2026-12-04). Alive is not enough.
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        _agent(tmp_path)
        _heartbeat(tmp_path, 5)
        _serve(tmp_path, other.pid)
        monkeypatch.setenv("AIMEAT_HOME", str(tmp_path))
        code, line = health.check(sold=True, home=tmp_path, now=NOW)
        assert code == 1 and "which is another program" in line, line
    finally:
        other.kill()


def test_sold_comes_from_the_environment_when_no_flag_says(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AIMEAT_BASE_URL", "https://place.example")
    assert health.main(["--home", str(tmp_path)]) == 1
    assert "sold, but the crew has no agent" in capsys.readouterr().out
    monkeypatch.delenv("AIMEAT_BASE_URL")
    assert health.main(["--home", str(tmp_path)]) == 0
    assert health.main(["--home", str(tmp_path), "--sold"]) == 1


@pytest.mark.local_process
def test_the_command_imports_no_crewai(tmp_path):
    # Every minute, on half a core: importing aimeat_crewai drags in crewai (3.6 s measured 2026-12-21).
    code = (
        "import sys\n"
        "from crewaimeat.scaffold import main\n"
        f"rc = main(['health', '--not-sold', '--home', {str(tmp_path)!r}])\n"
        "heavy = sorted(m for m in sys.modules if m.split('.')[0] in ('crewai', 'aimeat_crewai', 'litellm'))\n"
        "assert not heavy, heavy\n"
        "sys.exit(rc)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("idle:")
