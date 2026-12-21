"""Integration: the owner's workplace shares a crewaimeat run's result with a workspace (suositus 11, osa C).

The node's own step (aimeat-protocol services/agent/workplace.ts, shareFinishedWork): when the owner has
named a workspace for an agent (PUT /v1/agents/:name/workplace), every task the agent completes has its
result records changed from private/owner to `workspace`, readable by that workspace's members. A
result record is the key the completion named (`deliverable_key`) and what the run tagged `task:<id>`.

This runs crewaimeat's own close against a REAL node through a REAL serve daemon, as
test_task_decline_live.py does: `_make_publish_cb` writes the deliverable, `_make_complete_cb`
completes the task. Then a second account, a member of the workspace, reads the deliverable:
  * a run finished BEFORE the owner named the workplace stays the owner's (the member reads a miss);
  * a run finished AFTER is read by the member, value as the agent wrote it;
  * a person who is not a member reads a miss either way.

Skips without an aimeat-protocol checkout (AIMEAT_PROTOCOL_DIR, else ../aimeat-protocol, `pnpm install`
done): a fleet machine's test, not CI's.
"""

from __future__ import annotations

import os
import time
import urllib.parse
from pathlib import Path

import pytest
import requests
from owner_login import register_owner
from test_concierge_followup_live import _start_node
from test_concierge_propose_live import _free_port, _kill, _token, connector_start
from test_concierge_propose_live import pytestmark as _live_marks

pytestmark = _live_marks

AGENT = "jakaja"
SCOPES = ["memory:read", "memory:write", "task:write"]
# A workspace as a person sets one up: with a manifest. One with none opens to no reader at all (the
# node's read gate needs the manifest, access-guard.ts decideWorkspaceRead), measured 2026-12-21: the
# record turned `workspace` and the member still read a miss.
MANIFEST = {
    "manifestVersion": "1.0",
    "id": "tulokset",
    "name": "Tulokset",
    "kind": "project",
    "status": "active",
    "summary": "Where the agent's results are read",
    "objectTypes": [
        {
            "name": "note",
            "namespace": "shared.notes",
            "schemaRef": "tulokset.note",
            "backing": "memory",
            "writeRole": "member",
            "mode": "records",
        }
    ],
}


class Scene:
    base = ""
    owner = ""
    gaii = ""
    owner_headers: dict = {}
    member_headers: dict = {}
    stranger_headers: dict = {}
    org = ""
    ws = ""
    home: Path | None = None


def _ok(r: requests.Response, what: str) -> dict:
    body = r.json()
    assert body.get("ok"), f"{what}: {r.status_code} {body}"
    return body["data"]


@pytest.fixture(scope="module")
def scene(tmp_path_factory):
    s = Scene()
    tmp = tmp_path_factory.mktemp("workplace-live")
    s.home = tmp / "home"
    (s.home / "tokens").mkdir(parents=True)
    port = _free_port()
    s.base = f"http://localhost:{port}"
    node = _start_node(tmp, port, s.base)
    serve_pid = None
    old_home = os.environ.get("AIMEAT_HOME")
    try:
        stamp = int(time.time())
        s.owner, s.owner_headers = register_owner(s.base, f"wpowner{stamp}")
        member, s.member_headers = register_owner(s.base, f"wpmember{stamp}")
        _, s.stranger_headers = register_owner(s.base, f"wpstranger{stamp}")

        s.org = _ok(
            requests.post(f"{s.base}/v1/organisms", headers=s.owner_headers, json={"name": "Jako Oy"}, timeout=20),
            "organism",
        )["organism"]["id"]
        s.ws = _ok(
            requests.post(
                f"{s.base}/v1/organisms/{s.org}/workspaces",
                headers=s.owner_headers,
                json={"name": "Tulokset", "manifest": MANIFEST},
                timeout=20,
            ),
            "workspace",
        )["ws"]
        _ok(
            requests.post(
                f"{s.base}/v1/organisms/{s.org}/members",
                headers=s.owner_headers,
                json={"ghii": member, "workspaces": [s.ws]},
                timeout=20,
            ),
            "member",
        )

        r = requests.post(
            f"{s.base}/v1/agents",
            headers=s.owner_headers,
            json={"name": AGENT, "owner": s.owner, "capabilities": ["memory"], "scopes": SCOPES},
            timeout=20,
        )
        assert r.status_code == 201, r.text
        data = r.json()["data"]
        s.gaii = data["agent"]["gaii"]
        token = _token(s.base, s.gaii, data["private_key"], agent=True)
        (s.home / "tokens" / f"{AGENT}@{s.owner}.token").write_text(token, encoding="utf-8")
        cfg = s.home / "agents" / AGENT
        cfg.mkdir(parents=True)
        (cfg / "config.yaml").write_text(
            f"agent: {AGENT}\nowner: {s.owner}\nnode_url: {s.base}\nprimary: true\n", encoding="utf-8"
        )
        os.environ["AIMEAT_HOME"] = str(s.home)
        from aimeat_crewai.mcp_client import ensure_serve

        doc = ensure_serve(**connector_start(), env={**os.environ, "AIMEAT_HOME": str(s.home)}, start_timeout=120)
        serve_pid = doc.get("pid")
        yield s
    finally:
        _kill(serve_pid)
        if node.poll() is None:
            node.kill()
            node.wait(timeout=20)
        if old_home is None:
            os.environ.pop("AIMEAT_HOME", None)
        else:
            os.environ["AIMEAT_HOME"] = old_home


