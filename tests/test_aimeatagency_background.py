"""The desktop app works in the background: no console window, a log instead, a start with the computer, and
no process left behind when the window's program is gone.

The registry is a dict in every test here. Nothing reads or writes this computer's own.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from crewaimeat.aimeatagency import app as app_mod
from crewaimeat.aimeatagency import applog, connector_update, link, modelkey, paths, procs, shell, store, winstart

AUTH = {"Authorization": "Bearer tok"}
ROOT = Path(__file__).parent.parent
APP = ROOT / "aimeat-agency"
PAGE = (Path(store.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
SPLASH = (APP / "src" / "index.html").read_text(encoding="utf-8")
SHELL = (APP / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
CONF = json.loads((APP / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
EXE = r"C:\Users\alice\AppData\Local\aimeat-agency\aimeat-agency.exe"


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_AGENCY_DATA", str(tmp_path))
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / ".aimeat"))
    monkeypatch.delenv(winstart.EXE_ENV, raising=False)
    monkeypatch.setattr(winstart, "_registry", lambda: pytest.fail("a test is not to touch this computer's registry"))
    monkeypatch.setattr(modelkey, "status", lambda *a, **kw: {"source": "aimeat", "model": None, "aimeat": {}})


# ── no console window ───────────────────────────────────────────────────────


def test_nothing_the_shell_starts_opens_a_console_window():
    """The shell is a program with no console: every console program it starts would get a window of its own,
    `uv` for minutes at the first start."""
    code = re.sub(r"//.*", "", SHELL)
    makers = [m.start() for m in re.finditer(r"Command::new\(", code)]
    hidden = code.count("hidden(Command::new(")
    itself = code.count("Command::new(exe)")  # the app opening itself again: a window program
    assert makers and hidden + itself == len(makers)
    assert "0x0800_0000" in code


@pytest.mark.parametrize("where", ["PAGE", "SPLASH", "README", "ROOT_README"])
def test_no_text_speaks_of_a_black_window(where):
    text = {
        "PAGE": PAGE,
        "SPLASH": SPLASH,
        "README": (APP / "README.md").read_text(encoding="utf-8"),
        "ROOT_README": (ROOT / "README.md").read_text(encoding="utf-8"),
    }[where]
    assert not re.search(r"black (command )?window|musta\w* (komento)?ikkun|komentoikkun|console window", text, re.I)


# ── the log ─────────────────────────────────────────────────────────────────


def test_the_log_is_bounded(tmp_path):
    log = applog.Log(tmp_path / "app.log", limit=2000)
    for i in range(500):
        print(f"line {i}", file=log)
    files = sorted(p.name for p in tmp_path.glob("app.log*"))
    assert files == ["app.log", "app.log.1"]
    assert sum((tmp_path / f).stat().st_size for f in files) < 4200
    assert "line 499" in (tmp_path / "app.log").read_text(encoding="utf-8")


def test_no_secret_reaches_the_log(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_AGENCY_TOKEN", "a1b2c3d4e5f60718")
    monkeypatch.setenv("OPENROUTER_API_KEY", "a-key-of-an-odd-shape")
    log = applog.Log(tmp_path / "app.log")
    print("GET /?lang=fi&boot=a1b2c3d4e5f60718 200", file=log)
    print("key a-key-of-an-odd-shape", file=log)
    print("sk-or-v1-0123456789abcdef0123456789abcdef", file=log)
    print("Authorization: Bearer abc.def-ghi", file=log)
    print("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl", file=log)
    log.write("half a tok")  # a secret written in two pieces is still one line
    log.write("en a1b2c3d4")
    log.write("e5f60718\n")
    said = (tmp_path / "app.log").read_text(encoding="utf-8")
    for secret in ("a1b2c3d4", "odd-shape", "0123456789abcdef", "abc.def", "eyJhbGci", "c2lnbmF0"):
        assert secret not in said, secret
    assert "GET /?lang=fi&boot=" in said


def test_a_line_the_log_cannot_take_goes_to_the_shells_file(tmp_path, monkeypatch):
    first = io.StringIO()
    monkeypatch.setattr(sys, "__stderr__", first)
    (tmp_path / "app.log").mkdir()  # the file cannot be opened
    print("Bearer xyz123 and the rest", file=applog.Log(tmp_path / "app.log"))
    assert "and the rest" in first.getvalue() and "xyz123" not in first.getvalue()


def test_the_health_page_gets_the_log_and_where_it_is(tmp_path, monkeypatch):
    c = TestClient(app_mod.create_app("tok"))
    (paths.logs_dir() / "start.log").write_text("Traceback Bearer xyz123\n", encoding="utf-8")
    print("the app says ä", file=applog.Log(applog.path()))
    got = c.get("/api/log", headers=AUTH).json()
    assert got["path"] == str(tmp_path / ".agency2" / "logs" / "app.log")
    assert "the app says ä" in got["text"] and "Traceback" in got["text"] and "xyz123" not in got["text"]
    assert c.get("/api/log").status_code == 401
    assert 'api("GET","/api/log")' in PAGE and PAGE.count('log_open:"') == 2


# ── the start with the computer ─────────────────────────────────────────────


class Registry(dict):
    def get(self, key, name):
        return super().get((key, name))

    def put(self, key, name, value):
        self[(key, name)] = value

    def drop(self, key, name):
        self.pop((key, name), None)

    def run(self):
        return self.get(winstart.RUN, winstart.NAME)


@pytest.fixture
def reg(monkeypatch):
    r = Registry()
    monkeypatch.setattr(winstart, "_registry", lambda: r)
    monkeypatch.setenv(winstart.EXE_ENV, EXE)
    monkeypatch.setattr(winstart, "_windows", lambda: True)
    return r


def _new_installation(tmp_path):
    (tmp_path / winstart.NEW).write_text("9.9.9", encoding="utf-8")


def test_a_new_installation_starts_with_the_computer_and_into_the_tray(reg, tmp_path):
    _new_installation(tmp_path)
    winstart.at_start("2.4.0")
    assert reg.run() == f'"{EXE}" --tray'
    assert winstart.status() == {"available": True, "on": True, "offer": False}


def test_an_installation_that_updates_is_asked_and_not_switched_on(reg):
    winstart.at_start("2.4.0")
    assert reg == {} and winstart.status() == {"available": True, "on": False, "offer": True}
    winstart.choose(False, "2.4.0")
    winstart.at_start("2.5.0")
    assert reg == {} and winstart.status()["offer"] is False, "asked once"


def test_the_switch_goes_both_ways(reg):
    winstart.choose(True, "2.4.0")
    assert winstart.status()["on"] is True
    winstart.choose(False, "2.4.0")
    assert reg == {} and winstart.status()["on"] is False


def test_what_the_person_switched_off_stays_off_after_a_restart(reg, tmp_path):
    _new_installation(tmp_path)
    winstart.at_start("2.4.0")
    winstart.choose(False, "2.4.0")
    winstart.at_start("2.4.0")
    winstart.at_start("2.5.0")
    assert reg.run() is None


def test_what_was_switched_off_in_windows_is_off_here_and_stays_so(reg, tmp_path):
    """Task Manager keeps the entry and marks it: an odd first byte means that Windows does not start it."""
    _new_installation(tmp_path)
    winstart.at_start("2.4.0")
    reg.put(winstart.APPROVED, winstart.NAME, bytes([3]) + bytes(11))
    winstart.at_start("2.5.0")
    assert winstart.status()["on"] is False
    winstart.choose(True, "2.5.0")
    assert winstart.status()["on"] is True


def test_an_entry_an_update_took_comes_back_and_follows_the_app(reg, tmp_path, monkeypatch):
    winstart.choose(True, "2.4.0")
    reg.clear()  # the old version's uninstaller removes it when the person installs by hand
    winstart.at_start("2.5.0")
    assert reg.run() == f'"{EXE}" --tray'
    monkeypatch.setenv(winstart.EXE_ENV, r"D:\apps\aimeat-agency.exe")
    winstart.at_start("2.5.0")
    assert reg.run() == r'"D:\apps\aimeat-agency.exe" --tray'


def test_an_entry_the_person_removed_themselves_does_not_come_back(reg):
    winstart.choose(True, "2.4.0")
    reg.clear()
    winstart.at_start("2.4.0")
    assert reg == {} and winstart.status() == {"available": True, "on": False, "offer": False}


def test_a_dev_run_a_test_copy_and_another_system_touch_nothing(monkeypatch, tmp_path):
    _new_installation(tmp_path)
    winstart.at_start("2.4.0")  # no EXE_ENV: the fixture fails the test if the registry is opened
    assert winstart.status() == {"available": False, "on": False, "offer": False}
    c = TestClient(app_mod.create_app("tok"))
    assert c.post("/api/startup", headers=AUTH, json={"on": True}).status_code == 409


def test_the_page_shows_the_switch_and_asks_once(reg, monkeypatch):
    c = TestClient(app_mod.create_app("tok"))
    assert c.get("/api/state", headers=AUTH).json()["startup"]["offer"] is True
    assert c.post("/api/startup", headers=AUTH, json={"on": True}).json() == {
        "available": True,
        "on": True,
        "offer": False,
    }
    assert c.post("/api/startup", json={"on": False}).status_code == 401
    for key in ("st_title", "st_text", "st_offer", "st_yes", "st_no"):
        assert PAGE.count(f'{key}:"') == 2, key


def test_only_the_installed_release_on_its_own_port_names_itself():
    """A debug build or a copy on another port would otherwise put its own path into the person's start-up."""
    assert "AIMEAT_AGENCY_EXE" in SHELL and "cfg!(debug_assertions)" in SHELL and "OWN_PORT" in SHELL
    assert winstart.EXE_ENV == "AIMEAT_AGENCY_EXE" and f'"{winstart.NEW}"' in SHELL
    assert f'"{winstart.TRAY_ARG}"' in SHELL


