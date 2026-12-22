"""aimeat-agency 2.2: the computer is connected first, and agents come to it.

Tested without a node, a model or a subprocess. The same chain was driven for real against a local node with
aimeat 4.9.0 on 2026-12-22 (one approval, the computer listed, an agent made in the app and one made elsewhere,
the engine changed from 4.7.0 under a live connection); these pin the decisions that chain rests on.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

import pytest

from crewaimeat.aimeatagency import (
    author,
    computer,
    connector_update,
    engine,
    jobs,
    making,
    modelkey,
    node,
    paths,
    procs,
    roster,
    store,
    thinker,
)

URL = "http://localhost:40561"
HOLDER = "agency-kone-ab12"
AUTH = {"Authorization": "Bearer tok"}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_AGENCY_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AIMEAT_AGENCY_ENGINE_ROOT", str(tmp_path / "engine"))
    (tmp_path / "home").mkdir()
    for v in ("OPENROUTER_API_KEY", "OPENROUTER_MODEL", "AIMEAT_AGENCY_NODE_DIR", "AIMEAT_AGENCY_CONNECTOR_DIR"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(modelkey, "_CACHE", {})
    monkeypatch.setattr(jobs, "_JOBS", {})
    return tmp_path


def _connect_computer(url=URL):
    store.add_instance(url, "teemu")
    store.update_instance(url, computer={"name": HOLDER, "approved": True})


def _ended(job, seconds=5.0):
    end = time.monotonic() + seconds
    while job.status == "running" and time.monotonic() < end:
        time.sleep(0.01)
    assert job.status != "running", "the job did not end"
    return job


# ── the name cannot be written wrong ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("typed", "name"),
    [
        ("Super Joker agent", "super-joker-agent"),
        ("  Hauska Kissa_Vitsi 2! ", "hauska-kissa-vitsi-2"),
        ("Äiti & Öljy", "aiti-oljy"),
        ("007 agentti", "agentti"),
        ("a" * 60, "a" * 40),
        ("???", ""),
    ],
)
def test_what_a_person_types_becomes_a_name_the_instance_takes(typed, name):
    assert store.tidy_name(typed) == name
    if name:
        assert store.check_agent_name(name) == name


def test_the_page_corrects_the_name_with_the_same_rule():
    """The page does it while they type and the app does it again: one alphabet, one length, one start."""
    page = (Path(store.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    rule = re.search(r"function tidyName.*?\n}", page, re.S).group(0)
    for part in ("[^a-z0-9]+", "toLowerCase", "slice(0,40)", "normalize("):
        assert part in rule.replace(" ", ""), part


# ── the computer's own connection ────────────────────────────────────────────


def test_two_computers_of_one_name_do_not_share_a_connection():
    a, b = computer.default_name("Työ PC"), computer.default_name("Työ PC")
    assert a != b and a.startswith("agency-ty-pc-")
    for n in (a, computer.default_name("X" * 80), computer.default_name("___")):
        assert store.check_agent_name(n) == n


def test_a_second_try_connects_under_the_name_of_the_first(monkeypatch):
    """An approval that did not come must not leave one more half-made connection behind each time."""
    seen = []
    monkeypatch.setattr(computer.node, "health", lambda url: {"ok": True, "node_id": "n", "detail": {}})

    def refuse(job, name, *a, **kw):
        seen.append(name)
        raise jobs.StepFailed("no approval")

    monkeypatch.setattr(computer, "_approve", refuse)
    for _ in range(2):
        assert _ended(computer.start(URL, "teemu")).status == "failed"
    assert seen[0] == seen[1] and computer.holder(URL) is None


def test_the_computer_asks_for_what_it_hands_on(monkeypatch):
    """An agent cannot be proposed with a permission the proposer lacks, so the connection holds them all."""
    asked = set(computer.scopes())
    body = making.body_for("uutiset", {"agents": [{"tools": ["web", "memory"]}]}, "Kerää uutiset", install_id="i")
    assert set(body["scopes"]) <= asked, set(body["scopes"]) - asked
    assert "agent:write" in asked  # what makes the instance hand this computer its agents' keys
    assert body["connector"] == "i" and body["run_mode"] == "spawn" and "ai:use" in body["scopes"]


@pytest.mark.parametrize(
    ("given", "used"),
    [
        ("\\\\?\\C:\\Users\\t\\resources\\node", "C:\\Users\\t\\resources\\node"),
        ("\\\\?\\UNC\\srv\\share\\node", "\\\\srv\\share\\node"),
        ("C:\\Users\\t\\node", "C:\\Users\\t\\node"),
        ("/opt/node", "/opt/node"),
    ],
)
def test_a_folder_named_the_way_the_shell_names_it_is_one_cmd_can_open(given, used):
    """2.2.0 in the owner's hands (2026-12-22): "The system cannot find the path specified", on every start."""
    assert engine.plain_path(given) == used


