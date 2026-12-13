"""The spawned run mode: declaration, policy, and the guards that make duplicates impossible.

Deterministic — no node, no LLM, no real process, no socket. The Spawner takes `spawn_fn` and
`wake_fn` injection seams for exactly this reason (same shape as FleetApp's `snapshot_fn`), so the
policy can be driven step by step instead of raced against wall-clock.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest


# --------------------------------------------------------------------------- #
# Test doubles
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _own_home(tmp_path, monkeypatch):
    """EVERY test in this module gets its own AIMEAT_HOME.

    `spawn_state.pid_file()` resolves under AIMEAT_HOME, so a test that drives the spawner without
    setting it writes into whatever home the developer's machine is using. Found on 2026-09-04 in the
    live connector home: `spawn/running/b.pid` and `c.pid`, pids 9001 and 9002 — this module's own
    FakeProc numbers, left where a real orphan sweep would later read them as real workers. Eight
    tests could do it, so the isolation belongs to the module rather than to each of them.
    """
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "spawner-test-home"))


class FakeProc:
    """A Popen-like the spawner can poll. Mirrors the real signature it depends on."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self._code: int | None = None
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self._code

    def finish(self, code: int = 0) -> None:
        self._code = code

    def terminate(self) -> None:
        self.terminated = True
        self._code = -15

    def kill(self) -> None:
        self.killed = True
        self._code = -9

    def wait(self, timeout: float | None = None) -> int:
        return self._code if self._code is not None else 0


def make_spawner(agents, **kw):
    from crewaimeat.spawner import Spawner

    spawned: list[tuple[str, str, FakeProc]] = []

    def spawn_fn(agent: str, run_id: str) -> FakeProc:
        proc = FakeProc(9000 + len(spawned))
        spawned.append((agent, run_id, proc))
        return proc

    kw.setdefault("debounce_s", 0.0)
    sp = Spawner(agents=list(agents), root=Path.cwd(), spawn_fn=spawn_fn, wake_fn=lambda *_: False, **kw)
    return sp, spawned


# --------------------------------------------------------------------------- #
# Declaration (phase 0): nothing about the existing fleet may change
# --------------------------------------------------------------------------- #
def _repo(tmp_path: Path, body: str, name: str = "demo_crew.py") -> Path:
    crews = tmp_path / "crews"
    crews.mkdir(parents=True, exist_ok=True)
    (crews / name).write_text(body, encoding="utf-8")
    return tmp_path


def test_undeclared_run_mode_is_resident(tmp_path):
    """The backward-compatibility promise, asserted rather than hoped for."""
    from crewaimeat import agent_manifest as am

    root = _repo(tmp_path, 'AGENT_NAME = "plain"\n\ndef build_domain(ctx):\n    ...\n\ndef run():\n    ...\n')
    man = am.manifest_for("plain", root)
    assert man.run_mode is None
    assert man.effective_run_mode == am.RUN_RESIDENT


def test_declared_spawn_mode_is_read_statically(tmp_path):
    from crewaimeat import agent_manifest as am

    root = _repo(
        tmp_path,
        'AGENT_NAME = "sp"\nRUN_MODE = "spawn"\nMAX_CONCURRENT = 1\n'
        "\ndef build_domain(ctx):\n    ...\n\ndef run():\n    ...\n",
    )
    man = am.manifest_for("sp", root)
    assert man.effective_run_mode == am.RUN_SPAWN
    assert man.single_flight is True


def test_typo_in_run_mode_falls_back_to_resident_not_to_a_guess(tmp_path):
    """A typo must not silently relocate an agent to a different runtime; doctor makes it loud."""
    from crewaimeat import agent_manifest as am

    root = _repo(
        tmp_path,
        'AGENT_NAME = "t"\nRUN_MODE = "sapwn"\n\ndef build_domain(ctx):\n    ...\n\ndef run():\n    ...\n',
    )
    assert am.manifest_for("t", root).effective_run_mode == am.RUN_RESIDENT


