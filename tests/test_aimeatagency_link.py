"""The computer's connection as the app keeps it (aimeatagency/link.py), and what the page says meanwhile.

The owner's own start of 2.2.1 (2026-12-23) is the first test here: a slow start was a silent end.
"""

from __future__ import annotations

import io
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from crewaimeat import spawner
from crewaimeat.aimeatagency import computer, health, jobs, link, modelkey, node, paths, procs, store

URL = "http://localhost:40561"
HOLDER = "agency-kone-ab12"
AUTH = {"Authorization": "Bearer tok"}
PAGE = (Path(store.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
SPLASH = (Path(__file__).parent.parent / "aimeat-agency" / "src" / "index.html").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_AGENCY_DATA", str(tmp_path))
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / ".aimeat"))
    monkeypatch.setattr(link, "_NOW", {"state": "off", "since": None, "attempt": 0, "next_at": None, "ref": None})
    link._WAKE.clear()
    link._STOP.clear()
    monkeypatch.setattr(modelkey, "status", lambda *a, **kw: {"source": "aimeat", "model": None, "aimeat": {}})
    yield
    link._STOP.clear()
    link._WAKE.clear()


def _connect():
    store.add_instance(URL, "teemu")
    store.update_instance(URL, computer={"name": HOLDER, "approved": True})


class World:
    """The connection program: `alive` says whether it answers, `fails` how many starts end badly first."""

    def __init__(self, monkeypatch, *, alive=False, fails=0, transport="tunnel"):
        self.alive, self.fails, self.transport, self.calls = alive, fails, transport, []
        monkeypatch.setattr(link, "_held", lambda: {HOLDER: self.transport} if self.alive else None)
        monkeypatch.setattr(procs, "ensure_serve", lambda: self._start("ensure"))
        monkeypatch.setattr(procs, "restart_serve", lambda: self._start("restart"))
        monkeypatch.setattr(procs, "ensure_spawner", lambda: self.calls.append("spawner"))
        monkeypatch.setattr(link._WAKE, "wait", lambda s=None: False)

    def _start(self, how):
        self.calls.append(how)
        if self.fails:
            self.fails -= 1
            raise procs.NotStarted("did not produce a live serve.json within 300s")
        self.alive = True


def test_a_start_that_fails_is_tried_again_by_itself_until_it_opens(monkeypatch):
    _connect()
    w = World(monkeypatch, fails=2)
    _, looked = link._turn(-1e9)
    said = link.public()
    assert (said["state"], said["attempt"], said["next_in"]) == ("retry", 1, link.RETRY_S[0])
    assert "300s" in link.problems.detail(said["ref"])["text"], "the cause is one press away, not in a console"
    wait, looked = link._turn(looked)
    assert w.calls == ["ensure"] and 0 < wait <= link.RETRY_S[0], "not before its time"
    link._NOW["next_at"] = 0
    link._turn(looked)
    assert link.public()["next_in"] == link.RETRY_S[1]
    link._NOW["next_at"] = 0
    link._turn(looked)
    assert w.calls == ["ensure", "restart", "restart", "spawner"], "and then the agents' own service starts"
    assert link.public() == {"state": "up", "seconds": 0, "attempt": 0, "next_in": None, "ref": None}


def test_the_person_can_have_it_tried_now(monkeypatch):
    _connect()
    w = World(monkeypatch, fails=1)
    link._turn(-1e9)
    assert link.kick()["state"] == "opening"
    link._turn(-1e9)
    assert w.alive and link.public()["state"] == "up"


def test_a_connection_that_breaks_later_is_opened_again(monkeypatch):
    _connect()
    w = World(monkeypatch, alive=True)
    link._turn(-1e9)
    assert link.public()["state"] == "up" and w.calls == ["spawner"], "what already runs is left as it is"
    w.alive = False
    link._turn(-1e9)
    assert w.alive and "ensure" in w.calls and link.public()["state"] == "up"


def test_a_sign_in_that_ended_is_said_as_that(monkeypatch):
    _connect()
    World(monkeypatch, alive=True, transport=spawner.REFUSED)
    link._turn(-1e9)
    assert link.public()["state"] == "signin" and not link.opening()


def test_the_persons_own_job_and_a_computer_without_a_connection_are_left_alone(monkeypatch):
    w = World(monkeypatch)
    link._turn(-1e9)
    assert link.public()["state"] == "off"
    _connect()
    monkeypatch.setattr(jobs, "running", lambda: [{"kind": "computer"}])
    link._turn(-1e9)
    assert link.public()["state"] == "job" and w.calls == []


def test_closing_the_app_ends_a_start_that_is_under_way(monkeypatch):
    """Else the connection program came up after the app had closed, with nobody to stop it."""
    from crewaimeat import serve_guard

    killed = []
    monkeypatch.setattr(procs, "_GUARD", type("P", (), {"pid": 4711})())
    monkeypatch.setattr(procs, "_kill_tree", killed.append)
    monkeypatch.setattr(serve_guard, "this_home_serve_pids", lambda: [])
    procs.stop_serve()
    assert killed == [4711]
    _connect()
    w = World(monkeypatch, fails=1)
    link.stop()
    assert link._open() is False and link.public()["state"] == "opening" and w.calls == ["ensure"]


