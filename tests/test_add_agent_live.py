"""Integration: `crewaimeat add` against a REAL node, through a REAL serve daemon. Nothing below it is faked.

The four endings the command promises:
  1. a second agent: proposed through the first, approved by the owner, taken on by the RUNNING connector
     (no restart), and the command ends 0 because the connector itself says it carries the agent;
  2. a proposal the node refuses (the name is taken): nothing is made, the node's own words are given;
  3. an owner who does not approve: the wait ends at its limit, the proposal still waits;
  4. a declined proposal ends the wait at once.
The first agent of an empty home (device authorization) runs `npx`, which the suite's process guard does not
admit: tests/test_add_agent.py holds what it asks for, and it was run by hand on 2026-12-22.

Where the node comes from, and when this skips: tests/test_concierge_propose_live.py.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
import urllib.request

import pytest
import requests

from tests.owner_login import register_owner
from tests.test_concierge_propose_live import AIMEAT_DIR, _free_port, _kill, _token, connector_start

FIRST = "seat"
CREW = '''"""{name}: answers support questions from the handbook."""
AGENT_NAME = "{name}"
TOOLS = ["memory", "schedule"]
RUN_MODE = "spawn"
def build_domain(ctx):
    return [], []
def run():
    pass
'''

pytestmark = [
    pytest.mark.skipif(
        AIMEAT_DIR is None, reason="needs an aimeat-protocol checkout with `pnpm install` done (AIMEAT_PROTOCOL_DIR)"
    ),
    pytest.mark.loopback,
]


@pytest.fixture(scope="module")
def place(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("add-live")
    home, port = tmp / "home", _free_port()
    home.mkdir()
    base = f"http://localhost:{port}"
    env = {**os.environ, "AIMEAT_PORT": str(port), "AIMEAT_BASE_URL": base, "AIMEAT_CONNECT_TUNNEL_ENABLED": "true"}
    env |= {f"AIMEAT_RL_{k}": "100000" for k in ("GLOBAL", "AUTH", "WORK", "MEMORY")}
    env.pop("AIMEAT_DEFAULT_AGENT_SCOPES", None)
    start = ["node", "--import", "tsx", "src/index.ts", "start", "--db", "sqlite", "--db-path", str(tmp / "n.db")]
    with open(tmp / "node.log", "wb") as log:
        node = subprocess.Popen([*start, "--port", str(port)], cwd=AIMEAT_DIR, env=env, stdout=log, stderr=log)
    serve_pid, old_home = None, os.environ.get("AIMEAT_HOME")
    try:
        deadline = time.monotonic() + 120
        while True:
            try:
                with urllib.request.urlopen(f"{base}/v1/spec", timeout=2):
                    break
            except OSError:
                if node.poll() is not None or time.monotonic() > deadline:
                    pytest.fail((tmp / "node.log").read_text(encoding="utf-8", errors="replace")[-2000:])
                time.sleep(0.3)
        owner, headers = register_owner(base, f"addowner{int(time.time())}")
        scopes = ["memory:read", "memory:write", "task:write", "agent:read", "agent:write", "organism:read"]
        r = requests.post(
            f"{base}/v1/agents",
            headers=headers,
            json={"name": FIRST, "owner": owner, "capabilities": ["memory"], "scopes": scopes},
            timeout=20,
        )
        assert r.status_code == 201, r.text
        token = _token(base, r.json()["data"]["agent"]["gaii"], r.json()["data"]["private_key"], agent=True)
        (home / "tokens").mkdir()
        (home / "tokens" / f"{FIRST}@{owner}.token").write_text(token, encoding="utf-8")
        (home / "agents" / FIRST).mkdir(parents=True)
        (home / "agents" / FIRST / "config.yaml").write_text(
            f"agent: {FIRST}\nowner: {owner}\nnode_url: {base}\nprimary: true\n", encoding="utf-8"
        )
        os.environ["AIMEAT_HOME"] = str(home)
        from aimeat_crewai.mcp_client import ensure_serve

        doc = ensure_serve(**connector_start(), env={**os.environ, "AIMEAT_HOME": str(home)}, start_timeout=120)
        serve_pid = doc.get("pid")
        (tmp / "crews").mkdir()
        yield {"base": base, "owner": owner, "headers": headers, "home": home, "root": tmp}
    finally:
        _kill(serve_pid)
        _kill(node.pid)
        if old_home is None:
            os.environ.pop("AIMEAT_HOME", None)
        else:
            os.environ["AIMEAT_HOME"] = old_home


@pytest.fixture
def add(place, monkeypatch):
    """Run the command in the place's home, for a crew file of the given name."""
    monkeypatch.setenv("AIMEAT_HOME", str(place["home"]))
    from crewaimeat import add_agent, agent_manifest, aimeat_crew

    aimeat_crew._serve_reset()
    monkeypatch.setattr(add_agent, "NODE_POLL_S", 1.0)
    monkeypatch.setattr(add_agent, "POLL_S", 0.5)

    def run(name: str, *args: str) -> int:
        path = place["root"] / "crews" / f"{name.replace('-', '_')}_crew.py"
        path.write_text(CREW.format(name=name), encoding="utf-8")
        agent_manifest._load.cache_clear()
        return add_agent.main([name, "--root", str(place["root"]), *args])

    return run