def test_the_connection_program_is_started_by_node_and_not_through_cmd(tmp_path, monkeypatch):
    from crewaimeat.node_engine import serve_command

    js = engine.js_in(tmp_path / "connector")
    js.parent.mkdir(parents=True)
    js.write_text("", encoding="utf-8")
    (tmp_path / "node").mkdir()
    lead = "\\\\?\\" if os.name == "nt" else ""
    monkeypatch.setenv("AIMEAT_AGENCY_CONNECTOR_DIR", f"{lead}{tmp_path / 'connector'}")
    monkeypatch.setenv("AIMEAT_AGENCY_NODE_DIR", f"{lead}{tmp_path / 'node'}")
    for v in ("PATH", "AIMEAT_CLI", "AIMEAT_INSTALL_NAME"):
        monkeypatch.setenv(v, os.environ.get(v, ""))  # apply_to_process writes these; undone after the test
    engine.apply_to_process()
    argv = serve_command()
    assert argv[1:] == [str(js)] and "cmd" not in argv, argv
    assert os.environ["PATH"].split(os.pathsep)[0] == str(tmp_path / "node")


def _device_flow(monkeypatch, states):
    """The connector's device flow, answering `states` one look at a time (the last one stays)."""
    left = list(states)
    monkeypatch.setattr(computer.node, "health", lambda url: {"ok": True, "node_id": "n", "detail": {}})
    monkeypatch.setattr(computer.connect, "start", lambda *a, **kw: {})
    monkeypatch.setattr(computer.connect, "owner_of", lambda name, url: "teemu")
    monkeypatch.setattr(computer.connect, "state", lambda name: left.pop(0) if len(left) > 1 else left[0])


def test_the_page_is_a_step_of_its_own_and_a_retry_does_not_ask_for_the_approval_again(monkeypatch):
    opened, started = [], []
    code = {"status": "waiting", "code": "ABCD-EFGH", "verify_url": f"{URL}/v1/agents/verify?code=ABCD-EFGH"}
    _device_flow(monkeypatch, [{"status": "starting"}, code, {"status": "approved", "code": "ABCD-EFGH"}])
    monkeypatch.setattr(computer.connect, "open_browser", opened.append)

    def refuse():
        started.append(1)
        raise procs.NotStarted("serve_guard.restart_serve failed (exit 1): The system cannot find the path specified.")

    monkeypatch.setattr(computer.procs, "restart_serve", refuse)
    first = _ended(computer.start(URL, "teemu", lang="en"))
    assert {s["key"]: s["state"] for s in first.steps[:4]} == {
        "address": "done",
        "page": "done",
        "approve": "done",
        "service": "failed",
    }
    assert opened == [code["verify_url"]] and computer.holder(URL)
    assert first.error.startswith("The connection program did not start") and "[ref:" in first.error

    monkeypatch.setattr(computer.connect, "_token_file", lambda name, owner: Path("x.token"))
    second = _ended(computer.start(URL, "teemu", lang="fi"))
    assert [s["state"] for s in second.steps[:4]] == ["done", "skipped", "skipped", "failed"]
    assert len(opened) == 1 and len(started) == 2 and second.error.startswith("Yhteysohjelma ei käynnistynyt")


