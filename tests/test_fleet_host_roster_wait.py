"""At its start the fleet host tells "the roster could not be read" from "there are no spawn agents".

Measured 2026-12-23: the host asked for the roster a second after the serve daemon started, got HTTP
502 TUNNEL_DISPATCH_ERROR, took that for an empty roster and ran every spawn agent as a thread. The
spawner parked the same agents 30 s later, and from then on each wake started a worker that stood
down on the lock the host held.

No node and no waiting: the daemon's answers are doubles, and the host's clock is a counter.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

NODE = "n1"
CREW = 'AGENT_NAME = "{name}"\n\n\ndef build_domain(ctx):\n    return [], []\n\n\ndef run():\n    pass\n'


class _Resp:
    def __init__(self, status: int, body: dict):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


BAD_GATEWAY = _Resp(502, {"ok": False, "error": {"code": "TUNNEL_DISPATCH_ERROR"}})


def _lists(*names: str, owner: str = "alice") -> _Resp:
    rows = [{"name": n, "gaii": f"{n}#{owner}@{NODE}", "run_mode": "spawn"} for n in names]
    return _Resp(200, {"ok": True, "data": {"agents": rows}})


@pytest.fixture
def start(tmp_path, monkeypatch):
    """A checkout with the crews `alpha` and `beta`. `start(answer)` selects the crews the host would
    run, where `answer(owner, seconds since start)` is what the node says to each roster read."""
    import requests

    from crewaimeat import agent_manifest, fleet_host, spawn_state

    (tmp_path / "crews").mkdir()
    for name in ("alpha", "beta"):
        (tmp_path / "crews" / f"{name}_crew.py").write_text(CREW.format(name=name), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / ".aimeat"))
    agent_manifest.all_manifests(tmp_path, refresh=True)
    clock = SimpleNamespace(now=0.0, sleeps=0)

    def _sleep(seconds):
        clock.now += seconds
        clock.sleeps += 1

    monkeypatch.setattr(fleet_host, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=_sleep))

    def _start(answer, *, owners=("alice",), refused=(), daemon=True):
        if daemon:
            agents = [
                {"agent": "bot", "gaii": f"bot#{o}@{NODE}", "owner": o}
                | ({"transport": "auth_failed"} if o in refused else {})
                for o in owners
            ]
            spawn_state.write_json(spawn_state.aimeat_home() / "serve.json", {"port": 1, "agents": agents})

        def _get(url, **kw):
            owner = kw["headers"]["X-Aimeat-Agent"].split("#", 1)[1].split("@", 1)[0]
            return answer(owner, clock.now)

        monkeypatch.setattr(requests, "get", _get)
        return [p.stem for p in fleet_host._select_crews(None)]

    return SimpleNamespace(run=_start, clock=clock, host=fleet_host)


def test_a_first_502_leaves_the_spawn_agents_to_the_spawner(start, capsys):
    crews = start.run(lambda _owner, now: BAD_GATEWAY if now < 10 else _lists("alpha"))
    assert crews == ["beta_crew"], "alpha is the spawner's, and beta is still this host's"
    err = capsys.readouterr().err
    assert err.count("waiting for the node") == 1, "one line, however many times it asks"
    assert "HTTP 502 TUNNEL_DISPATCH_ERROR" in err, "the line says what is awaited and why"
    assert "spawn roster read after 12 s" in err
    assert "NOT READ" not in err


def test_a_node_that_never_answers_leaves_every_crew_a_thread_after_a_bounded_wait(start, capsys):
    assert start.run(lambda *_: BAD_GATEWAY) == ["alpha_crew", "beta_crew"]
    assert start.clock.now == start.host._ROSTER_WAIT_S
    err = capsys.readouterr().err
    assert err.count("waiting for the node") == 1
    assert err.count("spawn roster NOT READ") == 1


def test_an_empty_roster_that_was_read_waits_for_nothing(start, capsys):
    assert start.run(lambda *_: _lists()) == ["alpha_crew", "beta_crew"]
    assert start.clock.sleeps == 0
    assert "roster" not in capsys.readouterr().err


def test_the_owner_that_answered_is_followed_when_another_never_does(start):
    crews = start.run(
        lambda owner, _now: _lists("alpha") if owner == "alice" else BAD_GATEWAY,
        owners=("alice", "bob"),
    )
    assert crews == ["beta_crew"], "bob's silence does not put alice's spawn agent in a thread"
    assert start.clock.now == start.host._ROSTER_WAIT_S


def test_no_wait_where_asking_again_cannot_help(start):
    """A home with no serve daemon, and an owner whose every credential here the node has refused."""
    assert start.run(lambda *_: pytest.fail("nobody to ask"), daemon=False) == ["alpha_crew", "beta_crew"]
    crews = start.run(lambda *_: _lists("alpha"), owners=("alice", "bob"), refused=("bob",))
    assert crews == ["beta_crew"]
    assert start.clock.sleeps == 0