@pytest.fixture
def live(scene, monkeypatch):
    monkeypatch.setenv("AIMEAT_HOME", str(scene.home))
    from crewaimeat import aimeat_crew

    aimeat_crew._serve_reset()
    return scene


def _active_task(s: Scene, title: str) -> str:
    d = _ok(
        requests.post(
            f"{s.base}/v1/agents/{AGENT}/tasks",
            headers=s.owner_headers,
            json={"title": title, "description": title},
            timeout=20,
        ),
        "task",
    )
    tid = (d.get("task") or d)["id"]
    _ok(
        requests.post(f"{s.base}/v1/agents/{AGENT}/tasks/{tid}/start", headers=s.owner_headers, json={}, timeout=20),
        "start",
    )
    return tid


def _run_through_the_scaffold(s: Scene, text: str) -> tuple[str, str]:
    """One run as the scaffold closes it: the deliverable written by the publish callback, then the
    task completed by the complete callback. Answers (task id, deliverable key)."""
    from types import SimpleNamespace

    from crewaimeat import aimeat_crew
    from crewaimeat.lifecycle import run_started_iso

    since = run_started_iso()
    tid = _active_task(s, text)
    key = f"crews.{AGENT}.{tid.split('-', 1)[0]}"
    aimeat_crew._make_publish_cb(AGENT, key, task_id=tid)(SimpleNamespace(raw=text))
    aimeat_crew._make_complete_cb(AGENT, tid, mem_key=key, since=since)(None)
    status = _ok(requests.get(f"{s.base}/v1/agents/{AGENT}/tasks/{tid}", headers=s.owner_headers, timeout=20), "get")
    assert (status.get("task") or status)["status"] == "done", status
    return tid, key


def _read_as(s: Scene, headers: dict, key: str) -> tuple[int, object]:
    """What one account reads at the agent's key, after the node's step had its moment."""
    url = f"{s.base}/v1/memory/{urllib.parse.quote(s.gaii, safe='')}/{urllib.parse.quote(key, safe='')}"
    deadline = time.monotonic() + 5
    while True:
        r = requests.get(url, headers=headers, timeout=20)
        if r.status_code == 200 or time.monotonic() > deadline:
            break
        time.sleep(0.3)  # the share runs after the completion answers (void shareFinishedWork)
    body = r.json()
    return r.status_code, (body.get("data") or {}).get("value") if body.get("ok") else body.get("error", {}).get("code")


def _visibility(s: Scene, key: str) -> dict:
    url = f"{s.base}/v1/memory/{urllib.parse.quote(s.gaii, safe='')}/{urllib.parse.quote(key, safe='')}"
    d = _ok(requests.get(url, headers=s.owner_headers, timeout=20), "owner read")
    return {"visibility": d.get("visibility")}  # the read does not name the workspace (workspaceRef)


def test_a_member_reads_a_run_finished_after_the_owner_named_the_workplace(live):
    _, before_key = _run_through_the_scaffold(live, "Ennen työpaikkaa kirjoitettu tulos.")
    before = {
        "owner_sees": _visibility(live, before_key),
        "member_reads": _read_as(live, live.member_headers, before_key),
    }

    _ok(
        requests.put(
            f"{live.base}/v1/agents/{AGENT}/workplace",
            headers=live.owner_headers,
            json={"organism_id": live.org, "workspace_id": live.ws},
            timeout=20,
        ),
        "workplace",
    )
    _, after_key = _run_through_the_scaffold(live, "Työpaikan jälkeen kirjoitettu tulos.")
    after = {
        "owner_sees": _visibility(live, after_key),
        "member_reads": _read_as(live, live.member_headers, after_key),
        "stranger_reads": _read_as(live, live.stranger_headers, after_key),
        "member_reads_the_earlier": _read_as(live, live.member_headers, before_key),
    }
    print("\nMEASURED", {"before": before, "after": after})
    assert before["member_reads"][0] != 200, "a run before the workplace stays the owner's"
    assert after["owner_sees"]["visibility"] == "workspace", after
    assert after["member_reads"] == (200, "Työpaikan jälkeen kirjoitettu tulos."), after
    assert after["stranger_reads"][0] != 200, "a person outside the workspace reads nothing"
    assert after["member_reads_the_earlier"][0] != 200, "work finished before the workplace is not touched"
