"""Integration: two writers of one read-modify-write key against a REAL node (suositus 11, osa B).

The key is the Sanomat front-page index `newspaper.frontpage`. editorial-writer rebuilds it after each
edition: `index_frontpage_auto` reads the list, merges in the edition's entries and writes the whole
list back. The fleet's worker logs say editorial-writer runs two tasks at once ("EXECUTE concurrency:
up to 2 tasks in parallel"), so two editions that finish together (a missed day run again beside
today's) are two writers of the one key.

The test runs the real tool twice in parallel, for two dates, through a real serve daemon to a real
node. A barrier holds each writer's FIRST write until both have read, which is the collision made
certain instead of left to timing. Before crewaimeat.memory_update, the second write was built from a
list without the first writer's date, and that date was gone from the front page while both writers
answered "OK" (measured 2026-12-21: 18.12 and 19.12 in, 18.12 alone out).

Skips without an aimeat-protocol checkout (AIMEAT_PROTOCOL_DIR, else ../aimeat-protocol, `pnpm install`
done): a fleet machine's test, not CI's.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
import requests
from owner_login import register_owner
from test_concierge_followup_live import _start_node
from test_concierge_propose_live import _free_port, _kill, _token, connector_start
from test_concierge_propose_live import pytestmark as _live_marks

pytestmark = _live_marks

AGENT = "toimittaja"
SCOPES = ["memory:read", "memory:write"]
INDEX = "newspaper.frontpage"


class Scene:
    base = ""
    home: Path | None = None


@pytest.fixture(scope="module")
def scene(tmp_path_factory):
    s = Scene()
    tmp = tmp_path_factory.mktemp("version-live")
    s.home = tmp / "home"
    (s.home / "tokens").mkdir(parents=True)
    port = _free_port()
    s.base = f"http://localhost:{port}"
    node = _start_node(tmp, port, s.base)
    serve_pid = None
    old_home = os.environ.get("AIMEAT_HOME")
    try:
        owner, headers = register_owner(s.base, f"vrowner{int(time.time())}")
        r = requests.post(
            f"{s.base}/v1/agents",
            headers=headers,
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


def _call(tool: str, payload: dict) -> dict:
    from crewaimeat import aimeat_crew

    out = aimeat_crew._aimeat_call(AGENT, tool, payload, return_error=True)
    assert isinstance(out, dict) and out.get("ok") is not False, f"{tool}: {out}"
    return out


def _edition(date: str) -> None:
    """What the desks leave for one evening edition: two articles and the editorial."""
    for cat in ("politiikka", "talous"):
        _call(
            "aimeat_memory_write",
            {"key": f"news.{date}.evening.article.{cat}", "value": f"# {cat} {date}\nTeksti.", "visibility": "public"},
        )
    _call(
        "aimeat_memory_write",
        {"key": f"news.{date}.evening.editorial", "value": f"# Pääkirjoitus {date}\nTeksti.", "visibility": "public"},
    )


def _dates_in_index() -> set[str]:
    from crewaimeat import aimeat_crew

    cur = aimeat_crew._aimeat_call(AGENT, "aimeat_memory_read", {"key": INDEX})
    return {e.get("date") for e in ((cur or {}).get("value") or []) if isinstance(e, dict)}


def _two_editions_at_once(monkeypatch, dates: tuple[str, str]) -> tuple[dict[str, str], list[str]]:
    """Rebuild the index for both dates in parallel, each writer's first index write held until both
    have read. Answers each writer's own answer, and the code of every index write the node refused."""
    from crewaimeat import memory_tools, memory_update

    real = memory_update._aimeat_call
    barrier = threading.Barrier(2, timeout=60)
    held = threading.local()
    refused: list[str] = []

    def gated(agent, tool, payload, *a, **kw):  # noqa: ANN001, ANN002, ANN003
        is_index_write = tool == "aimeat_memory_write" and payload.get("key") == INDEX
        if is_index_write and not getattr(held, "done", False):
            held.done = True
            barrier.wait()  # both writers have read the index by now
        out = real(agent, tool, payload, *a, **kw)
        if is_index_write and isinstance(out, dict) and out.get("ok") is False:
            refused.append(str((out.get("error") or {}).get("code")))
        return out

    monkeypatch.setattr(memory_update, "_aimeat_call", gated)
    auto = {t.name: t for t in memory_tools.make_memory_tools(AGENT)}["index_frontpage_auto"]
    answers: dict[str, str] = {}

    def run(date: str) -> None:
        answers[date] = auto.run(date=date, edition="evening")

    threads = [threading.Thread(target=run, args=(d,)) for d in dates]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    return answers, refused


def test_the_read_carries_the_version_and_a_missing_key_says_so(live):
    from crewaimeat import aimeat_crew

    missing = aimeat_crew._aimeat_call(AGENT, "aimeat_memory_read", {"key": "ei.ole"}, quiet=True, return_error=True)
    _call("aimeat_memory_write", {"key": "on.olemassa", "value": [1], "visibility": "owner"})
    there = aimeat_crew._aimeat_call(AGENT, "aimeat_memory_read", {"key": "on.olemassa"}, return_error=True)
    print("\nMEASURED read", {"missing": missing.get("error"), "there_version": there.get("version")})
    assert missing["ok"] is False and missing["error"]["code"] == "NOT_FOUND"
    assert there["version"] == 1 and there["value"] == [1]


def test_two_editions_finishing_together_both_stay_on_the_front_page(live, monkeypatch):
    dates = ("2026-12-18", "2026-12-19")
    for d in dates:
        _edition(d)

    answers, refused = _two_editions_at_once(monkeypatch, dates)
    found = _dates_in_index()
    print("\nMEASURED", {"answers": answers, "refused_writes": refused, "dates_in_index": sorted(found)})

    assert set(dates) <= found, f"an edition fell off the front page: {sorted(found)}"
    assert refused == ["VERSION_CONFLICT"], "the second writer met the lock once and wrote again"
    assert all(a.startswith("OK") for a in answers.values()), answers
