"""Integration: a spawned worker plans a waiting task once, against a REAL node.

Store test place guestkoe5rdvaq, 2026-12-02 (fleet image crew85): the agent `kampaamouutiset` was woken
every hour from 07.00 to 18.00 UTC, and every worker logged `PROPOSE task ... deterministic todo
proposal, 3 step(s)` for the same queued task, which already had its plan and waited for its owner. The
set of planned ids lives in the worker's memory, and every spawned worker starts empty. aimeat-crewai
0.41.1 plans a queued task only when it has no live plan (`_tasks_needing_plan`).

Here the whole real chain runs: the node from an aimeat-protocol checkout, the real `aimeat connect serve
--http` daemon, and `crewaimeat.run_once.run_once`, the worker's own entry point, called twice as two
wakes start two workers. The agent's tasks wait for its owner (`task_start: confirm`), as the test
place's did, so its plan is the task-runner's deterministic one and no model is called.

Skips where the other live suites skip (no aimeat-protocol checkout with `pnpm install` done).
"""

from __future__ import annotations

import os
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest
import requests

from tests.owner_login import register_owner
from tests.test_concierge_propose_live import AIMEAT_DIR, _free_port, _kill, _token, connector_start

AGENT = "replanner"

CREW = """
from crewai import Agent, Task

from crewaimeat.aimeat_crew import CrewSpec, run_crew

AGENT_NAME = "replanner"
TAGS = ["role:replan-test"]


def build_domain(ctx):
    a = Agent(role="Writer", goal="Write", backstory="Writes.", llm=ctx.llm)
    return [a], [Task(description=ctx.prompt or "", expected_output="text", agent=a)]


def run():
    run_crew(CrewSpec(agent_name=AGENT_NAME, build_domain=build_domain, tags=TAGS))
"""

pytestmark = [
    pytest.mark.skipif(
        AIMEAT_DIR is None, reason="needs an aimeat-protocol checkout with `pnpm install` done (AIMEAT_PROTOCOL_DIR)"
    ),
    pytest.mark.loopback,
]