def test_crew_def_validator_rejects_bad_run_mode_and_concurrency():
    from crewaimeat.crew_def import validate_crew_doc

    base = {
        "agent_name": "x",
        "agents": [{"role": "r", "goal": "g", "backstory": "b"}],
        "tasks": [{"id": "t", "description": "{{ctx.prompt}}", "expected_output": "o", "agent": "r"}],
    }
    assert validate_crew_doc({**base, "run_mode": "spawn", "max_concurrent": 2}) == []
    assert any("run_mode" in e for e in validate_crew_doc({**base, "run_mode": "sapwn"}))
    assert any("max_concurrent" in e for e in validate_crew_doc({**base, "max_concurrent": 0}))
    # bool is an int in Python — True must not read as 1 and hide a typo
    assert any("max_concurrent" in e for e in validate_crew_doc({**base, "max_concurrent": True}))


def test_select_agents_only_picks_spawn_mode(tmp_path, monkeypatch):
    # Own AIMEAT_HOME, or the roster reads the developer's REAL serve.json and answers about their
    # live daemon instead of this fixture — which is how this test started failing for a reason that
    # had nothing to do with what it checks.
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "home"))
    from crewaimeat.spawner import select_agents

    root = _repo(
        tmp_path, 'AGENT_NAME = "cont"\n\ndef build_domain(ctx):\n    ...\n\ndef run():\n    ...\n', "a_crew.py"
    )
    _repo(
        tmp_path,
        'AGENT_NAME = "spawny"\nRUN_MODE = "spawn"\n\ndef build_domain(ctx):\n    ...\n\ndef run():\n    ...\n',
        "b_crew.py",
    )
    # THE NODE'S ROSTER IS THE SET. A crew file's RUN_MODE is a request; without the node agreeing,
    # nobody is served and the fleet host keeps every crew — the safe direction, and it is said aloud.
    assert select_agents(root) == []

    monkeypatch.setattr("crewaimeat.spawner.read_node_roster", lambda: (["spawny"], [], set()))
    monkeypatch.setattr("crewaimeat.spawner.daemon_identities", lambda: {"spawny": "tunnel"})
    assert select_agents(root) == ["spawny"]
    # asking for a continuous agent is refused, not silently served
    assert select_agents(root, ["cont"]) == []


# --------------------------------------------------------------------------- #
# Single-flight — the property the whole design rests on
# --------------------------------------------------------------------------- #
def test_wake_while_running_never_starts_a_second_process():
    sp, spawned = make_spawner(["a"])
    sp.on_wake("a")
    assert len(spawned) == 1
    for _ in range(5):
        sp.on_wake("a")
    assert len(spawned) == 1, "single-flight violated: a second worker for the same agent"
    assert sp.state["a"].dirty is True


def test_dirty_wake_is_re_run_after_the_worker_exits_not_dropped():
    sp, spawned = make_spawner(["a"])
    sp.on_wake("a")
    sp.on_wake("a")  # arrives mid-run
    spawned[0][2].finish(0)
    sp.reap()
    assert len(spawned) == 2, "the queued wake was dropped instead of re-run"
    assert sp.state["a"].dirty is False


def test_debounce_coalesces_a_burst_into_one_run():
    sp, spawned = make_spawner(["a"], debounce_s=60.0)
    sp.on_wake("a")
    spawned[0][2].finish(0)
    sp.reap()
    sp.on_wake("a")  # inside the debounce window -> coalesced
    assert len(spawned) == 1


def test_the_second_wake_of_the_burst_that_started_a_worker_buys_no_second_process():
    """MEASURED on the live fleet 2026-10-11, twice. Starting a stopped agent that had one task gave
    two wake signals in the same second. The first started the worker; the second found it busy,
    was queued as a re-run, and a second worker started when the task was already done, found
    nothing and exited after 8 s. The debounce existed for exactly this and never applied: it only
    looked at wakes for an agent with no worker."""
    sp, spawned = make_spawner(["a"], debounce_s=60.0)
    sp.on_wake("a")
    sp.on_wake("a")  # the same burst: the worker has not read anything yet
    assert len(spawned) == 1 and sp.state["a"].dirty is False
    spawned[0][2].finish(0)
    sp.reap()
    assert len(spawned) == 1, "one start, one worker"


def test_a_wake_that_arrives_later_in_a_run_is_still_re_run_and_never_dropped(monkeypatch):
    """Past the window the worker may already have listed its work, so what arrives now may be work
    it has not seen. That wake keeps its re-run: the invariant is that nothing is dropped."""
    sp, spawned = make_spawner(["a"], debounce_s=2.0)
    sp.on_wake("a")
    sp.state["a"].started_at -= 5.0  # the worker has been running for five seconds
    sp.on_wake("a")
    assert sp.state["a"].dirty is True
    spawned[0][2].finish(0)
    sp.reap()
    assert len(spawned) == 2