def test_the_program_is_waited_for_longer_than_a_busy_computer_needs(monkeypatch):
    """It was given 60 s. On the owner's computer, its processor full, it needed more."""
    import aimeat_crewai

    from crewaimeat import serve_guard

    assert procs.SERVE_START_S >= 180
    seen = []

    class Child:
        pid, returncode = 1, 0

        def __init__(self, argv, **kw):
            seen.append(argv[-1])

        def communicate(self, timeout=None):
            return 'AGENCY2-SERVE {"port": 5, "pid": 6}\n', ""

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(procs.subprocess, "Popen", Child)
    assert procs.ensure_serve() == {"port": 5, "pid": 6}
    assert f"ensure_single_serve(start_timeout={procs.SERVE_START_S})" in seen[0]
    compile(seen[0], "child", "exec")

    given = []
    monkeypatch.setattr(aimeat_crewai, "ensure_serve", lambda **kw: given.append(kw) or {"pid": 6, "port": 5})
    for name in ("_name_this_install", "_set_aside_foreign_record"):
        monkeypatch.setattr(serve_guard, name, lambda: None)
    for name in ("_record_daemon", "_reap_duplicates", "_assert_serve_json_owner"):
        monkeypatch.setattr(serve_guard, name, lambda *_: 0)
    monkeypatch.setattr(serve_guard, "this_home_serve_pids", lambda: [])
    monkeypatch.setattr(serve_guard, "_LOCK", paths.data_dir() / "lock")
    for fn in (serve_guard.ensure_single_serve, serve_guard.restart_serve):
        fn(start_timeout=300)
        fn()
    assert [k.get("start_timeout") for k in given] == [300, None, 300, None], "the fleet keeps the package's minute"


# ── what the page says ──────────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch):
    from crewaimeat.aimeatagency.app import create_app

    return TestClient(create_app("tok"))


@pytest.mark.loopback  # the test client's own event loop
def test_while_the_connection_opens_nothing_is_called_a_fault(client, monkeypatch):
    """The first thing the owner saw was a red "does not answer" and "there are no agents"."""
    _connect()
    store.add_agent("uutiset", URL)
    store.update_agent("uutiset", connected=True)

    def asked(*a, **kw):
        raise AssertionError("asked AIMEAT before the connection was open")

    monkeypatch.setattr(node, "rest", asked)
    monkeypatch.setattr(procs, "running", lambda name: None)
    link._set("opening")
    block = client.get("/api/agents", headers=AUTH).json()["instances"][0]
    assert block["note"] is None and [a["name"] for a in block["agents"]] == ["uutiset"]
    assert client.get("/api/state", headers=AUTH).json()["link"]["state"] == "opening"
    assert client.get("/api/link", headers=AUTH).json()["state"] == "opening"
    rows = health.check(
        "en",
        model_fn=lambda: {"source": "aimeat", "model": None},
        health_fn=lambda url: {"ok": True, "node_id": "n", "detail": {}},
        computer_fn=asked,
        roster_fn=asked,
    )
    assert {r["id"]: r["level"] for r in rows if r["id"] != "engine"} == {
        f"instance:{URL}": "warn",
        "model": "ok",
        "agent:uutiset": "warn",
    }
    assert not (paths.logs_dir() / "problems.log").exists()


def test_every_state_of_the_connection_has_its_words_and_every_failure_a_next_step():
    for key in ("l_opening", "l_wait", "l_slow", "l_retry", "l_retry_text", "l_signin", "l_signin_text", "l_agents"):
        assert PAGE.count(f'{key}:"') == 2, key
    for lang in ("fi", "en"):
        for kind, words in link.problems._WORDS[lang].items():
            assert words[0].isupper() and words.endswith("."), (lang, kind)
            assert not re.search(r"instance|daemon|service|yhteyspalvelu|määritelmä", words), (lang, kind)


def test_a_place_that_cannot_reach_aimeat_says_to_look_at_the_internet_connection():
    said = link.problems.say(node.Refused(502, "BAD_GATEWAY", "x"), "t", "fi")
    assert "nettiyhteys" in said


# ── the black window ────────────────────────────────────────────────────────


def test_the_black_window_is_explained_at_every_start_in_the_app_and_in_itself(monkeypatch):
    """It was told once, before the very first start: somebody who updates never saw it."""
    from crewaimeat.aimeatagency import app as app_mod

    during = SPLASH[SPLASH.index('id="progress"') : SPLASH.index("<script>")]
    assert "win-title" in during and "<svg" in during
    assert 'id="winNote"' in PAGE and PAGE.count('w_title:"') == 2

    class Console(io.StringIO):
        def isatty(self):
            return True

    out = Console()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setenv("AIMEAT_AGENCY", "1")
    if sys.platform == "win32":
        import ctypes

        titles = []
        k = type("K", (), {"SetConsoleTitleW": staticmethod(titles.append)})
        monkeypatch.setattr(ctypes, "windll", type("W", (), {"kernel32": k}))
        assert app_mod._name_window("fi") is True
        assert titles == ["AIMEAT Agency: jätä tämä ikkuna auki"]
        assert "JÄTÄ TÄMÄ IKKUNA AUKI" in out.getvalue() and "Sammuta" in out.getvalue()
    monkeypatch.setattr(sys, "stdout", io.StringIO())  # a log file or a service: the plain line stays
    assert app_mod._name_window("fi") is False


@pytest.mark.node_syntax
def test_the_page_is_a_script_that_parses(tmp_path):
    import shutil

    exe = shutil.which("node")
    if not exe:
        pytest.skip("no node on this computer")
    for name, html in (("page", PAGE), ("splash", SPLASH)):
        f = tmp_path / f"{name}.js"
        f.write_text(html[html.rindex("<script>") + 8 : html.rindex("</script>")], encoding="utf-8")
        r = subprocess.run([exe, "--check", str(f)], capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == 0, r.stderr[:600]


def test_computer_waits_for_a_slow_computer():
    assert computer.ONLINE_WAIT_S >= 180
