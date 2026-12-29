"""The serve watchdog looks at the daemon without loading crewai, and the package runs only in a child.

On a sold place the watchdog held 210 MB to look at one process every 20 s (measured 2026-12-29).
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading

import pytest

import crewaimeat.serve_guard as g

PID = 4242


@pytest.fixture
def daemon(monkeypatch, tmp_path):
    """A home whose serve.json names a daemon that answers /local/status as PID, with its secret checked."""
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path))

    class Status(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            ok = self.path == "/local/status" and self.headers.get("Authorization") == "Bearer s3cret"
            body = json.dumps({"ok": True, "data": {"pid": PID}} if ok else {"ok": False}).encode()
            self.send_response(200 if ok else 401)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Status)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    doc = {"pid": PID, "port": server.server_port, "secret": "s3cret", "agents": [{"agent": "helper"}]}
    (tmp_path / "serve.json").write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(g, "_serve_pids", lambda: [PID])
    monkeypatch.setattr(g, "_process_aimeat_home", lambda pid: g._norm(tmp_path))
    yield tmp_path, doc
    server.shutdown()
    server.server_close()


@pytest.mark.local_process
def test_the_watchdog_modules_load_no_crewai(tmp_path):
    code = (
        "import sys; from crewaimeat import serve_watchdog, serve_guard, wake_spin, spawn_state; "
        "serve_guard.live_serve(); "
        "print([m for m in ('crewai', 'aimeat_crewai', 'litellm') if m in sys.modules])"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "AIMEAT_HOME": str(tmp_path)},
    )
    assert out.stdout.strip() == "[]", out.stderr


@pytest.mark.loopback
def test_a_daemon_that_answers_starts_no_child(monkeypatch, daemon):
    _, doc = daemon
    monkeypatch.setattr(g, "_ensure_in_child", lambda: pytest.fail("a child was started for a healthy daemon"))
    assert g.keep_single_serve() == doc


@pytest.mark.loopback
@pytest.mark.parametrize("case", ["no record", "other pid", "wrong secret", "nobody listens", "a duplicate"])
def test_anything_else_runs_the_guard_in_a_child(monkeypatch, daemon, case):
    home, doc = daemon
    path = home / "serve.json"
    if case == "no record":
        path.unlink()
    elif case == "other pid":
        path.write_text(json.dumps({**doc, "pid": 7}), encoding="utf-8")
    elif case == "wrong secret":
        path.write_text(json.dumps({**doc, "secret": "old"}), encoding="utf-8")
    elif case == "nobody listens":
        path.write_text(json.dumps({**doc, "port": 1}), encoding="utf-8")
    else:
        monkeypatch.setattr(g, "_serve_pids", lambda: [PID, 777])
    assert g.live_serve() is None
    monkeypatch.setattr(g, "_ensure_in_child", lambda: {"pid": 1, "port": 2})
    assert g.keep_single_serve() == {"pid": 1, "port": 2}


@pytest.mark.loopback
def test_another_homes_daemon_is_no_duplicate(monkeypatch, daemon):
    home, doc = daemon
    monkeypatch.setattr(g, "_serve_pids", lambda: [PID, 777])
    monkeypatch.setattr(g, "_process_aimeat_home", lambda pid: g._norm(home if pid == PID else home / "other"))
    assert g.live_serve() == doc


def _child(monkeypatch, returncode, stdout, stderr=""):
    monkeypatch.setattr(g, "_guard_pytest", lambda: None)
    seen = {}

    def run(argv, **kw):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    monkeypatch.setattr(g.subprocess, "run", run)
    return seen


@pytest.mark.loopback
def test_the_childs_answer_is_joined_with_the_record_and_its_log_is_kept(monkeypatch, daemon, capsys):
    _, doc = daemon
    seen = _child(
        monkeypatch, 0, 'reaped duplicate 777\nSERVE-GUARD {"pid": 4242, "port": 9, "_reaped_duplicates": 1}\n'
    )
    got = g._ensure_in_child()
    assert got["pid"] == PID and got["_reaped_duplicates"] == 1 and got["secret"] == doc["secret"]
    assert seen["argv"][1:] == ["-m", "crewaimeat.serve_guard", "--answer"]
    assert "reaped duplicate 777" in capsys.readouterr().out


@pytest.mark.loopback
def test_a_child_that_fails_raises_its_reason(monkeypatch, daemon):
    _child(monkeypatch, 1, "", "RuntimeError: No agents configured")
    with pytest.raises(RuntimeError, match="No agents configured"):
        g._ensure_in_child()