# --------------------------------------------------------------------------- #
# The worker cap and the queue: nothing is silently dropped
# --------------------------------------------------------------------------- #
def test_cap_queues_instead_of_dropping():
    sp, spawned = make_spawner(["a", "b", "c"], max_workers=2)
    sp.on_wake("a")
    sp.on_wake("b")
    sp.on_wake("c")
    assert len(spawned) == 2 and sp._queue == ["c"]
    spawned[0][2].finish(0)
    sp.reap()
    assert [s[0] for s in spawned] == ["a", "b", "c"]
    assert sp._queue == []


def test_queue_is_fifo():
    sp, spawned = make_spawner(["a", "b", "c"], max_workers=1)
    sp.on_wake("a")
    sp.on_wake("b")
    sp.on_wake("c")
    assert sp._queue == ["b", "c"]
    spawned[0][2].finish(0)
    sp.reap()
    assert spawned[-1][0] == "b"


# --------------------------------------------------------------------------- #
# Endings: timeout, auth failure, orphans
# --------------------------------------------------------------------------- #
def test_overdue_worker_is_terminated():
    sp, spawned = make_spawner(["a"], run_timeout_s=30)
    sp.on_wake("a")
    proc = spawned[0][2]
    # Age the run past its deadline rather than racing a 0s timeout: time.monotonic() has ~15 ms
    # granularity on Windows, so "started and checked in the same tick" gives elapsed == 0.0 exactly.
    sp.state["a"].started_at -= 31
    sp.reap()
    assert proc.terminated is True
    assert sp.state["a"].last_exit is not None  # the overdue run was settled, its slot released
    assert len(spawned) == 2  # ...and handed straight to the one retry a reaped run gets


# --------------------------------------------------------------------------- #
# A crew's own run limit (RUN_TIMEOUT_S)
# --------------------------------------------------------------------------- #
_LONG = """AGENT_NAME = "long"
RUN_MODE = "spawn"
RUN_TIMEOUT_S = {limit}

def build_domain(ctx):
    ...

def run():
    ...
"""


def _aged(tmp_path, limit, age, agent="long"):
    """A spawner whose default is 30 s, serving a crew that declares `limit`, with one run `age` s old."""
    sp, spawned = make_spawner([agent], run_timeout_s=30)
    sp.root = _repo(tmp_path, _LONG.format(limit=limit), "long_crew.py")
    sp.on_wake(agent)
    sp.state[agent].started_at -= age
    sp.reap()
    return sp, spawned


def test_a_crew_states_its_own_run_limit(tmp_path):
    """One number for every agent was wrong: the hour is for a model stuck in a loop, and a recorder's
    run is as long as the programme. The default stays; a crew that needs longer says so."""
    sp, spawned = _aged(tmp_path, 7200, age=3601)
    assert spawned[0][2].terminated is False, "past the spawner's default, inside the crew's own limit"
    assert sp.run_timeout_for("long") == 7200.0 and sp.run_timeout_for("someone-else") == 30.0
    sp.state["long"].started_at -= 3600
    sp.reap()
    assert spawned[0][2].terminated is True, "its own limit is still a limit"


def test_a_crew_may_declare_no_limit_at_all(tmp_path):
    sp, spawned = _aged(tmp_path, 0, age=10**7)
    assert sp.run_timeout_for("long") is None
    assert spawned[0][2].terminated is False and len(spawned) == 1


def test_the_limit_is_found_when_the_spawner_holds_the_agent_as_a_gaii(tmp_path):
    sp, spawned = _aged(tmp_path, 0, age=10**7, agent="long#happydude500001@a-node")
    assert spawned[0][2].terminated is False


@pytest.mark.parametrize("bad", ["-5", '"two hours"', "True", "1.5"])
def test_a_limit_that_is_not_one_keeps_the_default_and_the_doctor_says_so(tmp_path, bad):
    """A typo must not take the guard off an agent."""
    sp, spawned = _aged(tmp_path, bad, age=31)
    assert sp.run_timeout_for("long") == 30.0 and spawned[0][2].terminated is True
    assert "runtimeout.invalid" in _doctor_rules(tmp_path)


def test_a_valid_limit_is_not_a_doctor_finding(tmp_path):
    _repo(tmp_path, _LONG.format(limit=0), "long_crew.py")
    assert "runtimeout.invalid" not in _doctor_rules(tmp_path)


