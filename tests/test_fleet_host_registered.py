"""The fleet host starts the crews whose agent is registered on this computer, and no others.

Found by following the README on a fresh computer: `./scripts/start_fleet.sh` started all 41 crews of
the clone in the host, each printing "waiting for approval: no token yet", for a person who had
registered one agent. A crew whose agent holds no credential in the connector home is left out with
one line, and started once its credential appears, so "the crew continues on its own once approved"
still holds. A home where every agent is registered starts exactly what it did before.

No node, no crewai: `_supervise` is stubbed, the node roster is empty, and the connector home is a
temporary folder.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from crewaimeat import fleet_host

CREW = """AGENT_NAME = "{name}"


def build_domain(ctx):
    return [], []


def run():
    pass
"""


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """Three crews in `crews/`, an empty connector home, and a host that runs nothing for real."""
    crews = tmp_path / "crews"
    crews.mkdir()
    for name in ("alpha", "beta", "gamma"):
        (crews / f"{name}_crew.py").write_text(CREW.format(name=name), encoding="utf-8")
    home = tmp_path / ".aimeat"
    (home / "keys").mkdir(parents=True)
    (home / "tokens").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIMEAT_HOME", str(home))
    monkeypatch.delenv("AIMEAT_RUN_MODES", raising=False)
    monkeypatch.setattr(fleet_host, "_spawn_mode_files", lambda: set())
    monkeypatch.setattr(fleet_host, "_node_resident_agents", lambda: [])
    monkeypatch.setattr(fleet_host, "_report_health", lambda: None)
    monkeypatch.setattr(fleet_host, "_prepare_runtime", lambda: None)
    monkeypatch.setattr(fleet_host, "_STAGGER_S", 0.0)
    monkeypatch.setattr(fleet_host, "_ROSTER_INTERVAL_S", 0.0)
    monkeypatch.setattr("crewaimeat.log_timestamps.install", lambda: None)
    started: list[str] = []
    monkeypatch.setattr(fleet_host, "_supervise", lambda path, agent, stop: started.append(agent))
    return {"home": home, "started": started}


def _register(home: Path, name: str, kind: str = "keys") -> None:
    suffix = ".key" if kind == "keys" else ".token"
    (home / kind / f"{name}@alice{suffix}").write_text("x", encoding="utf-8")


def _stop_after(monkeypatch, loops: int, before_each=None):
    """End the host's main loop after `loops` passes (its idle sleep is 2 s; the stagger is 0)."""
    passes = {"n": 0}

    def _sleep(seconds):
        if seconds != 2.0:
            return
        passes["n"] += 1
        if before_each is not None:
            before_each(passes["n"])
        if passes["n"] >= loops:
            raise KeyboardInterrupt

    monkeypatch.setattr(fleet_host.time, "sleep", _sleep)


def test_a_home_where_every_agent_is_registered_starts_every_crew_as_before(fleet, monkeypatch, capsys):
    for name in ("alpha", "beta"):
        _register(fleet["home"], name)
    _register(fleet["home"], "gamma", kind="tokens")  # a v1 token counts as much as a v2 key
    _stop_after(monkeypatch, 1)

    assert fleet_host.run_host() == 0
    assert sorted(fleet["started"]) == ["alpha", "beta", "gamma"]
    assert "not starting" not in capsys.readouterr().err


def test_only_the_registered_crew_starts_and_one_line_names_the_rest(fleet, monkeypatch, capsys):
    _register(fleet["home"], "beta")
    _stop_after(monkeypatch, 1)

    fleet_host.run_host()

    assert fleet["started"] == ["beta"]
    lines = [ln for ln in capsys.readouterr().err.splitlines() if "not starting" in ln]
    assert len(lines) == 1
    assert "alpha" in lines[0] and "gamma" in lines[0] and "beta" not in lines[0]
    assert "npx aimeat@latest connect" in lines[0], "the line says how to register one"


def test_a_crew_registered_while_the_host_runs_is_started(fleet, monkeypatch):
    """The README's promise: the crew continues on its own once approved, with no restart."""
    _register(fleet["home"], "beta")
    _stop_after(monkeypatch, 3, before_each=lambda n: _register(fleet["home"], "alpha") if n == 1 else None)

    fleet_host.run_host()

    assert fleet["started"] == ["beta", "alpha"]


def test_a_host_with_nothing_registered_stays_to_start_one(fleet, monkeypatch):
    _stop_after(monkeypatch, 2, before_each=lambda n: _register(fleet["home"], "gamma") if n == 1 else None)

    fleet_host.run_host()

    assert fleet["started"] == ["gamma"]


def test_a_crew_named_with_agents_is_started_registered_or_not(fleet, monkeypatch):
    """`--agents a,b` means exactly a and b, as it always has."""
    _stop_after(monkeypatch, 1)
    fleet_host.run_host(["alpha"])
    assert fleet["started"] == ["alpha"]


def test_another_owners_credential_does_not_count_for_this_identity(fleet):
    from crewaimeat.agent_files import has_credential

    _register(fleet["home"], "alpha")
    assert has_credential("alpha") is True
    assert has_credential("alpha#alice@node-1") is True
    assert has_credential("alpha#bob@node-1") is False
    assert has_credential("alph") is False, "a name is matched whole, never by prefix"
