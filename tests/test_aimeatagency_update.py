"""A new version of the app: told while the app is open, and never replaced by an older installer.

The owner's 2026-12-23 is behind both: a 2.2.0 file from the day before went over the newer app without a
word, and 2.2.2, left running in the tray, did not know that 2.3.0 was out.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from crewaimeat.aimeatagency import app as app_mod
from crewaimeat.aimeatagency import app_update, connector_update, jobs, link, modelkey, procs, store

AUTH = {"Authorization": "Bearer tok"}
APP = Path(__file__).parent.parent / "aimeat-agency"
PAGE = (Path(store.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
SPLASH = (APP / "src" / "index.html").read_text(encoding="utf-8")
SHELL = (APP / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
CONF = json.loads((APP / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_AGENCY_DATA", str(tmp_path))
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / ".aimeat"))
    monkeypatch.setenv(app_update.FEED_ENV, "https://example.invalid/latest.json")
    monkeypatch.setattr(app_update, "_LATEST", None)
    monkeypatch.setattr(app_update, "_WHY", "")
    monkeypatch.setattr(modelkey, "status", lambda *a, **kw: {"source": "aimeat", "model": None, "aimeat": {}})


class Answer:
    def __init__(self, body, status=200):
        self.body, self.status = body, status

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    def json(self):
        return self.body


def _feed(monkeypatch, answer):
    import requests

    def get(url, timeout):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(requests, "get", get)


@pytest.mark.parametrize(("there", "offered"), [("9.0.0", "9.0.0"), (app_mod.VERSION, None), ("0.8.30", None)])
def test_only_a_newer_version_is_offered(monkeypatch, there, offered):
    _feed(monkeypatch, Answer({"version": there}))
    assert app_update.look() == there
    assert app_update.newer(app_mod.VERSION) == offered


@pytest.mark.parametrize("bad", [OSError("offline"), Answer({}, 404), Answer({"version": "soon"}), Answer({})])
def test_a_look_that_reads_nothing_keeps_what_was_known_and_says_why_once(monkeypatch, capsys, bad):
    _feed(monkeypatch, Answer({"version": "9.0.0"}))
    app_update.look()
    _feed(monkeypatch, bad)
    assert app_update.look() is None and app_update.look() is None
    assert app_update.newer(app_mod.VERSION) == "9.0.0"
    assert capsys.readouterr().out.count("not checked") == 1


def test_without_the_shell_there_is_nothing_to_look_at(monkeypatch):
    monkeypatch.delenv(app_update.FEED_ENV)
    monkeypatch.setattr(app_update, "loop", lambda: pytest.fail("no address, no look"))
    app_update.run_in_background()


@pytest.fixture
def client(monkeypatch):
    left = []
    monkeypatch.setattr(app_mod.os, "_exit", left.append)
    monkeypatch.setattr(app_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(link, "stop", lambda: left.append("link"))
    for name in ("stop_spawner", "stop_serve", "stop_children"):
        monkeypatch.setattr(procs, name, lambda name=name: left.append(name))
    monkeypatch.setattr(connector_update, "busy", lambda: False)
    c = TestClient(app_mod.create_app("tok"))
    c.left = left
    return c


def _until_left(client):
    for t in threading.enumerate():
        if t.daemon and t.name.endswith("(_exit)"):
            t.join(5)
    return client.left


def test_the_page_hears_of_it_with_the_connection_it_asks_about_anyway(client, monkeypatch):
    assert client.get("/api/link", headers=AUTH).json()["update"] is None
    monkeypatch.setattr(app_update, "_LATEST", "9.0.0")
    assert client.get("/api/link", headers=AUTH).json()["update"] == "9.0.0"
    assert client.get("/api/state", headers=AUTH).json()["link"]["update"] == "9.0.0"


def test_the_button_closes_everything_and_leaves_with_the_shells_number(client, monkeypatch):
    monkeypatch.setattr(app_update, "_LATEST", "9.0.0")
    assert client.post("/api/update", headers=AUTH, json={}).json()["busy"] is False
    assert _until_left(client) == ["link", "stop_spawner", "stop_serve", "stop_children", app_update.EXIT_UPDATE]
    assert int(re.search(r"const EXIT_UPDATE: i32 = (\d+);", SHELL)[1]) == app_update.EXIT_UPDATE


def test_shut_down_still_only_shuts_down(client):
    client.post("/api/shutdown", headers=AUTH)
    assert _until_left(client)[-1] == 0


def test_work_under_way_is_asked_about_before_it_is_cut(client, monkeypatch):
    monkeypatch.setattr(app_update, "_LATEST", "9.0.0")
    monkeypatch.setattr(connector_update, "busy", lambda: True)
    assert client.post("/api/update", headers=AUTH, json={}).json() == {"busy": True}
    assert _until_left(client) == [], "nothing is closed before the person has answered"
    monkeypatch.setattr(connector_update, "busy", lambda: False)
    monkeypatch.setattr(jobs, "running", lambda: [{"kind": "make"}])
    assert client.post("/api/update", headers=AUTH, json={}).json() == {"busy": True}
    client.post("/api/update", headers=AUTH, json={"now": True})
    assert _until_left(client)[-1] == app_update.EXIT_UPDATE


def test_with_nothing_newer_the_app_is_not_closed(client):
    assert client.post("/api/update", headers=AUTH, json={"now": True}).status_code == 409
    assert client.post("/api/update", json={"now": True}).status_code == 401
    assert _until_left(client) == []


def test_the_line_has_its_words_in_both_languages_and_the_splash_updates_when_asked():
    for key in ("u_title", "u_text", "u_go", "u_later", "u_busy", "u_closing"):
        assert PAGE.count(f'{key}:"') == 2, key
    assert 'inv("update_wanted")' in SPLASH and "update_wanted]" in SHELL
    assert "AIMEAT_AGENCY_UPDATES" in SHELL


def test_an_older_installer_stops_before_its_first_page():
    """The words of the hook only; that it stops one was run by hand, and the installer smoke runs the silent
    way (scripts/smoke_agency_installer.ps1)."""
    win = CONF["bundle"]["windows"]
    assert win["allowDowngrades"] is False
    raw = (APP / "src-tauri" / win["nsis"]["installerHooks"]).read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "makensis reads the Finnish letters wrong without the mark"
    text = raw.decode("utf-8-sig")
    assert "!define MUI_CUSTOMFUNCTION_GUIINIT StopIfNewerInstalled" in text and "Quit" in text


def test_every_place_names_the_same_version():
    cargo = (APP / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8")
    lock = (APP / "src-tauri" / "Cargo.lock").read_text(encoding="utf-8")
    said = {
        CONF["version"],
        json.loads((APP / "package.json").read_text(encoding="utf-8"))["version"],
        re.search(r'^version = "(.+)"', cargo, re.M)[1],
        re.search(r'name = "aimeat-agency"\r?\nversion = "(.+)"', lock)[1],
        re.search(r"Current version \*\*(.+)\*\*", (APP / "README.md").read_text(encoding="utf-8"))[1],
    }
    assert said == {app_mod.VERSION}