def test_the_worker_is_told_the_limit_it_runs_under(tmp_path):
    """Work that knows its own length can then refuse a job it would be ended in the middle of. The
    spawner's default may come from --run-timeout, which no environment variable of its own shows."""
    sp, _ = make_spawner(["long", "plain"], run_timeout_s=900)
    sp.root = _repo(tmp_path, _LONG.format(limit=0), "long_crew.py")
    assert sp._worker_env("long", "r1")["AIMEAT_SPAWN_RUN_TIMEOUT_S"] == "0"
    assert sp._worker_env("plain", "r2")["AIMEAT_SPAWN_RUN_TIMEOUT_S"] == "900"
    assert sp._worker_env("plain", "r2")["AIMEAT_SPAWN_RUN_ID"] == "r2"


def test_a_worker_finds_the_crew_file_when_handed_a_gaii(tmp_path, monkeypatch):
    """The spawner hands GAIIs; a crew file declares a bare name. They must still meet.

    Measured 2026-09-03 on the first spawn-mode agent that actually had a Python crew: comparing the
    whole strings never matched, so run_once decided there was no crew file, fell through to the
    node-backed path, and reported that the agent had no definition published — naming a real defect
    that was not the one in front of it. Every agent before it was node-backed, so nothing had
    exercised the comparison.
    """
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "home"))
    from crewaimeat.run_once import _find_crew

    src = "\n".join(
        [
            'AGENT_NAME = "web-researcher"',
            'RUN_MODE = "spawn"',
            "",
            "def build_domain(ctx):",
            "    ...",
            "",
            "def run():",
            "    ...",
            "",
        ]
    )
    root = _repo(tmp_path, src, "web_researcher_crew.py")
    assert _find_crew("web-researcher#happydude500001@a-node", root).path.name == "web_researcher_crew.py"
    assert _find_crew("web-researcher", root).path.name == "web_researcher_crew.py"
    assert _find_crew("someone-else", root) is None


def test_a_reaped_run_is_retried_once_then_left_for_a_person():
    """A killed worker's task stays ACTIVE, and the push that would start one already happened.

    Live 2026-09-02: a worker was reaped at the hour mark and its task sat active with nothing left
    to trigger it. One retry covers the transient case; a second timeout is not transient, and
    re-spawning an hour at a time forever is how a stuck agent becomes a bill.
    """
    sp, spawned = make_spawner(["a"], run_timeout_s=30)
    sp.on_wake("a")
    sp.state["a"].started_at -= 31
    sp.reap()
    assert len(spawned) == 2  # reaped, then re-run once

    spawned[1][2].terminated = True  # the retry times out too
    sp.state["a"].started_at -= 31
    sp.reap()
    assert len(spawned) == 2  # ...and THAT one is left alone
    assert sp.state["a"].dirty is False


def test_a_wake_during_the_re_run_buys_no_third_run():
    """The ONE re-run held only while nothing woke the agent during it. Organisation node, 4.-7.12.2026:
    a coordinator's every run was killed at the hour, a wake arrived during the re-run, and the second
    kill kept the `dirty` that wake had set, so a third run started, and a fourth: one status-report
    task was given 76 times. A killed run's own decision is the only re-run it gets."""
    sp, spawned = make_spawner(["a"], run_timeout_s=30)
    sp.on_wake("a")
    sp.state["a"].started_at -= 31
    sp.reap()
    assert len(spawned) == 2  # killed, then the one re-run

    sp.on_wake("a")  # a wake while the re-run works
    assert sp.state["a"].dirty is True
    sp.state["a"].started_at -= 31
    sp.reap()
    assert len(spawned) == 2, "the re-run was killed too; the wake during it must not start a third"
    assert sp.state["a"].dirty is False


def test_a_wake_during_a_killed_first_run_still_gives_only_one_re_run():
    sp, spawned = make_spawner(["a"], run_timeout_s=30)
    sp.on_wake("a")
    sp.on_wake("a")  # mid-run
    sp.state["a"].started_at -= 31
    sp.reap()
    assert len(spawned) == 2
    assert sp.state["a"].dirty is False


# --------------------------------------------------------------------------- #
# An agent the owner stopped on the node starts nothing here
# --------------------------------------------------------------------------- #
def test_a_wake_for_a_stopped_agent_starts_no_worker(monkeypatch):
    monkeypatch.setattr("crewaimeat.spawner.STOPPED_ON_NODE", {"a"})
    sp, spawned = make_spawner(["a"])
    sp.on_wake("a")
    assert spawned == []
    assert sp.state["a"].dirty is False