def test_every_step_of_connecting_says_what_happens_in_both_languages():
    """The owner on 2.2.0: the page stood still for half a minute and they went looking for the fault."""
    page = (Path(store.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    for step in computer.STEPS:
        assert page.count(f" st_{step}:") == 2, step
        if step != "approve":  # that one says what to press, beside its button
            assert page.count(f"h_c_{step}:") == 2, step


# ── agents arrive by themselves ──────────────────────────────────────────────


def _row(name, **kw):
    return {"name": name, "here": True, "elsewhere": False, "attached": True, "description": "", **kw}


def test_an_agent_approved_anywhere_for_this_computer_is_on_the_list():
    _connect_computer()
    roster.sync(URL, [_row("ulkoa", description="tehty muualla"), _row("toisella", here=False, elsewhere=True)])
    assert [(a["name"], a["connected"], a["description"]) for a in store.agents()] == [("ulkoa", True, "tehty muualla")]


def test_an_agent_moved_or_deleted_leaves_and_a_stopped_one_stays():
    _connect_computer()
    roster.sync(URL, [_row("jaa"), _row("siirtyy"), _row("poistuu")])
    roster.sync(URL, [_row("jaa", stopped=True), _row("siirtyy", here=False, elsewhere=True)])
    assert [(a["name"], a["autostart"]) for a in store.agents()] == [("jaa", False)]


def test_a_list_that_cannot_be_read_empties_nothing(monkeypatch):
    _connect_computer()
    roster.sync(URL, [_row("jaa")])

    def down(*a, **kw):
        raise node.NoDaemon("no answer")

    monkeypatch.setattr(roster.node, "rest", down)
    with pytest.raises(node.NoDaemon):
        roster.sync(URL)
    assert [a["name"] for a in store.agents()] == ["jaa"]


def test_the_computers_own_connection_is_not_shown_as_an_agent(monkeypatch):
    _connect_computer()
    monkeypatch.setattr(
        roster.node,
        "rest",
        lambda *a, **kw: {
            "agents": [{"name": HOLDER, "install_id": "me"}, {"name": "uutiset", "install_id": "me", "gaii": "u#t@n"}]
        },
    )
    monkeypatch.setattr(roster.node, "carried", lambda: {"u#t@n"})
    monkeypatch.setattr(computer, "install_id", lambda: "me")
    assert [(r["name"], r["here"]) for r in roster.rows(URL)] == [("uutiset", True)]


# ── who pays for the model ───────────────────────────────────────────────────

ON, OFF = {"ok": True}, {"ok": False, "reason": "NO_KEY"}
UNREAD = {"ok": False, "reason": "not_read"}


@pytest.mark.parametrize(
    ("chosen", "has_key", "ai", "source"),
    [
        (None, False, ON, "aimeat"),  # a key in AIMEAT is found by itself after the sign-in
        (None, False, OFF, None),  # nothing: the page asks
        (None, True, ON, "computer"),  # an update from 2.1 keeps paying the way it did
        ("aimeat", True, OFF, None),  # chosen and missing: said, never paid with the other key
        ("computer", False, ON, None),
        ("aimeat", False, UNREAD, "aimeat"),  # one failed look changes nothing
    ],
)
def test_who_pays_never_changes_by_itself(chosen, has_key, ai, source):
    assert modelkey._source(chosen, has_key, ai) == source


def test_the_runtime_follows_the_choice():
    f = paths.data_dir() / "llm_providers.json"
    modelkey.choose(model="qwen/qwen4-35b-a3b")
    modelkey.apply("computer")
    doc = json.loads(f.read_text(encoding="utf-8"))
    assert [m["id"] for p in doc["providers"] for m in p["models"]] == ["qwen/qwen4-35b-a3b"]
    modelkey.apply("aimeat")
    assert not f.exists()


def test_a_key_comes_only_to_the_sign_in_this_app_started(monkeypatch):
    class R:
        status_code = 200

        def json(self):
            return {"key": "sk-or-new"}

    sent = []
    monkeypatch.setattr(modelkey.requests, "post", lambda url, json, timeout: sent.append(json) or R())
    with pytest.raises(ValueError):
        modelkey.oauth_finish("code", "someone-elses")
    st = modelkey.oauth_start(8753)
    assert "localhost%3A8753" in st["url"] and "S256" in st["url"]
    assert modelkey.oauth_finish("code", st["state"]) == "sk-or-new" and sent[0]["code_verifier"]
    with pytest.raises(ValueError):
        modelkey.oauth_finish("code", st["state"])  # one sign-in, one key


def test_the_person_is_told_how_long_a_model_takes_from_the_first_time():
    assert thinker.usual_seconds("qwen/qwen4-35b-a3b") == thinker.MEASURED["qwen/qwen4-35b-a3b"]
    for s in (5, 6, 7):
        thinker.remember("qwen/qwen4-35b-a3b", s)
    assert thinker.usual_seconds("qwen/qwen4-35b-a3b") == 6
    assert thinker.usual_seconds("never/timed") is None


def test_the_plan_is_written_in_the_persons_language():
    fi = author._prompt("x-agentti", "Kerää uutiset", "fi", current=None, errors=None)
    assert "write those in Finnish" in fi and "one to four words" in fi


# ── what is happening is always said ─────────────────────────────────────────


def test_a_job_says_its_step_and_ends_with_the_reason():
    go = threading.Event()

    def work(job):
        with job.step("a"):
            job.note(n=1)
            go.wait(5)
        with job.step("b"):
            raise jobs.StepFailed("syy")

    j = jobs.start("t", "x", ["a", "b", "c"], work)
    assert jobs.start("t", "x", ["a"], work) is j  # a second press follows the first
    while j.steps[0]["state"] != "active":
        time.sleep(0.01)
    assert j.public()["steps"][0]["seconds"] is not None
    go.set()
    out = _ended(j).public()
    assert [s["state"] for s in out["steps"]] == ["done", "failed", "todo"]
    assert (out["status"], out["error"]) == ("failed", "syy")


def test_a_job_ends_when_the_person_cancels():
    j = jobs.start("t", "y", ["a"], lambda job: job.until(lambda: None, timeout=30, every=30))
    assert jobs.cancel(j.id) and _ended(j).status == "cancelled"


# ── the engine follows npm ───────────────────────────────────────────────────


def _engine(tmp_path, monkeypatch, bundled="4.7.0", newest="4.9.0"):
    monkeypatch.setenv("AIMEAT_AGENCY_NODE_DIR", str(tmp_path / "node"))
    monkeypatch.setenv("AIMEAT_AGENCY_CONNECTOR_DIR", str(tmp_path / "bundled"))

    def put(where: Path, version: str):
        js = engine.js_in(where)
        js.parent.mkdir(parents=True, exist_ok=True)
        js.write_text("", encoding="utf-8")
        (where / "node_modules" / "aimeat" / "package.json").write_text(json.dumps({"version": version}))

    put(tmp_path / "bundled", bundled)
    (tmp_path / "node").mkdir()
    monkeypatch.setattr(connector_update, "npm_latest", lambda: (newest, None))
    monkeypatch.setattr(connector_update, "_install", lambda version, target, w: put(target, version))
    monkeypatch.setattr(engine, "child_env", lambda: {})
    monkeypatch.setattr(connector_update.computer, "ONLINE_WAIT_S", 0)

    class Said:
        stdout, stderr = newest, ""

    monkeypatch.setattr(connector_update.subprocess, "run", lambda *a, **kw: Said())
    restarts = []
    monkeypatch.setattr(procs, "restart_serve", lambda: restarts.append(engine.connector_version()))
    monkeypatch.setattr(procs, "restart_spawner", lambda: None)
    return restarts


def test_the_engine_is_replaced_when_npm_has_a_newer_one(tmp_path, monkeypatch):
    restarts = _engine(tmp_path, monkeypatch)
    _connect_computer()
    monkeypatch.setattr(connector_update, "_online", lambda: True)
    assert engine.connector_version() == "4.7.0"
    j = _ended(connector_update.start())
    assert (j.status, engine.connector_version(), restarts) == ("done", "4.9.0", ["4.9.0"]), j.error
    again = _ended(connector_update.start())
    assert again.result["changed"] is False and restarts == ["4.9.0"]


def test_an_engine_that_does_not_connect_is_taken_back_and_not_tried_again(tmp_path, monkeypatch):
    restarts = _engine(tmp_path, monkeypatch)
    _connect_computer()
    online = iter([True])  # it was online before the change, and never after it
    monkeypatch.setattr(connector_update, "_online", lambda: next(online, False))
    j = _ended(connector_update.start())
    assert j.status == "failed" and "4.9.0" in j.error
    assert engine.connector_version() == "4.7.0" and restarts == ["4.9.0", "4.7.0"]
    monkeypatch.setattr(connector_update, "_online", lambda: True)
    assert _ended(connector_update.start()).result["changed"] is False


def test_the_engine_waits_for_an_agent_at_work(tmp_path, monkeypatch):
    restarts = _engine(tmp_path, monkeypatch)
    _connect_computer()
    monkeypatch.setattr(connector_update, "_online", lambda: True)
    monkeypatch.setattr(connector_update, "busy", lambda: True)
    j = connector_update.start()
    end = time.monotonic() + 5
    while not next(s for s in j.steps if s["key"] == "wait")["detail"].get("busy") and time.monotonic() < end:
        time.sleep(0.01)
    assert restarts == [] and j.status == "running"
    jobs.cancel(j.id)
    _ended(j)


# ── the app's own calls ──────────────────────────────────────────────────────


def _client():
    from fastapi.testclient import TestClient

    from crewaimeat.aimeatagency.app import create_app

    return TestClient(create_app("tok"))


def test_stop_and_start_are_the_instances_and_restart_nothing(monkeypatch):
    """A restart of the shared service dropped another agent's check in flight (30 s, then refused)."""
    from crewaimeat.aimeatagency import app as app_mod

    _connect_computer()
    store.add_agent("uutiset", URL)
    store.update_agent("uutiset", connected=True)
    asked = []
    monkeypatch.setattr(app_mod.computer, "asker", lambda name: HOLDER)
    monkeypatch.setattr(app_mod.node, "rest", lambda who, method, path, *a, **kw: asked.append((who, path)))
    monkeypatch.setattr(app_mod.procs, "ensure_serve", lambda: {})
    monkeypatch.setattr(app_mod.procs, "ensure_spawner", lambda: {"pid": 1})
    monkeypatch.setattr(app_mod.procs, "restart_spawner", lambda: pytest.fail("restarted for a stop or a start"))
    c = _client()
    assert c.post("/api/agents/uutiset/stop", headers=AUTH).status_code == 200
    assert store.agent("uutiset")["autostart"] is False
    assert c.post("/api/agents/uutiset/start", headers=AUTH).status_code == 200
    assert asked == [(HOLDER, "/v1/agents/uutiset/stop"), (HOLDER, "/v1/agents/uutiset/start")]


def test_a_definition_in_another_shape_is_not_no_definition(monkeypatch):
    from crewaimeat.aimeatagency import app as app_mod

    monkeypatch.setattr(app_mod.node, "rest", lambda *a, **kw: {"published": {"doc": {"agents": []}, "revision": 3}})
    assert app_mod._crew("uutiset")["revision"] == 3
    monkeypatch.setattr(app_mod.node, "rest", lambda *a, **kw: {"published": None})
    assert app_mod._crew("uutiset")["doc"] is None
    monkeypatch.setattr(app_mod.node, "rest", lambda *a, **kw: {"live": {}})
    with pytest.raises(node.Refused, match="DEFINITION_SHAPE"):
        app_mod._crew("uutiset")


def test_old_agent_files_step_aside_only_in_the_installed_app(monkeypatch):
    """A 0.8.x file would run in place of an agent made again under the same name."""
    from crewaimeat.aimeatagency import app as app_mod

    crews = paths.data_dir() / "crews"
    crews.mkdir(parents=True)
    (crews / "uutiset_crew.py").write_text("x = 1", encoding="utf-8")
    monkeypatch.delenv("AIMEAT_AGENCY", raising=False)
    app_mod._set_old_crews_aside()
    assert crews.is_dir()
    monkeypatch.setenv("AIMEAT_AGENCY", "1")
    app_mod._set_old_crews_aside()
    assert not crews.exists()
    assert (paths.data_dir() / "crews-from-0.8" / "uutiset_crew.py").read_text(encoding="utf-8") == "x = 1"


def test_the_computers_connection_is_never_started_as_an_agent(monkeypatch):
    from crewaimeat import spawner
    from crewaimeat.aimeatagency import spawn

    _connect_computer()
    woken, made = [], []
    monkeypatch.setattr(spawner, "_acquire_singleton", lambda: object())
    monkeypatch.setattr(spawner, "discover_agents", lambda root: ["uutiset#teemu@n"])
    monkeypatch.setattr(spawner, "daemon_identities", lambda: {f"{HOLDER}#teemu@n": "tunnel"})
    monkeypatch.setattr(spawner.Spawner, "on_wake", lambda self, agent, trigger="wake": woken.append(agent))
    monkeypatch.setattr(spawner.Spawner, "serve_forever", lambda self: made.append(self) or 0)
    assert spawn.main() == 0
    assert spawner.discover_agents(paths.data_dir()) == [f"{HOLDER}#teemu@n", "uutiset#teemu@n"]
    made[0].on_wake(f"{HOLDER}#teemu@n")
    made[0].on_wake("uutiset#teemu@n")
    assert woken == ["uutiset#teemu@n"]
