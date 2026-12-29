"""The computer's connector anchor (aimeat-protocol 2026-12-21, crewfive recommendation 09).

An anchor holds the connector's connection, takes on the agents the owner approves and reads the
owner's agent list (scopes agent:enrol and agent:read), and does no work. The node leaves it out of
every agent list. The connector loads it like an agent, so before this change every reader here took
it for one: doctor called it a ghost and offered `crewaimeat retire connector-anchor`, retire moved
its key aside (or, with --forget, deleted a key the node still accepts, because "not listed" looked
like "deleted"), and the roster read asked it only when it happened to sort first.

Each test builds a home with an anchor marked as `aimeat connect anchor` marks it: `anchor: true` in
its per-agent config, and `anchor: true` on its serve.json row. Both homes are covered: with an
anchor and without one, which must read exactly as before.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from crewaimeat import _home, health, retire, serve_guard, spawner
from crewaimeat.doctor import inventory
from crewaimeat.doctor.cli import run

CREW = 'AGENT_NAME = "{agent}"\nLLM_PROFILE = "coding"\n\n\ndef build_domain(ctx):\n    return ([], [])\n\n\ndef run():\n    pass\n'
NODE = "aimeat-x"


def _home_with(
    tmp_path: Path, monkeypatch, *, agents: list[str], anchor: str | None, row_mark: bool = True, cfg_mark: bool = True
) -> Path:
    """A repo with one crew file per agent and a connector home holding them and (optionally) an anchor."""
    root = tmp_path / "repo"
    (root / "crews").mkdir(parents=True)
    home = root / ".aimeat"
    (home / "keys").mkdir(parents=True)
    rows = []
    order = ([anchor] if anchor else []) + agents
    for name in sorted(order):  # the connector lists its identities in name order
        is_anchor = name == anchor
        if not is_anchor:
            (root / "crews" / f"{name.replace('-', '_')}_crew.py").write_text(CREW.format(agent=name), encoding="utf-8")
        (home / "keys" / f"{name}@o.key").write_text("{}", encoding="utf-8")
        cfg = home / "agents" / "o" / name
        cfg.mkdir(parents=True)
        cfg_text = "node_url: http://localhost:1\n" + ("anchor: true\n" if is_anchor and cfg_mark else "")
        (cfg / "config.yaml").write_text(cfg_text, encoding="utf-8")
        row = {
            "agent": name,
            "gaii": f"{name}#o@{NODE}",
            "owner": "o",
            "node_url": "http://localhost:1",
            "transport": "tunnel",
        }
        if is_anchor and row_mark:
            row["anchor"] = True
        rows.append(row)
    (home / "serve.json").write_text(json.dumps({"port": 0, "agents": rows}), encoding="utf-8")
    monkeypatch.setenv("AIMEAT_HOME", str(home))
    monkeypatch.chdir(root)
    return root


# ── the marks ─────────────────────────────────────────────────────────────────────────────────────
def test_the_anchor_is_found_by_its_config_and_by_its_row(tmp_path, monkeypatch):
    root = _home_with(tmp_path, monkeypatch, agents=["writer"], anchor="connector-anchor")
    home = root / ".aimeat"
    doc = json.loads((home / "serve.json").read_text(encoding="utf-8"))
    assert _home.anchor_identities(home) == {"connector-anchor@o"}
    assert _home.anchor_names(home, doc) == {"connector-anchor"}
    assert [r["agent"] for r in doc["agents"] if _home.is_anchor_row(r)] == ["connector-anchor"]


def test_either_mark_alone_is_enough(tmp_path, monkeypatch):
    """No daemon running means no fresh serve.json; a hand-written home may lack the row's mark."""
    only_cfg = _home_with(tmp_path / "a", monkeypatch, agents=["writer"], anchor="anc", row_mark=False)
    assert _home.anchor_names(only_cfg / ".aimeat", json.loads((only_cfg / ".aimeat" / "serve.json").read_text())) == {
        "anc"
    }
    only_row = _home_with(tmp_path / "b", monkeypatch, agents=["writer"], anchor="anc", cfg_mark=False)
    assert _home.anchor_names(only_row / ".aimeat", json.loads((only_row / ".aimeat" / "serve.json").read_text())) == {
        "anc"
    }


def test_a_home_without_an_anchor_has_none(tmp_path, monkeypatch):
    root = _home_with(tmp_path, monkeypatch, agents=["writer", "reader"], anchor=None)
    assert _home.anchor_names(root / ".aimeat", json.loads((root / ".aimeat" / "serve.json").read_text())) == set()
    assert _home.credential_count(root / ".aimeat") == 2