def test_a_wake_that_came_during_the_run_is_not_run_once_the_owner_stopped_the_agent(monkeypatch):
    """Organisation node 2026-12-12: the owner stopped an agent at 08:50 UTC, and at 09:05 the spawner
    still ran a wake it had held from before the stop, because the end of a run looked only at
    `dirty`. The stop is the owner's word and outranks a wake the spawner was holding."""
    stopped: set[str] = set()
    monkeypatch.setattr("crewaimeat.spawner.STOPPED_ON_NODE", stopped)
    sp, spawned = make_spawner(["a"])
    sp.on_wake("a")
    sp.state["a"].started_at -= 5.0
    sp.on_wake("a")  # held as dirty behind the run
    stopped.add("a")  # the owner stops it; the next roster read says so
    spawned[0][2].finish(0)
    sp.reap()
    assert len(spawned) == 1
    assert sp.state["a"].dirty is False


def test_a_killed_run_of_a_stopped_agent_gets_no_re_run(monkeypatch):
    stopped: set[str] = set()
    monkeypatch.setattr("crewaimeat.spawner.STOPPED_ON_NODE", stopped)
    sp, spawned = make_spawner(["a"], run_timeout_s=30)
    sp.on_wake("a")
    stopped.add("a")
    sp.state["a"].started_at -= 31
    sp.reap()
    assert len(spawned) == 1


def test_a_stopped_agent_waiting_for_a_worker_slot_is_not_started(monkeypatch):
    stopped: set[str] = set()
    monkeypatch.setattr("crewaimeat.spawner.STOPPED_ON_NODE", stopped)
    sp, spawned = make_spawner(["a", "b"], max_workers=1)
    sp.on_wake("a")
    sp.on_wake("b")
    assert sp._queue == ["b"]
    stopped.add("b")
    spawned[0][2].finish(0)
    sp.reap()
    assert [s[0] for s in spawned] == ["a"]
    assert sp._queue == []
    assert sp.state["b"].queued_since == 0.0


def test_a_started_agent_is_woken_again(monkeypatch):
    """Not a dead end: when the owner starts it again, the node's next push starts a worker."""
    stopped = {"a"}
    monkeypatch.setattr("crewaimeat.spawner.STOPPED_ON_NODE", stopped)
    sp, spawned = make_spawner(["a"])
    sp.on_wake("a")
    stopped.discard("a")
    sp.on_wake("a")
    assert len(spawned) == 1


def test_auth_failure_exit_2_does_not_respawn():
    """Exit 2 is the daemon's 'token rejected'. Re-running would hot-loop against a dead token."""
    sp, spawned = make_spawner(["a"])
    sp.on_wake("a")
    sp.on_wake("a")  # would normally re-run via dirty
    spawned[0][2].finish(2)
    sp.reap()
    assert len(spawned) == 1
    assert sp.state["a"].dirty is False


def test_a_refused_run_exit_3_does_not_respawn_into_the_same_refusal():
    """Exit 3 is run_once's 'the node refused calls of this run'. A wake that came in while it ran would
    re-spawn it straight into the same refusal, paid for every time, until the owner gives the
    permission -- which is the owner's to give, not the runtime's to wait out."""
    sp, spawned = make_spawner(["a"])
    sp.on_wake("a")
    sp.on_wake("a")  # would normally re-run via dirty
    spawned[0][2].finish(3)
    sp.reap()
    assert len(spawned) == 1
    assert sp.state["a"].dirty is False


def test_after_a_refused_run_a_new_wake_still_starts_a_worker():
    """Not a dead end: once the owner gives the permission, the next real wake brings the agent back."""
    sp, spawned = make_spawner(["a"])
    sp.on_wake("a")
    spawned[0][2].finish(3)
    sp.reap()
    sp.on_wake("a")
    assert len(spawned) == 2