@pytest.fixture(scope="module")
def place(tmp_path_factory):
    """A node, its daemon, a crew file for the agent, and the agent with its tasks held for its owner."""
    from crewaimeat.env_guard import load_env

    load_env(Path(__file__).resolve().parents[1] / ".env", quiet=True)
    tmp = tmp_path_factory.mktemp("replan-live")
    home = tmp / "home"
    home.mkdir()
    root = tmp / "repo"
    (root / "crews").mkdir(parents=True)
    (root / "crews" / f"{AGENT}_crew.py").write_text(CREW, encoding="utf-8")
    port = _free_port()
    base = f"http://localhost:{port}"
    env = {
        **os.environ,
        "AIMEAT_PORT": str(port),
        "AIMEAT_BASE_URL": base,
        "AIMEAT_CONNECT_TUNNEL_ENABLED": "true",
        "AIMEAT_RL_GLOBAL": "100000",
        "AIMEAT_RL_AUTH": "10000",
        "AIMEAT_RL_WORK": "10000",
        "AIMEAT_RL_MEMORY": "10000",
    }
    env.pop("AIMEAT_DEFAULT_AGENT_SCOPES", None)
    node = subprocess.Popen(
        ["node", "--import", "tsx", "src/index.ts", "start", "--db", "sqlite", "--db-path", str(tmp / "n.db")]
        + ["--port", str(port)],
        cwd=AIMEAT_DIR,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    serve_pid = None
    old_home = os.environ.get("AIMEAT_HOME")
    try:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if node.poll() is not None:
                pytest.fail(f"node exited early ({node.returncode})")
            try:
                with urllib.request.urlopen(f"{base}/v1/spec", timeout=2) as r:
                    if r.status == 200:
                        break
            except OSError:
                time.sleep(0.3)
        else:
            pytest.fail("node did not become ready within 120 s")

        owner, owner_headers = register_owner(base, f"rpowner{int(time.time())}")
        r = requests.post(
            f"{base}/v1/agents",
            headers=owner_headers,
            json={"name": AGENT, "owner": owner, "capabilities": ["memory"], "scopes": ["*"]},
            timeout=20,
        )
        assert r.status_code == 201, r.text
        gaii = r.json()["data"]["agent"]["gaii"]
        token = _token(base, gaii, r.json()["data"]["private_key"], agent=True)
        # The test place's agent held every task for its owner; here the owner says so in one setting.
        held = requests.patch(
            f"{base}/v1/agents/{AGENT}/task-start", headers=owner_headers, json={"task_start": "confirm"}, timeout=20
        )
        assert held.json().get("ok"), held.text
        (home / "tokens").mkdir()
        (home / "tokens" / f"{AGENT}@{owner}.token").write_text(token, encoding="utf-8")
        (home / "agents" / AGENT).mkdir(parents=True)
        (home / "agents" / AGENT / "config.yaml").write_text(
            f"agent: {AGENT}\nowner: {owner}\nnode_url: {base}\nprimary: true\n", encoding="utf-8"
        )
        os.environ["AIMEAT_HOME"] = str(home)
        from aimeat_crewai.mcp_client import ensure_serve

        doc = ensure_serve(**connector_start(), env={**os.environ, "AIMEAT_HOME": str(home)}, start_timeout=120)
        serve_pid = doc.get("pid")
        from crewaimeat import aimeat_crew

        aimeat_crew._serve_reset()
        yield {"base": base, "owner_headers": owner_headers, "home": home, "root": root}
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
def home(place, monkeypatch):
    """conftest gives every test its own empty AIMEAT_HOME; this test works in the place's."""
    monkeypatch.setenv("AIMEAT_HOME", str(place["home"]))
    from crewaimeat import aimeat_crew
    from crewaimeat import capability_test as ct

    aimeat_crew._serve_reset()
    # The first worker drives Hello Integration, and that start also takes the node's capability test,
    # one step of which is the crew's MODEL (`_maybe_take_capability_test`). This test measures the
    # planning of a waiting task and calls no model; the marker the runtime itself writes says the test
    # was already taken here, so the start leaves it alone.
    ct.mark(AGENT, "not this test's subject: test_replan_live measures planning, with no model")
    return place


def _new_task(place: dict, title: str) -> str:
    r = requests.post(
        f"{place['base']}/v1/agents/{AGENT}/tasks",
        headers=place["owner_headers"],
        json={"title": title, "description": f"{title}."},
        timeout=20,
    ).json()
    assert r.get("ok"), r
    return (r["data"].get("task") or r["data"])["id"]


def _task(place: dict, tid: str) -> dict:
    d = requests.get(
        f"{place['base']}/v1/agents/{AGENT}/tasks/{tid}", headers=place["owner_headers"], timeout=20
    ).json()["data"]
    return d.get("task") or d


def _worker(place: dict, capsys) -> str:
    """One spawned worker's run, through the worker's own entry point. Returns what it printed."""
    from crewaimeat import aimeat_crew
    from crewaimeat.run_once import run_once

    try:
        code = run_once(AGENT, root=place["root"], quiet=False)
    finally:
        # A worker is its own process, and its exit releases the agent's single-instance lock. Here the
        # workers share this process, so the lock's handles are closed as that exit would close them.
        for fh in aimeat_crew._SINGLE_INSTANCE_HANDLES:
            fh.close()
        aimeat_crew._SINGLE_INSTANCE_HANDLES.clear()
    out = capsys.readouterr()
    log = out.out + out.err
    dump = os.environ.get("REPLAN_LOG_DUMP")
    if dump:  # the whole run log, for a person reading a failure
        with Path(dump).open("a", encoding="utf-8") as fh:
            fh.write(f"\n==== worker exit {code} ====\n{log}")
    assert code == 0, f"the worker exited {code}:\n{log[-4000:]}"
    return log


def _proposed(log: str, tid: str) -> list[str]:
    """The PROPOSE phases started for `tid`: the daemon's `PROPOSE task <id>: <title>` line (its `... done`
    line follows each one)."""
    return [line for line in log.splitlines() if f"PROPOSE task {tid}:" in line]


def test_a_waiting_task_is_planned_once_across_workers(home, capsys):
    place = home
    # A new agent's first start only onboards (Hello Integration), as on any place; the test place's
    # agent had long been onboarded.
    assert "ONBOARDING-ONLY done" in _worker(place, capsys)
    first = _new_task(place, "Write the first brief")

    log1 = _worker(place, capsys)
    assert len(_proposed(log1, first)) == 1, "the first worker plans the new task:\n" + log1[-4000:]
    task = _task(place, first)
    assert task["status"] == "queued", task["status"]
    assert any(t.get("status") != "outdated" for t in task.get("todos") or []), "it waits with its plan"

    # A second task arrives with no plan, and its wake starts a new worker, as on the test place.
    second = _new_task(place, "Write the second brief")
    log2 = _worker(place, capsys)
    assert _proposed(log2, first) == [], "the task that waits with its plan is not planned again:\n" + "\n".join(
        _proposed(log2, first)
    )
    assert len(_proposed(log2, second)) == 1, "the task without a plan is planned once:\n" + log2[-4000:]

    log3 = _worker(place, capsys)
    assert _proposed(log3, first) == [] and _proposed(log3, second) == [], "a third worker plans neither"
    assert _task(place, first)["status"] == "queued" and _task(place, second)["status"] == "queued"