# ── doctor ────────────────────────────────────────────────────────────────────────────────────────
def test_doctor_does_not_call_the_anchor_a_ghost(tmp_path, monkeypatch):
    """Before: ERROR registry.serve.ghost on the anchor, with the fix `crewaimeat retire <anchor>`."""
    root = _home_with(tmp_path, monkeypatch, agents=["writer"], anchor="connector-anchor")
    inv = inventory.gather(root)
    assert set(inv.served) == {"writer"}
    assert set(inv.anchors) == {"connector-anchor"}
    report = run(root)
    assert not [f for f in report.findings if f.subject == "connector-anchor"], report.findings
    assert any("connector anchor connector-anchor" in n for n in report.notes)


def test_doctor_still_finds_a_real_ghost_beside_the_anchor(tmp_path, monkeypatch):
    root = _home_with(tmp_path, monkeypatch, agents=["writer"], anchor="connector-anchor")
    serve = root / ".aimeat" / "serve.json"
    doc = json.loads(serve.read_text(encoding="utf-8"))
    doc["agents"].append({"agent": "long-gone", "owner": "o", "transport": "tunnel"})
    serve.write_text(json.dumps(doc), encoding="utf-8")
    report = run(root)
    assert [f.subject for f in report.findings if f.rule == "registry.serve.ghost"] == ["long-gone"]


# ── the roster read ───────────────────────────────────────────────────────────────────────────────
def test_the_anchor_is_the_first_caller_for_its_owner(tmp_path, monkeypatch):
    """Only CALLER_TRIES candidates are asked; an anchor sorted fourth behind three agents without
    agent:read was never asked, and the roster went unread."""
    root = _home_with(tmp_path, monkeypatch, agents=["aa", "ab", "ac"], anchor="zz-anchor")
    doc = json.loads((root / ".aimeat" / "serve.json").read_text(encoding="utf-8"))
    callers = spawner._owner_callers(doc)
    assert callers["o"][0] == f"zz-anchor#o@{NODE}"
    assert callers["o"][1:] == [f"aa#o@{NODE}", f"ab#o@{NODE}", f"ac#o@{NODE}"]


def test_without_an_anchor_the_callers_are_as_before(tmp_path, monkeypatch):
    root = _home_with(tmp_path, monkeypatch, agents=["aa", "ab"], anchor=None)
    doc = json.loads((root / ".aimeat" / "serve.json").read_text(encoding="utf-8"))
    doc["agents"][0]["transport"] = spawner.REFUSED
    assert spawner._owner_callers(doc) == {"o": [f"ab#o@{NODE}"]}


def test_a_roster_read_reaches_the_anchor_behind_three_agents_that_are_refused(tmp_path, monkeypatch):
    """The read itself, with the daemon answering 403 for an agent and 200 for the anchor."""
    root = _home_with(tmp_path, monkeypatch, agents=["aa", "ab", "ac"], anchor="zz-anchor")
    doc = json.loads((root / ".aimeat" / "serve.json").read_text(encoding="utf-8"))
    asked: list[str] = []

    class Resp:
        def __init__(self, code):
            self.status_code = code

    def fake_get(url, params=None, headers=None, timeout=None):
        who = headers["X-Aimeat-Agent"]
        asked.append(who)
        return Resp(200 if who.startswith("zz-anchor#") else 403)

    import requests

    monkeypatch.setattr(requests, "get", fake_get)
    resp = spawner._ask_node_as(doc, spawner._owner_callers(doc)["o"], "/v1/agents")
    assert resp.status_code == 200
    assert asked == [f"zz-anchor#o@{NODE}"], "the anchor answers first, and no agent is asked in vain"


def test_the_node_not_listing_the_anchor_never_means_it_is_gone(tmp_path, monkeypatch):
    """The node leaves an anchor out of every agent list, so the question is not even asked."""
    _home_with(tmp_path, monkeypatch, agents=["writer"], anchor="connector-anchor")

    def no_call(*a, **k):  # pragma: no cover — reached only if the guard is gone
        raise AssertionError("the node was asked about the anchor")

    monkeypatch.setattr(spawner, "_ask_node_as", no_call)
    listed, why = spawner.node_still_lists("connector-anchor")
    assert listed is None
    assert "connector anchor" in why


