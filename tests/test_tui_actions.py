"""fleet TUI actions — the wrappers delegate to the right control functions and format results.
forge/serve_guard are monkeypatched (no processes spawned, no daemons touched)."""

from crewaimeat.tui import actions


# ── single crew ───────────────────────────────────────────────────────────────
def test_start_crew_says_the_spawner_runs_it():
    """There is no per-crew start since the per-process model went (2026-12-12)."""
    out = actions.start_crew("news-fetcher")
    assert "news-fetcher" in out and "spawner" in out


def test_stop_crew_delegates_to_forge_stop(monkeypatch):
    monkeypatch.setattr("crewaimeat.forge.stop_crew", lambda a: f"stopped {a}")
    assert actions.stop_crew("news-fetcher") == "stopped news-fetcher"


def test_restart_crew_ends_the_running_worker(monkeypatch):
    monkeypatch.setattr("crewaimeat.forge.restart", lambda a: f"restarted {a}")
    assert actions.restart_crew("news-fetcher") == "restarted news-fetcher"


def test_reauth_delegates_to_forge(monkeypatch):
    monkeypatch.setattr("crewaimeat.forge.reauth", lambda a: f"reauth {a}")
    assert actions.reauth_crew("postman") == "reauth postman"


# ── whole fleet ─────────────────────────────────────────────────────────────────
def test_start_fleet_runs_the_one_entrypoint(monkeypatch, tmp_path):
    """Fleet start is scripts/start_fleet (serve daemon + spawner + host), detached; under pytest the
    guard refuses, so the test lifts it and records the command instead of starting a fleet."""
    import subprocess

    started: list = []

    class _Proc:
        pid = 4242

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr("crewaimeat.forge._project_root", lambda: tmp_path)
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: started.append(cmd) or _Proc())
    s = actions.start_fleet()
    assert "pid 4242" in s and started and "start_fleet" in " ".join(started[0])


def test_start_fleet_refuses_under_pytest():
    assert "pytest" in actions.start_fleet()


def test_restart_fleet_stops_then_starts(monkeypatch):
    monkeypatch.setattr(actions, "stop_fleet", lambda: "STOPPED")
    monkeypatch.setattr(actions, "start_fleet", lambda: "STARTED")
    assert actions.restart_fleet() == "STOPPED  |  STARTED"


def test_reap_formats_reaped(monkeypatch):
    monkeypatch.setattr(
        "crewaimeat.serve_guard.ensure_single_serve",
        lambda: {"pid": 1, "port": 2, "agents": [{}, {}], "_reaped_duplicates": 1},
    )
    s = actions.reap_serve_daemons()
    assert "pid 1 port 2" in s and "2 agents" in s and "reaped 1 duplicate" in s