def _proposal(place, name: str) -> dict | None:
    r = requests.get(f"{place['base']}/v1/agents/v2/agent-proposals", headers=place["headers"], timeout=20).json()
    return next((p for p in r["data"]["proposals"] if p["name"] == name), None)


def _settle_when_seen(place, name: str, what: str) -> tuple[threading.Thread, dict]:
    """The owner's press, made as soon as the proposal is on the node."""
    seen: dict = {}

    def press():
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and not (p := _proposal(place, name)):
            time.sleep(0.3)
        url = f"{place['base']}/v1/agents/v2/agent-proposals/{p['id']}/{what}"
        seen.update(proposal=p, answer=requests.post(url, headers=place["headers"], json={}, timeout=60).json())

    t = threading.Thread(target=press, daemon=True)
    t.start()
    return t, seen


def test_a_second_agent_is_made_with_one_approval_and_no_restart(place, add, capsys):
    from crewaimeat.spawner import _serve_doc

    before = _serve_doc().get("pid")
    t, seen = _settle_when_seen(place, "support-bot", "approve")
    code = add("support-bot", "--wait", "1")
    t.join(10)
    out = capsys.readouterr().out
    assert code == 0, (out, seen)
    p = seen["proposal"]
    assert p["crew_file"] is True and not p.get("crew_def")
    assert p["mode"] == "task-runner" and p["run_mode"] == "spawn"
    assert {"memory:read", "memory:write", "task:write"} <= set(p["scopes"])
    assert seen["answer"]["data"]["attached"] is True, seen["answer"]
    assert "connected on this computer" in out and place["base"] in out
    assert _serve_doc().get("pid") == before, "the same connector process took it on"
    assert add("support-bot") == 0 and "already connected" in capsys.readouterr().out


def test_a_refused_proposal_makes_nothing(place, add, capsys):
    r = requests.post(
        f"{place['base']}/v1/agents",
        headers=place["headers"],
        json={"name": "elsewhere", "owner": place["owner"], "capabilities": ["memory"], "scopes": ["memory:read"]},
        timeout=20,
    )
    assert r.status_code == 201, r.text
    assert add("elsewhere") == 1
    out = capsys.readouterr().out
    assert "NAME_TAKEN" in out and _proposal(place, "elsewhere") is None


def test_an_owner_who_does_not_approve_ends_at_the_limit(place, add, capsys):
    assert add("waits-here", "--wait", "0.05") == 1
    out = capsys.readouterr().out
    assert "still waits" in out and _proposal(place, "waits-here")["state"] == "proposed"
    # The same command again finds the standing proposal; it does not make a second one.
    assert add("waits-here", "--no-wait") == 0
    assert "already proposed" in capsys.readouterr().out


def test_a_declined_proposal_ends_the_wait(place, add, capsys):
    t, _seen = _settle_when_seen(place, "not-wanted", "decline")
    assert add("not-wanted", "--wait", "1") == 1
    t.join(10)
    assert "declined" in capsys.readouterr().out