# ── retire ────────────────────────────────────────────────────────────────────────────────────────
def test_retire_refuses_the_anchor_and_touches_nothing(tmp_path, monkeypatch):
    root = _home_with(tmp_path, monkeypatch, agents=["writer"], anchor="connector-anchor")
    before = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    for forget in (False, True):
        steps = retire.apply(root, "connector-anchor", purge_node=False, forget=forget)
        assert [s.done for s in steps] == [False]
        assert "connector anchor" in steps[0].detail
        plan = retire.plan(root, "connector-anchor", purge_node=False, forget=forget)
        assert len(plan) == 1 and "connector anchor" in plan[0].what
    after = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert before == after, "the anchor's key, config and serve.json row are all still there"
    assert (root / ".aimeat" / "keys" / "connector-anchor@o.key").exists()


def test_retire_still_retires_an_agent_beside_the_anchor(tmp_path, monkeypatch):
    root = _home_with(tmp_path, monkeypatch, agents=["writer"], anchor="connector-anchor")
    steps = retire.apply(root, "writer", purge_node=False)
    assert all(s.done for s in steps), [s for s in steps if not s.done]
    rows = json.loads((root / ".aimeat" / "serve.json").read_text(encoding="utf-8"))["agents"]
    assert [r["agent"] for r in rows] == ["connector-anchor"]
    assert (root / ".aimeat" / "keys" / "connector-anchor@o.key").exists()


# ── health ────────────────────────────────────────────────────────────────────────────────────────
def test_an_anchor_alone_is_not_a_crew(tmp_path, monkeypatch):
    """A sold place whose bootstrap wrote the anchor and not yet the first agent has no crew."""
    root = _home_with(tmp_path, monkeypatch, agents=[], anchor="connector-anchor")
    home = root / ".aimeat"
    assert _home.credential_count(home) == 0
    assert _home.credential_count(home, anchors=True) == 1
    code, line = health.check(sold=True, home=home)
    assert code == 1 and "no agent" in line


def _runs(home: Path, monkeypatch, *, spawner_runs: bool = True, connector_runs: bool = True) -> None:
    """Make `home` look as its two programs leave it; this test process plays the connector."""
    doc = json.loads((home / "serve.json").read_text(encoding="utf-8"))
    doc.update({"pid": os.getpid() if connector_runs else 4_000_000, "port": 40999})
    (home / "serve.json").write_text(json.dumps(doc), encoding="utf-8")
    if spawner_runs:
        (home / "spawn").mkdir(exist_ok=True)
        beat = {"updated": datetime.now(UTC).isoformat()}
        (home / "spawn" / ".spawner_status.json").write_text(json.dumps(beat), encoding="utf-8")
    monkeypatch.setattr(health, "_pid_alive", lambda pid: pid == os.getpid())
    monkeypatch.setattr(serve_guard, "is_foreign_pid", lambda pid: False)


@pytest.mark.parametrize("mark", [{"row_mark": False}, {"cfg_mark": False}, {}])
def test_a_rented_computer_with_its_anchor_only_is_healthy_when_both_programs_run(tmp_path, monkeypatch, mark):
    """The person has the computer and no agent yet: nothing is missing, and it must be able to take one."""
    home = _home_with(tmp_path, monkeypatch, agents=[], anchor="connector-anchor", **mark) / ".aimeat"
    _runs(home, monkeypatch)
    code, line = health.check(sold=False, home=home)
    assert code == 0 and line.startswith("ok: no agent yet"), line
    assert "connector-anchor" not in line and "@o" not in line, "the line names no identity"


@pytest.mark.parametrize(
    ("down", "said"),
    [({"connector_runs": False}, "serve daemon not alive"), ({"spawner_runs": False}, "no spawner heartbeat")],
)
def test_a_rented_computer_that_cannot_take_an_agent_is_unhealthy(tmp_path, monkeypatch, down, said):
    home = _home_with(tmp_path, monkeypatch, agents=[], anchor="connector-anchor") / ".aimeat"
    _runs(home, monkeypatch, **down)
    code, line = health.check(sold=False, home=home)
    assert code == 1 and said in line, line


def test_a_rented_computer_without_a_connector_file_is_unhealthy(tmp_path, monkeypatch):
    home = _home_with(tmp_path, monkeypatch, agents=[], anchor="connector-anchor") / ".aimeat"
    _runs(home, monkeypatch)
    (home / "serve.json").unlink()
    code, line = health.check(sold=False, home=home)
    assert code == 1 and "no serve.json" in line
