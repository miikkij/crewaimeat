"""Integration: what the owner sees when a run meets its definition's `tool_limits`, on a REAL node.

A real node, a real serve daemon, real tasks, and `run_crew`'s own builder with a real crewai kickoff; the
model and the tool's work are stubs. The offline tests (test_tool_limits.py) cannot show these:
  - the task ends DONE on the node with the note in its closing words, and the published result carries it;
  - the owner's notifications hold ONE line after two runs;
  - an agent without `notifications:send` is refused the notification by the node, and its task still ends
    done: the refusal check of the completion does not see a call made after the close;
  - the agent's statistics record on the node names the run that met the limit.

Skips without an aimeat-protocol checkout (AIMEAT_PROTOCOL_DIR, else ../aimeat-protocol, `pnpm install`
done): a fleet machine's test, not CI's.
"""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import nullcontext
from pathlib import Path

import pytest
import requests
from owner_login import register_owner
from test_concierge_followup_live import _start_node
from test_concierge_propose_live import _free_port, _kill, _token, connector_start
from test_concierge_propose_live import pytestmark as _live_marks

pytest.importorskip("crewai")
pytestmark = _live_marks

BASIC = ["memory:read", "memory:write", "task:read", "task:write"]
AGENTS = {"limit-told": [*BASIC, "notifications:send"], "limit-quiet": BASIC}
NOTE = "The limit for the tool probe was reached: 2 calls were made, 4 were not."


class Scene:
    base = ""
    headers: dict = {}
    home: Path | None = None