def test_orphan_sweep_leaves_workers_of_a_live_manager_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path))
    from crewaimeat import spawn_state
    from crewaimeat.spawner import Spawner

    killed: list[int] = []
    monkeypatch.setattr("crewaimeat.spawner._terminate_pid", lambda pid: killed.append(pid))
    # alive worker whose manager is also alive -> not ours to touch
    monkeypatch.setattr(spawn_state, "pid_alive", lambda pid: pid in (111, 222))
    spawn_state.write_json(spawn_state.pid_file("mine"), {"pid": 111, "manager_pid": 222})
    sp = Spawner(agents=["mine"], root=tmp_path, spawn_fn=lambda *_: None, wake_fn=lambda *_: False)
    assert sp.sweep_orphans() == []
    assert killed == []


def test_orphan_sweep_kills_a_worker_whose_manager_is_gone(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path))
    from crewaimeat import spawn_state
    from crewaimeat.spawner import Spawner

    killed: list[int] = []
    monkeypatch.setattr("crewaimeat.spawner._terminate_pid", lambda pid: killed.append(pid))
    monkeypatch.setattr(spawn_state, "pid_alive", lambda pid: pid == 111)  # worker alive, manager dead
    spawn_state.write_json(spawn_state.pid_file("orph"), {"pid": 111, "manager_pid": 999})
    sp = Spawner(agents=["orph"], root=tmp_path, spawn_fn=lambda *_: None, wake_fn=lambda *_: False)
    assert sp.sweep_orphans() == ["orph:111"]
    assert killed == [111]
    assert not spawn_state.pid_file("orph").exists()


# --------------------------------------------------------------------------- #
# The no-real-processes rule (this file's own backstop)
# --------------------------------------------------------------------------- #
def test_spawner_refuses_to_start_a_real_process_under_pytest():
    from crewaimeat.spawner import Spawner

    sp = Spawner(agents=["a"], root=Path.cwd(), wake_fn=lambda *_: False)
    with pytest.raises(RuntimeError, match="pytest"):
        sp._spawn("a", "run-1")


# --------------------------------------------------------------------------- #
# Audit + measurement
# --------------------------------------------------------------------------- #
def test_audit_record_merges_both_writers(tmp_path, monkeypatch):
    """The worker writes what only it knows (peak memory); the spawner writes the rest."""
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path))
    from crewaimeat import spawn_state

    spawn_state.merge_audit("a", "r1", {"trigger": "wake", "pid": 7})
    spawn_state.merge_audit("a", "r1", {"peak_rss_mb": 225.0})
    spawn_state.merge_audit("a", "r1", {"exit_code": 0, "killed": False})
    doc = spawn_state.read_json(spawn_state.audit_file("a", "r1"))
    assert doc == {
        "agent": "a",
        "run_id": "r1",
        "trigger": "wake",
        "pid": 7,
        "peak_rss_mb": 225.0,
        "exit_code": 0,
        "killed": False,
    }


def test_peak_rss_is_actually_measured():
    """A measurement that silently returns None would make every audit record a lie of omission."""
    from crewaimeat.spawn_state import peak_rss_mb

    val = peak_rss_mb()
    assert val is not None and val > 1.0


def test_spawn_paths_hang_off_aimeat_home_not_cwd(tmp_path, monkeypatch):
    """The state must follow the connector home — that is what keeps two users' agents apart."""
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "tenant-a"))
    from crewaimeat import spawn_state

    assert str(spawn_state.pid_file("x")).startswith(str(tmp_path / "tenant-a"))
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "tenant-b"))
    assert str(spawn_state.pid_file("x")).startswith(str(tmp_path / "tenant-b"))


# --------------------------------------------------------------------------- #
# doctor invariants — each one catches a failure that is SILENT in production
# --------------------------------------------------------------------------- #
def _doctor_rules(root: Path) -> set[str]:
    from crewaimeat.doctor.cli import run

    return {f.rule for f in run(root).findings}


def _spawn_repo(tmp_path: Path, extra: str = "", cfg: str | None = None) -> Path:
    crews = tmp_path / "crews"
    crews.mkdir(parents=True, exist_ok=True)
    (crews / "sp_crew.py").write_text(
        'AGENT_NAME = "sp"\nRUN_MODE = "spawn"\nMAX_CONCURRENT = 1\n'
        + extra
        + "\ndef build_domain(ctx):\n    ...\n\ndef run():\n    ...\n",
        encoding="utf-8",
    )
    aim = tmp_path / ".aimeat"
    (aim).mkdir(exist_ok=True)
    (aim / "serve.json").write_text('{"agents":[{"agent":"sp","owner":"o"}]}', encoding="utf-8")
    if cfg is not None:
        d = aim / "agents" / "sp"
        d.mkdir(parents=True, exist_ok=True)
        (d / "config.yaml").write_text(cfg, encoding="utf-8")
    return tmp_path


