"""Integration: a declined task against a REAL node, through a REAL serve daemon (suositus 11, osa A).

The same road as test_concierge_followup_live.py: a real node from an aimeat-protocol checkout, a real
`aimeat connect serve --http` daemon, and crewaimeat's own `_aimeat_call` on the connector's /local/call
surface. Nothing below crewaimeat's code is faked.

What it measures, side by side, for the two ways a run that turned its request down can end:
  * the old end, `aimeat_task_fail` with a message that starts "Declined:";
  * the node's own end, `aimeat_task_decline` with the reason.
For each: the task's status and outcome, the event the owner's account records, the agent's failure
counters (`activity_stats`), and what a workflow step does when its task ends that way. Then the
scaffold's own close (`_make_complete_cb` after the agent called `decline_request`) ends a task as
declined.

Skips without an aimeat-protocol checkout (AIMEAT_PROTOCOL_DIR, else ../aimeat-protocol, `pnpm install`
done): a fleet machine's test, not CI's.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from owner_login import register_owner
from test_concierge_followup_live import _start_node
from test_concierge_propose_live import _free_port, _kill, _token, connector_start
from test_concierge_propose_live import pytestmark as _live_marks

pytestmark = _live_marks

AGENT = "kieltaja"
SCOPES = ["memory:read", "memory:write", "task:write", "workflow:read"]
OUT_KEY = "kieltaja.out"
CFG_KEY = "kieltaja.cfg"


class Scene:
    base = ""
    owner_headers: dict = {}
    home: Path | None = None


@pytest.fixture(scope="module")
def scene(tmp_path_factory):
    s = Scene()
    tmp = tmp_path_factory.mktemp("decline-live")
    s.home = tmp / "home"
    (s.home / "tokens").mkdir(parents=True)
    port = _free_port()
    s.base = f"http://localhost:{port}"
    node = _start_node(tmp, port, s.base)
    serve_pid = None
    old_home = os.environ.get("AIMEAT_HOME")
    try:
        owner, s.owner_headers = register_owner(s.base, f"dcowner{int(time.time())}")
        r = requests.post(
            f"{s.base}/v1/agents",
            headers=s.owner_headers,
            json={"name": AGENT, "owner": owner, "capabilities": ["memory"], "scopes": SCOPES},
            timeout=20,
        )
        assert r.status_code == 201, r.text
        data = r.json()["data"]
        token = _token(s.base, data["agent"]["gaii"], data["private_key"], agent=True)
        (s.home / "tokens" / f"{AGENT}@{owner}.token").write_text(token, encoding="utf-8")
        cfg = s.home / "agents" / AGENT
        cfg.mkdir(parents=True)
        (cfg / "config.yaml").write_text(
            f"agent: {AGENT}\nowner: {owner}\nnode_url: {s.base}\nprimary: true\n", encoding="utf-8"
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


# ── reading what the owner and the node see ─────────────────────────────────────────────────


def _owner(s: Scene, method: str, path: str, body: dict | None = None) -> dict:
    r = requests.request(method, f"{s.base}{path}", headers=s.owner_headers, json=body, timeout=20).json()
    assert r.get("ok"), f"{method} {path}: {r}"
    return r["data"]


def _active_task(s: Scene, title: str) -> str:
    d = _owner(s, "POST", f"/v1/agents/{AGENT}/tasks", {"title": title, "description": title})
    tid = (d.get("task") or d)["id"]
    _owner(s, "POST", f"/v1/agents/{AGENT}/tasks/{tid}/start", {})
    return tid


def _task(s: Scene, tid: str) -> dict:
    d = _owner(s, "GET", f"/v1/agents/{AGENT}/tasks/{tid}")
    return d.get("task") or d


def _outcome(s: Scene, tid: str) -> dict:
    d = _owner(s, "GET", f"/v1/agents/{AGENT}/tasks/{tid}")
    return d.get("outcome") or (d.get("task") or {}).get("outcome") or {}


def _failed_count(s: Scene) -> int:
    stats = _owner(s, "GET", f"/v1/agents/{AGENT}/activity").get("activity_stats") or {}
    return int(stats.get("tasksFailed") or 0)


def _owner_event_kinds(s: Scene, tid: str) -> list[str]:
    deadline = time.monotonic() + 10
    kinds: list[str] = []
    while time.monotonic() < deadline:
        events = _owner(s, "GET", "/v1/account/events").get("events") or []
        kinds = [e.get("kind") for e in events if e.get("subject") == tid]
        if kinds:
            return kinds
        time.sleep(0.3)  # the account event is written without waiting (void recordAccountEvent)
    return kinds


def _call(tool: str, payload: dict) -> dict:
    from crewaimeat import aimeat_crew

    out = aimeat_crew._aimeat_call(AGENT, tool, payload, return_error=True)
    assert isinstance(out, dict) and out.get("ok") is not False, f"{tool}: {out}"
    return out


# ── 1. the two ends, side by side ───────────────────────────────────────────────────────────


def test_the_old_end_is_a_failure_and_the_node_s_own_end_is_not(live):
    reason = "Posting is LAHETIN's work, not mine."

    before = _failed_count(live)
    old = _active_task(live, "Post this (old end)")
    _call("aimeat_task_fail", {"task_id": old, "message": f"Declined: the request was not carried out. {reason}"})
    after_old = _failed_count(live)

    new = _active_task(live, "Post this (node's end)")
    _call("aimeat_task_decline", {"task_id": new, "reason": reason})
    after_new = _failed_count(live)

    seen = {
        "old": {
            "status": _task(live, old)["status"],
            "outcome": _outcome(live, old),
            "owner_events": _owner_event_kinds(live, old),
            "tasksFailed": f"{before} -> {after_old}",
        },
        "decline": {
            "status": _task(live, new)["status"],
            "outcome": _outcome(live, new),
            "owner_events": _owner_event_kinds(live, new),
            "tasksFailed": f"{after_old} -> {after_new}",
        },
    }
    print("\nMEASURED", seen)

    assert seen["old"]["status"] == "failed"
    assert after_old == before + 1, "the old end counts as one failure"
    assert "agent_task_failed" in seen["old"]["owner_events"]

    assert seen["decline"]["status"] == "declined"
    assert after_new == after_old, "a decline moves no failure counter"
    assert "agent_task_declined" in seen["decline"]["owner_events"]
    assert reason in str(seen["decline"]["outcome"]), "the owner reads the reason on the task"


# ── 2. what a workflow step does with each ──────────────────────────────────────────────────


def _step_end(s: Scene, wf: str, end) -> dict:
    run = _owner(s, "POST", f"/v1/workflows/{wf}/run", {"mode": "full", "target": "live"})["runId"]
    deadline = time.monotonic() + 30
    r: dict = {}
    while time.monotonic() < deadline:
        r = _owner(s, "GET", f"/v1/workflows/{wf}/runs/{run}")
        st = (r.get("steps") or {}).get("s") or {}
        if st.get("state") == "dispatched" and st.get("taskIds"):
            break
        time.sleep(0.3)
    tid = r["steps"]["s"]["taskIds"][0]
    if _task(s, tid)["status"] == "queued":
        _owner(s, "POST", f"/v1/agents/{AGENT}/tasks/{tid}/start", {})
    end(tid)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        r = _owner(s, "GET", f"/v1/workflows/{wf}/runs/{run}")
        if r.get("status") not in ("running", "pending", None):
            break
        time.sleep(0.3)
    st = r["steps"]["s"]
    return {"run": r.get("status"), "step": st.get("state"), "code": (st.get("failure") or {}).get("code")}


def test_a_workflow_step_ends_the_same_way_for_both_with_its_own_code(live):
    _owner(live, "POST", "/v1/memory", {"key": CFG_KEY, "value": "on", "visibility": "private"})
    _owner(
        live,
        "PUT",
        f"/v1/agents/{AGENT}/offers",
        {
            "offers": [
                {
                    "id": "kirjoita",
                    "title": "Kirjoita",
                    "ask": "write one line",
                    "deliverable": {"format": "document", "location": {"key": OUT_KEY}},
                    "required_to_function": {"kind": "deterministic", "key": CFG_KEY, "op": "exists"},
                    "success_signal": {"kind": "deterministic", "key": OUT_KEY, "op": "nonempty"},
                }
            ]
        },
    )
    wf = f"decline-{int(time.time())}"
    _owner(
        live,
        "PUT",
        f"/v1/workflows/{wf}",
        {
            "title": {"en_US": "Decline"},
            "description": {"en_US": "one agent step"},
            "trigger": {"kind": "manual"},
            "vars": [],
            "on_step_fail": "inspect",
            "steps": [
                {
                    "id": "s",
                    "agent": AGENT,
                    "offer": "kirjoita",
                    "description": {"en_US": "Write"},
                    "required_to_function": "none",
                    "timeout_min": 10,
                }
            ],
        },
    )
    declined = _step_end(live, wf, lambda t: _call("aimeat_task_decline", {"task_id": t, "reason": "Not mine."}))
    failed = _step_end(live, wf, lambda t: _call("aimeat_task_fail", {"task_id": t, "message": "Declined: not mine."}))
    print("\nMEASURED workflow", {"decline": declined, "old": failed})

    assert declined["step"] == failed["step"] == "output-red", "neither leaves the step waiting"
    assert declined["code"] == "TASK_DECLINED"
    assert failed["code"] == "TASK_FAILED"


# ── 3. the scaffold's own close ends a declined run as declined ─────────────────────────────


def test_the_scaffold_ends_a_declined_run_as_declined(live):
    from crewaimeat import aimeat_crew
    from crewaimeat.crew_def import resolve_tool
    from crewaimeat.lifecycle import run_started_iso

    since = run_started_iso()
    before = _failed_count(live)
    tid = _active_task(live, "Post this on LinkedIn")
    [decline_tool] = resolve_tool("decline")(AGENT, SimpleNamespace(task={"id": tid}))
    decline_tool.run(reason="Posting is LAHETIN's work, not mine.")
    aimeat_crew._make_complete_cb(AGENT, tid, mem_key=f"crews.{AGENT}.{tid}", since=since)(None)

    assert _task(live, tid)["status"] == "declined"
    outcome = str(_outcome(live, tid))
    assert "Posting is LAHETIN's work" in outcome and f"crews.{AGENT}.{tid}" in outcome, outcome
    assert _failed_count(live) == before, "and the agent's failure count stays where it was"