@pytest.fixture(scope="module")
def scene(tmp_path_factory):
    s = Scene()
    tmp = tmp_path_factory.mktemp("tool-limits-live")
    s.home = tmp / "home"
    (s.home / "tokens").mkdir(parents=True)
    port = _free_port()
    s.base = f"http://localhost:{port}"
    saved = os.environ.get("AIMEAT_HOME")
    node = _start_node(tmp, port, s.base)
    serve_pid = None
    try:
        owner, s.headers = register_owner(s.base, f"tlowner{int(time.time())}")
        for i, (name, scopes) in enumerate(AGENTS.items()):
            r = requests.post(
                f"{s.base}/v1/agents",
                headers=s.headers,
                json={"name": name, "owner": owner, "capabilities": ["memory"], "scopes": scopes},
                timeout=20,
            )
            assert r.status_code == 201, r.text
            data = r.json()["data"]
            r = requests.patch(
                f"{s.base}/v1/agents/{name}/mode", headers=s.headers, json={"mode": "task-runner"}, timeout=20
            )
            assert r.ok, r.text
            token = _token(s.base, data["agent"]["gaii"], data["private_key"], agent=True)
            (s.home / "tokens" / f"{name}@{owner}.token").write_text(token, encoding="utf-8")
            cfg = s.home / "agents" / name
            cfg.mkdir(parents=True)
            (cfg / "config.yaml").write_text(
                f"agent: {name}\nowner: {owner}\nnode_url: {s.base}\nprimary: {'true' if i == 0 else 'false'}\n",
                encoding="utf-8",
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
        if saved is None:
            os.environ.pop("AIMEAT_HOME", None)
        else:
            os.environ["AIMEAT_HOME"] = saved


def _builder(monkeypatch, name: str):
    """`run_crew`'s own per-task builder for a two-agent definition limited to two calls of `probe`."""
    from aimeat_crewai.liaison_handle import LiaisonHandle, liaison_for
    from crewai import Agent, BaseLLM
    from crewai.tools import tool

    from crewaimeat import aimeat_crew as ac
    from crewaimeat import crew_def

    turn = {"n": 0}

    class _Model(BaseLLM):
        def call(self, messages, **_kw):
            turn["n"] += 1
            if turn["n"] % 4 == 0:
                return "Thought: done\nFinal Answer: The answer is here."
            return f'Thought: look\nAction: probe\nAction Input: {{"q": "q{turn["n"]}"}}'

        def supports_function_calling(self):
            return False

        def supports_stop_words(self):
            return False

    @tool("probe")
    def probe(q: str) -> str:
        """Look something up."""
        return f"found {q}"

    model = _Model(model="stub")
    monkeypatch.setitem(crew_def.TOOL_REGISTRY, "probe", lambda _a, _c: [probe])
    captured: dict = {}
    monkeypatch.setattr(ac, "get_llm", lambda *a, **k: model)
    monkeypatch.setattr("crewaimeat.llm.report_road", lambda *_a: None)
    monkeypatch.setattr(ac, "run_crew_daemon", lambda *a, **k: captured.update(k))
    monkeypatch.setattr(ac, "_onboarding_state", lambda *_a: (True, 0))
    doc = {
        "agent_name": name,
        "agents": [
            {"name": n, "role": f"role {n}", "goal": "g", "backstory": "b", "tools": ["probe"]} for n in ("A", "B")
        ],
        "tasks": [
            {"id": "one", "agent": "A", "description": "{{ctx.prompt}}", "expected_output": "x"},
            {"id": "two", "agent": "B", "description": "write", "expected_output": "y", "context": ["one"]},
        ],
        "tool_limits": {"probe": 2},
    }
    ac.run_crew(crew_def.crewspec_from_json(doc))
    build = captured["build_crew"]
    liaison = Agent(role="liaison", goal="g", backstory="b", llm=model)
    return lambda task: build(task, liaison_for(build, LiaisonHandle(lambda: nullcontext(liaison)))).kickoff()


def _run_a_task(scene, name: str, run) -> dict:
    """One task ordered by the owner, run, and read back from the node."""
    url = f"{scene.base}/v1/agents/{name}/tasks"
    r = requests.post(url, headers=scene.headers, json={"title": "Look", "description": "Look it up"}, timeout=20)
    assert r.ok, r.text
    data = r.json()["data"]
    task = data.get("task") or data
    run(task)
    data = requests.get(f"{url}/{task['id']}", headers=scene.headers, timeout=20).json()["data"]
    return data.get("task") or data


def _notices(scene) -> list[dict]:
    data = requests.get(f"{scene.base}/v1/notifications", headers=scene.headers, timeout=20).json()["data"]
    return [n for n in data["notifications"] if "tool limit" in json.dumps(n)]


@pytest.fixture
def live(scene, monkeypatch, tmp_path):
    monkeypatch.setenv("AIMEAT_HOME", str(scene.home))
    from crewaimeat import aimeat_crew, run_stats

    monkeypatch.setattr(run_stats, "stats_dir", lambda: tmp_path / "stats")
    aimeat_crew._serve_reset()
    return scene


def test_the_owner_reads_it_under_the_result_and_once_in_the_notifications(live, monkeypatch):
    from crewaimeat import aimeat_crew
    from crewaimeat.memory_tools import read_owner_key

    run = _builder(monkeypatch, "limit-told")
    before = len(_notices(live))
    tasks = [_run_a_task(live, "limit-told", run) for _ in range(2)]
    notices = _notices(live)[before:] if before else _notices(live)
    print("\nMEASURED", {"tasks": [t["status"] for t in tasks], "notices": notices})

    assert [t["status"] for t in tasks] == ["done", "done"]
    assert len(notices) == 1 and NOTE in json.dumps(notices[0])
    key = re.search(r"crews\.limit-told\.[\w.-]+latest_output", json.dumps(tasks[0])).group(0)
    assert read_owner_key("limit-told", key).startswith("The answer is here.") and NOTE in read_owner_key(
        "limit-told", key
    )
    stats = read_owner_key("limit-told", aimeat_crew._stats_key("limit-told"))
    assert [r["tool_limits"]["probe"]["refused"] for r in stats["recent"]] == [4, 4]
    r = requests.get(
        f"{live.base}/v1/agents/limit-told/tasks/{tasks[-1]['id']}/events", headers=live.headers, timeout=20
    )
    assert NOTE in r.text, "the task's closing words"


def test_an_agent_that_may_not_notify_still_ends_its_task_done(live, monkeypatch):
    before = len(_notices(live))
    task = _run_a_task(live, "limit-quiet", _builder(monkeypatch, "limit-quiet"))
    assert task["status"] == "done", task
    assert len(_notices(live)) == before