def test_doctor_flags_an_unknown_run_mode(tmp_path):
    crews = tmp_path / "crews"
    crews.mkdir(parents=True)
    (crews / "t_crew.py").write_text(
        'AGENT_NAME = "t"\nRUN_MODE = "sapwn"\n\ndef build_domain(ctx):\n    ...\n\ndef run():\n    ...\n',
        encoding="utf-8",
    )
    assert "runmode.unknown" in _doctor_rules(tmp_path)


def test_doctor_flags_spawn_plus_a_custom_invoke_handler(tmp_path):
    """The spawner holds the invoke poll and answers crew.validate/try in its own worker, so a crew's
    OWN on_invoke handler would never run — silently. That is the trap worth a hard error."""
    root = _spawn_repo(tmp_path, extra="SPEC_NOTE = 'CrewSpec(on_invoke=mine)'\n")
    assert "runmode.spawn.custom_invoke" in _doctor_rules(root)


def test_doctor_flags_a_connector_runner_block(tmp_path):
    root = _spawn_repo(tmp_path, cfg="agent: sp\nrunner:\n  command: python\n")
    assert "spawn.connector_runner_set" in _doctor_rules(root)


def test_doctor_finds_the_runner_block_at_the_per_owner_path(tmp_path):
    """The settings file moved to agents/<owner>/<agent>/config.yaml when one daemon started serving
    more than one owner. A rule that looks only where the file NO LONGER IS reports clean forever,
    which is worse than the error it exists to catch."""
    root = _spawn_repo(tmp_path)
    d = root / ".aimeat" / "agents" / "alice" / "sp"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.yaml").write_text("runner:\n  command: python\n", encoding="utf-8")
    assert "spawn.connector_runner_set" in _doctor_rules(root)


def test_doctor_flags_undeclared_concurrency_on_a_spawn_crew(tmp_path):
    crews = tmp_path / "crews"
    crews.mkdir(parents=True)
    (crews / "u_crew.py").write_text(
        'AGENT_NAME = "u"\nRUN_MODE = "spawn"\n\ndef build_domain(ctx):\n    ...\n\ndef run():\n    ...\n',
        encoding="utf-8",
    )
    assert "concurrency.undeclared" in _doctor_rules(tmp_path)


def test_doctor_is_quiet_on_a_well_formed_spawn_crew(tmp_path):
    """The rules must not fire on the healthy case, or they become noise people learn to ignore."""
    root = _spawn_repo(tmp_path)
    rules = _doctor_rules(root)
    assert "runmode.unknown" not in rules
    assert "concurrency.undeclared" not in rules
    assert "spawn.connector_runner_set" not in rules
    assert "runmode.spawn.custom_invoke" not in rules


def test_a_killed_worker_still_has_a_memory_number(tmp_path, monkeypatch):
    """The heartbeat is the ONLY thing that measures a run the spawner reaps.

    A worker killed at the run timeout never reaches `_finish`, so its own closing write never
    happens: on 2026-09-02 a real worker was terminated at 3601.8 s and its audit record read
    `peak_rss_mb: null` — the one run whose cost anybody would want to look up.
    """
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path))
    from crewaimeat import spawn_state
    from crewaimeat.run_once import _record_rss

    spawn_state.merge_audit("a", "r1", {"trigger": "wake", "pid": 7})
    assert _record_rss("a", "r1", 0.0) is True
    # ...the worker is now killed; only the spawner's settle write follows.
    spawn_state.merge_audit("a", "r1", {"exit_code": -1, "killed": True})

    doc = spawn_state.read_json(spawn_state.audit_file("a", "r1"))
    assert doc["killed"] is True
    assert doc["peak_rss_mb"] is not None and doc["peak_rss_mb"] > 1.0
    assert doc["worker_seconds"] > 0


def test_the_heartbeat_stays_quiet_when_nobody_spawned_this_worker(monkeypatch):
    """`crewaimeat run-once <agent>` by hand has no audit record to write into."""
    monkeypatch.delenv("AIMEAT_SPAWN_RUN_ID", raising=False)
    from crewaimeat.run_once import _start_rss_heartbeat

    before = threading.active_count()
    _start_rss_heartbeat("a", 0.0)
    assert threading.active_count() == before  # no thread, no writes