def test_the_app_opens_once_and_a_start_with_the_computer_opens_no_window():
    assert CONF["app"]["windows"][0]["visible"] is False
    assert "tauri_plugin_single_instance::init" in SHELL
    # The app opens itself again to update: it has to let go of the lock first, or the new one just leaves.
    assert SHELL.index("tauri_plugin_single_instance::destroy") < SHELL.index("Command::new(exe)")


# ── nothing is left behind ──────────────────────────────────────────────────


@pytest.mark.local_process
def test_the_end_of_the_window_s_program_is_noticed():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    gone = threading.Event()
    shell.watch(p.pid, gone.set)
    try:
        time.sleep(0.5)
        assert not gone.is_set()
    finally:
        p.kill()
        p.wait()
    assert gone.wait(10)


def test_a_program_that_is_gone_already_is_noticed_as_well(monkeypatch):
    gone = threading.Event()
    monkeypatch.setattr(shell, "_wait", lambda pid: None)
    shell.watch(4, gone.set)
    assert gone.wait(5)


def test_the_app_closes_everything_when_its_window_s_program_is_gone(monkeypatch):
    left = []
    monkeypatch.setattr(app_mod.os, "_exit", left.append)
    monkeypatch.setattr(app_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(link, "stop", lambda: left.append("link"))
    monkeypatch.setattr(connector_update, "busy", lambda: False)
    for name in ("stop_spawner", "stop_serve", "stop_children"):
        monkeypatch.setattr(procs, name, lambda name=name: left.append(name))
    seen = {}
    monkeypatch.setattr(shell, "watch", lambda pid, on_gone: seen.update(pid=pid, on_gone=on_gone))
    monkeypatch.setenv(shell.PID_ENV, "4321")
    app_mod._watch_shell()
    assert seen["pid"] == 4321
    seen["on_gone"]()
    for t in threading.enumerate():
        if t.daemon and t.name.endswith("(_exit)"):
            t.join(5)
    assert left == ["link", "stop_spawner", "stop_serve", "stop_children", 0]
    assert shell.PID_ENV in SHELL


def test_the_shell_can_close_what_a_fallen_app_left(monkeypatch):
    done = []
    monkeypatch.setattr(procs, "stop_spawner", lambda: done.append("spawner"))
    monkeypatch.setattr(procs, "stop_serve", lambda: done.append("serve"))
    assert shell.stop_left() == 0
    assert done == ["spawner", "serve"]
    assert '"--stop"' in SHELL and "--stop" in (Path(shell.__file__).parent / "__main__.py").read_text(encoding="utf-8")


def test_the_splash_says_that_the_app_stopped_and_starts_it_again():
    assert 'inv("how_started")' in SPLASH and "how_started" in SHELL
    for key in ("stopT", "stopX", "again"):
        assert re.search(rf"\b{key}:\s*\{{ en:\".+\",\s*fi:\".+\"", SPLASH), key
