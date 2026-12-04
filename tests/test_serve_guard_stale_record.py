"""A serve.json that names somebody else's process does not block the serve daemon for ever.

Test place guestkoe90ysx4, 2026-12-04: after a container restart serve.json still named pid 106, which
belonged to another process in the new container. `ensure_serve` refuses to start a second daemon while
the recorded pid is alive, so the watchdog retried for over an hour and a scheduled task never ran.
"""

from __future__ import annotations

import json
import os

import pytest

import crewaimeat.serve_guard as g

SERVE = "node /usr/lib/node_modules/aimeat/dist/index.js connect serve --http"


@pytest.fixture
def record(monkeypatch, tmp_path):
    """serve.json in a temporary home; `state` decides what the pid and its port look like."""
    import aimeat_crewai.mcp_client as mc

    path = tmp_path / "serve.json"
    path.write_text(json.dumps({"pid": 106, "port": 42657, "secret": "s"}), encoding="utf-8")
    state = {"alive": True, "answers": False, "command": "nginx: master process", "home": None}
    monkeypatch.setattr(mc, "serve_discovery_path", lambda: path)
    monkeypatch.setattr(mc, "_pid_alive", lambda pid: state["alive"])
    monkeypatch.setattr(mc, "_probe_serve", lambda *a, **k: state["answers"])
    monkeypatch.setattr(g, "_command_line", lambda pid: state["command"])
    monkeypatch.setattr(g, "_process_aimeat_home", lambda pid: state["home"])
    monkeypatch.setattr(g, "_aimeat_home", lambda: tmp_path)
    return path, state


def _aside(path):
    return [p.name for p in path.parent.iterdir() if p.name.startswith("serve.json.stale-")]


def test_a_live_pid_of_another_program_is_set_aside(record):
    path, _state = record
    assert g._set_aside_foreign_record() is True
    assert not path.exists(), "ensure_serve then finds no record and starts a fresh daemon"
    assert len(_aside(path)) == 1, "moved, never deleted"


def test_another_homes_serve_daemon_is_set_aside(record):
    path, state = record
    state.update(command=SERVE, home="/other/.aimeat")
    assert g._set_aside_foreign_record() is True and not path.exists()


@pytest.mark.parametrize(
    "case",
    [
        {"command": SERVE, "home": "OURS"},  # our own daemon, hung: reported as before, never cleared
        {"command": SERVE, "home": None},  # a serve daemon whose home cannot be read
        {"command": None},  # a command line that cannot be read is not proof
        {"answers": True},  # it answers: nothing is wrong
        {"alive": False},  # dead: ensure_serve replaces the record itself
    ],
)
def test_otherwise_the_record_stays(record, case):
    path, state = record
    state.update({k: (g._norm(path.parent) if v == "OURS" else v) for k, v in case.items()})
    assert g._set_aside_foreign_record() is False
    assert path.exists() and _aside(path) == []


def test_no_record_is_nothing_to_do(record):
    path, _state = record
    path.unlink()
    assert g._set_aside_foreign_record() is False


def test_both_start_paths_set_it_aside_before_ensure_serve():
    import inspect

    for fn in (g.ensure_single_serve, g.restart_serve):
        src = inspect.getsource(fn)
        assert src.index("_set_aside_foreign_record()") < src.index("ensure_serve(aimeat_command"), fn.__name__


def test_a_real_command_line_is_read_on_this_computer():
    # This test's own process, read the way the guard reads the recorded pid: /proc on Linux, the PEB on
    # Windows. It is a Python process and not a serve daemon, so it is provably foreign.
    command = g._command_line(os.getpid())
    assert command and ("python" in command.lower() or "pytest" in command.lower()), command
    assert g._is_foreign(os.getpid()) is True