def test_a_spawned_worker_gets_no_stdin(tmp_path, monkeypatch):
    """A worker is never talked to. An inherited console made crewai's first-run trace-consent prompt
    believe it was interactive and hold the run up to 20 s for an answer nobody could give."""
    import subprocess
    import sys

    from crewaimeat import spawner as sp_mod

    seen: dict = {}

    class Proc:
        pid = 4242

    def fake_popen(argv, **kw):
        seen.update(kw)
        return Proc()

    monkeypatch.setattr(sp_mod.subprocess, "Popen", fake_popen)
    monkeypatch.delitem(sys.modules, "pytest")  # the real-spawn path refuses under pytest; this IS the real path
    sp = sp_mod.Spawner(agents=["a"], root=tmp_path, wake_fn=lambda *_: False)
    proc = sp._spawn("a", "run-1")
    proc._crewaimeat_log.close()
    assert seen.get("stdin") is subprocess.DEVNULL


def test_the_backlog_poll_sees_a_stalled_task(tmp_path, monkeypatch):
    """A stalled task is work nobody is running. The poll asked for `active` only, so the tasks that
    stalled on 2026-09-07 (postman's morning email among them) were never seen again."""
    import requests

    from crewaimeat import spawner as sp_mod

    asked: list[str] = []

    class Resp:
        status_code = 200

        def __init__(self, tasks):
            self._tasks = tasks

        def json(self):
            return {"data": {"tasks": self._tasks}}

    def fake_post(url, json=None, headers=None, timeout=None):
        asked.append(json["status"])
        return Resp([{"id": "t1", "status": "stalled"}] if json["status"] == "stalled" else [])

    monkeypatch.setattr(requests, "post", fake_post)
    sp = sp_mod.Spawner(agents=["postman"], root=tmp_path, wake_fn=lambda *_: False)
    sp._allow_http_in_tests = True
    sp._port = 12345
    assert sp._unwoken_work("postman") == ["t1"]
    assert asked == ["active", "stalled"]

    def nothing_open(url, json=None, headers=None, timeout=None):
        asked.append(json["status"])
        return Resp([])

    asked.clear()
    monkeypatch.setattr(requests, "post", nothing_open)
    assert sp._unwoken_work("postman") == []
    assert asked == list(sp_mod.OPEN_WORK_STATUSES)


def test_the_backlog_poll_does_not_wake_on_a_refusal(tmp_path, monkeypatch):
    """A 403 is not work. Spawning on an error would be worse than the gap the net covers."""
    import requests

    from crewaimeat import spawner as sp_mod

    class Refused:
        status_code = 403

    monkeypatch.setattr(requests, "post", lambda *a, **k: Refused())
    sp = sp_mod.Spawner(agents=["postman"], root=tmp_path, wake_fn=lambda *_: False)
    sp._allow_http_in_tests = True
    sp._port = 12345
    assert sp._unwoken_work("postman") == []


def test_the_poll_wakes_once_per_task_even_while_it_stays_open(tmp_path, monkeypatch):
    """The runaway of 2026-09-19/20: postman cannot execute a task (it listens for dms only), so the
    task stayed open and the poll woke it every WORK_POLL_S — 239 worker starts in 16 h, and
    workflow-inspector re-ran the Sanomat writing on each one ($5.12, 1 149 calls in a day)."""
    import requests

    from crewaimeat import spawner as sp_mod

    class Resp:
        status_code = 200

        def __init__(self, tasks):
            self._tasks = tasks

        def json(self):
            return {"data": {"tasks": self._tasks}}

    open_task = [{"id": "task-1", "status": "stalled"}]
    monkeypatch.setattr(
        requests, "post", lambda url, json=None, **k: Resp(open_task if json["status"] == "stalled" else [])
    )
    sp = sp_mod.Spawner(agents=["postman"], root=tmp_path, wake_fn=lambda *_: False)
    sp._allow_http_in_tests = True
    sp._port = 12345

    assert sp._unwoken_work("postman") == ["task-1"]  # nobody has heard about it yet
    sp._woken_tasks.setdefault("postman", set()).update(["task-1"])  # what the loop records on waking
    assert sp._unwoken_work("postman") == []  # still open, already woken: no second worker
    open_task.append({"id": "task-2", "status": "stalled"})
    assert sp._unwoken_work("postman") == ["task-2"]  # a NEW task still gets its one wake
