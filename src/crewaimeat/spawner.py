"""The SPAWNER — one manager per connector home that runs agents only while they have work.

    uv run python -m crewaimeat.spawner            # every crew declaring RUN_MODE = "spawn"
    uv run python -m crewaimeat.spawner --agents joker

WHAT IT IS. fleet_host keeps every agent alive as a thread forever: 49 agents cost ~3 GB of commit and
12.6% of a core on this machine even when nothing is happening, because idle is not free — it is just
invisible. The spawner inverts that. An idle spawn-mode agent is DATA on the node: no thread, no
liaison, no crew objects, nothing here but a row in a table and one parked HTTP request. When the node
pushes work, the spawner starts `crewaimeat.run_once` as a subprocess; when the cycle ends the process
exits and the OS takes all ~225 MB back. Memory then scales with what is RUNNING, not with how many
agents exist.

IT MUST NOT IMPORT CREWAI. That is the whole point — the manager has to be cheap enough that idling is
genuinely free. It uses `agent_manifest` (which reads crew files with `ast`, never by importing them),
`requests`, and the standard library.

HOW IT KNOWS TO WAKE. The node pushes over the WS tunnel to the shared `aimeat connect serve` daemon,
which fans it into a per-agent channel and fires `signalWake()`. The spawner is parked on that agent's
`GET /local/wake/next`, so the request simply returns. There is no polling of the node anywhere here.

WHAT IT DOES *NOT* DO — the load-bearing invariant: THE SPAWNER NEVER CONSUMES A QUEUE. The wake is a
pure signal that consumes nothing, so the worker can drain records/DMs and re-list tasks itself, exactly
as a continuous daemon does. If the spawner drained instead, it would own the only copy of that work and
would lose it the moment it crashed.

SINGLE-FLIGHT, AND WHY IT IS NOT NEGOTIABLE. One worker per agent at a time, always. Parallelism belongs
INSIDE a worker (`max_concurrent_tasks` — a bounded pool with its own liaison per task, code that
already exists and is proven). Two worker PROCESSES for one agent would race for the same task, because
the daemon's `in_flight`/`done_ids` guards are process-local and the node offers no task lease at all.
A wake that arrives mid-run therefore sets a `dirty` flag and the agent is re-spawned the instant the
current worker exits — the work is never dropped, because the work is not held here: tasks live on the
node and record/DM pushes live in the serve daemon's queue until somebody drains them.

DUPLICATE SAFETY DOES NOT RELY ON THIS FILE BEING CORRECT. The worker takes an OS advisory lock on the
agent (`aimeat_crew._acquire_single_instance`) and exits 0 if a continuous daemon already holds it. So a
spawn worker can never double-dispatch against fleet_host even if the policy here has a bug.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from crewaimeat import agent_manifest, run_end, runtime_features, spawn_retention, spawn_state

# How long one park lasts before we re-park. Short enough that a dropped connection self-heals within
# half a minute, long enough that a quiet fleet makes ~2 requests a minute per agent over loopback.
WAKE_WAIT_MS = 25_000
# Coalesce a burst into one run. A workspace write storm is one wake per record; without this the
# spawner would start a 225 MB process for each of them and they would all find the same batch of work.
DEBOUNCE_S = 2.0
# The ceiling on CONCURRENT worker processes. Measured: a real run peaks at ~225 MB, so 8 is ~1.8 GB.
MAX_WORKERS = int(os.environ.get("SPAWN_MAX_WORKERS", "8"))
# Wall-clock per run. Mirrors the connector's own runner default rather than inventing a second number.
# This is the DEFAULT: a crew whose honest work is longer declares its own with RUN_TIMEOUT_S (seconds,
# 0 = none), and `Spawner.run_timeout_for` is the one place the limit of a run is decided.
RUN_TIMEOUT_S = int(os.environ.get("SPAWN_RUN_TIMEOUT_S", "3600"))
KILL_GRACE_S = 10.0
# How long running workers may finish their work when the spawner is asked to stop (SIGTERM, Ctrl+C).
# What still runs after it is ended. The process that stops the spawner has to wait longer than this:
# add 2 * KILL_GRACE_S, the longest time that ending a worker takes.
STOP_GRACE_S = float(os.environ.get("SPAWN_STOP_GRACE_S") or KILL_GRACE_S)
DRAIN_INTERVAL_S = 0.5  # how often the running workers are looked at while the spawner stops
# On: a task whose run ended for the time limit (after its one re-run), for memory or for a full disk is
# failed on the node with the code and what to do (run_end). Off: it stays open for a person.
FAIL_ENDED_ENV = "SPAWN_FAIL_ENDED_TASKS"
STATUS_INTERVAL_S = 2.0
# How often the roster is re-read. The agent set CHANGES UNDER US: the node's basic-agents button
# enrols new agents into a running daemon without a restart, so a spawner that read its roster once
# would never serve them. 30 s is well inside "press the button and it works".
ROSTER_INTERVAL_S = 30.0
# How long a park waits after the daemon refused it (400: an agent this daemon does not carry). The
# same pause paces the early roster read a refusal asks for.
REFUSED_BACKOFF_S = 10.0
# How often the daemon is asked (loopback, no node call) whether it carries an identity it did not
# carry before. A new one brings the roster read forward: see `Spawner.daemon_attached_someone`.
ATTACH_WATCH_S = 5.0

# HOW OFTEN THE SPAWNER LOOKS FOR WORK NOBODY TOLD IT ABOUT. A wake is a push, and a push that is
# never sent cannot be retried: the task sits `active` on the node, the agent reads `online`, the
# park stays empty, and nothing anywhere is in an error state. Measured on two consecutive nights
# (2026-09-07 and 2026-09-08): the Sanomat workflow created its tasks at 00:17, the agents were
# reachable the whole time, and thirty minutes later `GET /local/wake/next` still answered 204 with
# the tasks untouched. A DM to the SAME agent in the SAME minute woke a worker in seconds, so the
# channel and the park were both fine — a task simply produces no wake for a spawn agent.
#
# So the spawner asks. This is the difference between an edition that comes out and one that waits
# for a person to notice: a lost push now costs at most this interval, instead of the work sitting
# on the node until someone reads a failure mail and wakes the agent by hand.
#
# IT STAYS, AND CONNECTOR 3.13.4 IS THE REASON IT STAYS RATHER THAN THE REASON TO DROP IT. That
# release fixed the connector half of the fault (`handleTask` returned before `signalWake()` for a
# task id it had already seen), and the fix is real: measured 2026-09-08 on 3.13.4, a task created
# through `aimeat_task_create` started a worker in UNDER ONE SECOND, `trigger=wake`. The same
# afternoon, in the same daemon, a real `laimeat-sanomat-evening` run dispatched its two writer
# steps at 20:14:45.000 and 20:14:45.064 — and BOTH were started by this poll, at 20:14:54 and
# 20:15:13, nine and twenty-eight seconds later, with no wake having arrived first. So a task
# created one way pushes instantly and a task created by the workflow engine does not, and the
# difference is not visible from inside an agent: both are an ordinary `active` task on the node.
# Reported to the node side, and ANSWERED: the two paths really were different code. The wake the
# connector fixed lives in `local-channel.ts`, which is why a directly created task woke instantly
# once we installed 3.13.4 -- but a workflow step is created in the NODE's `engine-steps.ts`, and
# aimeat.io was still running 3.13.3, started 05:14:16Z, before the fix commit existed. Upgrading
# the connector on this machine could not touch it. aimeat.io reported 3.13.4 later the same
# evening, and the measurement was then repeated rather than assumed. A one-step workflow
# (`koe-tyonto-herays`, manual trigger, one agent step behind an offer whose required_to_function is
# "none" so it cannot be skipped) dispatched at 21:24:19.717 and the worker started in the same
# second with `trigger=wake`. So a workflow-dispatched step now wakes exactly like a directly
# created task, and THIS LOOP IS A NET AGAIN rather than the thing carrying the edition.
#
# It still stays. A net costs one loopback call per idle agent per interval and buys the case
# nobody can push at all: a push is sent once, so a serve daemon that dies holding one loses it,
# and no retry exists anywhere for that. Measured that same evening: after the daemon was recycled,
# this poll was what found news-writer's stranded task. Retire it against a measurement, never a
# version number.
WORK_POLL_S = float(os.environ.get("SPAWN_WORK_POLL_S", "120"))
# The task states a worker's EXECUTE phase picks up, so the ones worth a wake. `queued` is not here:
# a task-runner has none (the node activates on create), and an interactive agent's queued task is
# waiting for a PERSON to press Start, which a wake cannot do.
OPEN_WORK_STATUSES = ("active", "stalled")

# THE STATES A WAKE IS CHECKED AGAINST, BEFORE A WORKER IS STARTED FOR AN AGENT THAT LISTENS FOR TASKS
# ONLY. Every state a worker's one cycle acts on (aimeat-crewai 0.42.0, daemon.py: PROPOSE reads
# `queued` and plan-less `active`, EXECUTE reads `active` and `stalled`), so the check can never hold
# back a task the worker would have taken. `queued` is here and not in OPEN_WORK_STATUSES because
# PROPOSE plans a queued task, and that plan is what an interactive agent's owner reads before Start.
# Active first: a task-runner's new task is born active, so a real wake is answered by the first read.
#
# WHY THE CHECK EXISTS. The connector wakes an agent for every frame that carried anything, and the
# node sends every pending owner message again in the backlog of each reconnect (aimeat 4.7.0,
# local-channel.ts handleMessages, push.ts sendBacklog), on purpose, so a lost wake cannot hide a
# message. An agent that does not listen for messages cannot read that message, so it is woken for it
# at every reconnect for ever. Measured on this machine 2026-12-06..20: probability-creator and
# sanity-checker had 370 worker starts each and not one run, about every 59 minutes, each 9-12 s and
# ~330 MB, both holding one unread owner message from 2026-05-30 and listening for ['tasks'].
# On aimeat 4.7.0 and older a wake does not say what woke it (local-channel.ts signalWake), so what the
# agent LISTENS FOR and what the node HOLDS are what decide; a connector that says it is read instead
# (WAKE_KINDS_HEARD below), and this check is kept for one that does not. Suositus 01, docs/internal/2026-12-20-suositus-01-*.md.
PRECHECK_STATUSES = ("active", "stalled", "queued")
TASKS_ONLY = frozenset({"tasks"})

# WHAT EACH SURFACE AN AGENT LISTENS FOR HEARS IN THE CONNECTOR'S WAKE REPORT. A connector built from
# aimeat-protocol cd3fd4bdd8 onward (npm aimeat 4.8.0, forge.AIMEAT_CONNECTOR_WAKE_KINDS) answers
# a wake with `data.wake.kinds`: per kind, how many came `live` and how many in a reconnect's `backlog`
# (aimeat-protocol, the same suositus 01). With it the spawner needs no node read to know a wake was for
# nobody: a worker is started when a kind the agent listens for is in the report, and only then.
# `definition` (crew.def_updated) goes to the same queue a records worker drains, so it is heard by
# `records`; for an agent defined on the node a changed definition is also caught by `_listening`, which
# reads the definition at the wake. `cancelled` is heard by no surface: a cancellation alone is nothing to
# start a worker for (the worker reads cancellations before it starts a task). `v2` (an agent v2 turn or
# task handle) and `reaction` (a mark on a message the agent wrote) are heard by no surface either: no
# crew here reads them (aimeat-protocol, suositus 12 part D, 2026-12-21: the connector counts them and
# queues them on /local/notices/next). A kind not named here is one this code does not know, and a wake
# that carries one starts a worker as before.
WAKE_KINDS_HEARD = {
    "tasks": ("task",),
    "records": ("record", "definition"),
    "dms": ("dm",),
    "messages": ("message",),
}
WAKE_KINDS_FOR_NOBODY = ("cancelled", "v2", "reaction")


def _say(msg: str) -> None:
    """Every line this manager prints, with a date and a clock on it.

    The spawner's log is where a person looks to find out what the fleet did last night, and a line
    without a time cannot answer that: "news-fetcher: run ended exit=0" is the same sentence whether
    it happened four minutes or four hours ago. Asked for repeatedly and worth more than any of the
    detail in the lines themselves.
    """
    try:
        print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", file=sys.stderr, flush=True)
    except OSError:
        pass  # the log is on a full disk; the manager goes on


def _keep(what: str, write: Callable[[], object]) -> None:
    """Write one of the manager's own files. A full disk costs the file and never the manager: without it
    nobody would end the workers or answer a wake."""
    try:
        write()
    except OSError as exc:
        _say(f"[spawner] {what} could not be written ({exc})")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _same_agent(queued: str, awaited: str, waiter: str) -> bool:
    """True when `queued` (the roster's spelling) is the agent `waiter` waits for under `awaited`.

    A coordinator names its peers by their bare name, and they are its own owner's agents: two owners
    on one computer may each have a `concierge`, and only the waiting one's is meant. Where either
    side is a bare name there is no owner to compare."""
    if agent_manifest.agent_local_name(queued) != agent_manifest.agent_local_name(awaited):
        return False
    mine, theirs = queued.partition("#")[2], (awaited.partition("#")[2] or waiter.partition("#")[2])
    return not mine or not theirs or mine == theirs


@dataclass
class AgentState:
    """Everything the policy needs about one agent. Mutated ONLY under `Spawner._lock`."""

    agent: str
    proc: object | None = None
    run_id: str | None = None
    started_at: float = 0.0
    dirty: bool = False  # a wake arrived while a worker was running -> re-spawn on exit
    queued_since: float = 0.0  # >0 while waiting for a free worker slot
    runs: int = 0
    last_exit: int | None = None
    last_seconds: float | None = None
    killed_last: bool = False  # the previous run hit the timeout -> a second one does not get a retry
    trigger: str = "wake"
    wakes: int = 0
    last_wake_at: float = 0.0
    invokes: int = 0
    wakes_skipped: int = 0  # wakes that started no worker: for no kind it listens to, or tasks-only and no open task
    retired: bool = False  # dropped from the roster; its loops exit after the park in flight
    lent: bool = False  # its worker runs in the lent slot, one over max_workers (see Spawner._lend_to)
    oom_kills: int | None = None  # the system's count of memory kills when its run started (run_end.oom_kills)

    @property
    def busy(self) -> bool:
        return self.proc is not None


@dataclass
class Spawner:
    """The manager. `spawn_fn` and `wake_fn` are injection seams so tests never touch a real process
    or a real socket — the same shape `FleetApp(node_index_fn=…, snapshot_fn=…)` uses in the TUI."""

    agents: list[str]
    root: Path = field(default_factory=Path.cwd)
    spawn_fn: object | None = None  # (agent, run_id) -> Popen-like
    wake_fn: object | None = None  # (agent, timeout_s) -> False | True | the wake report dict (see _park)
    invoke_fn: object | None = None  # (agent, frame) -> {"ok", "result"}
    invoke_poll_fn: object | None = None  # (agent, timeout_s) -> frame dict | None
    roster_fn: object | None = None  # () -> list[str]; default discovers from crews/ + the node
    gone_fn: object | None = None  # (agent) -> (listed: bool | None, why); default asks the node
    departed_fn: object | None = None  # () -> {gaii: record} | DEPARTED_UNSUPPORTED | None; default asks the daemon
    subscriptions_fn: object | None = None  # () -> (daemon start, {identity: count}) | None; default asks the daemon
    definition_fn: object | None = None  # (agent) -> its node definition dict | None; default reads crews.registry
    offers_fn: object | None = None  # (root, [agent]) -> None; default starts the offers publish pass
    open_tasks_fn: object | None = None  # (agent, statuses) -> [id] | None (not read); default asks the daemon
    queued_tasks_fn: object | None = None  # (agent) -> [task row] | None (not read); default asks the daemon
    call_fn: object | None = None  # (agent, tool, args) -> dict | None; default calls the node tool by the daemon
    max_workers: int = MAX_WORKERS
    debounce_s: float = DEBOUNCE_S
    run_timeout_s: int = RUN_TIMEOUT_S
    roster_interval_s: float = ROSTER_INTERVAL_S
    stop_grace_s: float = STOP_GRACE_S

    def __post_init__(self) -> None:
        self.state: dict[str, AgentState] = {a: AgentState(a) for a in self.agents}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        # Asked to stop: no worker is started from here on. A plain bool and not the event above,
        # because the SIGTERM handler sets it, and Event.set takes a lock the interrupted code may hold.
        self.stopping = False
        self._may_interrupt = False  # the main loop only waits now: a stop may end the wait at once
        # Task ids this spawner has already woken for (per agent). The backlog poll is for work
        # nobody announced, not for work that will not move: a second wake for the same task
        # only repeats whatever kept it open, at the price of another worker start.
        self._woken_tasks: dict[str, set[str]] = {}
        self._queue: list[str] = []  # FIFO of agents waiting for a worker slot
        self._port: int | None = None
        self._threads: dict[str, list[threading.Thread]] = {}
        self._roster_note: str | None = None  # last roster complaint, printed once per change
        self._roster_asked = threading.Event()  # a refused park: read the roster now, not in 30 s
        self._attached = threading.Event()  # the daemon carries someone new: read the roster now
        self._departed: list[str] = []  # left the roster; why they left has not been read yet
        self._departed_retry_at = 0.0  # the daemon did not answer: when to ask it again
        self._departed_looks: dict[str, int] = {}  # how often an agent with no record was looked up
        self._daemon_held: set[str] | None = None  # what the daemon carried at the last look
        self._record_runs: dict[str, object] = {}  # agent -> the daemon start it was started for its record spaces
        self._declared: dict[str, tuple[object, bool | None]] = {}  # agent -> (daemon start, declares records?)
        self._last_invoke_complaint: dict[str, float] = {}

    # ---------------------------------------------------------------- wake --- #
    def _serve_port(self) -> int | None:
        """The loopback port of the shared serve daemon, re-read each time so a serve restart heals."""
        doc = spawn_state.read_json(spawn_state.aimeat_home() / "serve.json")
        port = (doc or {}).get("port")
        return int(port) if isinstance(port, int) else None

    def _daemon_headers(self, agent: str) -> dict[str, str]:
        """Who is asking, and the daemon's secret. Re-read each call like the port: every daemon start
        makes a new secret, and a spawner outlives any number of daemon restarts."""
        return {"X-Aimeat-Agent": agent, **spawn_state.serve_auth_headers(_serve_doc())}

    def _park(self, agent: str, timeout_s: float) -> bool | dict:
        """Park on this agent's unified wake. False = timeout/unreachable. Something arrived: the
        connector's wake report (`data.wake`, a dict) when it sends one, else True.

        `/local/wake/next` is PER AGENT — there is no fan-in endpoint — so one park per agent is the
        only shape available today. It is cheap: a socket and a blocked thread in a process that has
        not imported crewai.

        THE REPORT IS RECOGNISED BY ITS FIELD, NOT BY A VERSION: a connector that says what woke the
        agent puts `wake` beside `woke` (WAKE_KINDS_HEARD), and one that does not (aimeat 4.7.0 and
        older) answers `{"woke": true}`, which is True here and goes to the node-read check of
        `_wake_needs_worker` as before.
        """
        if self.wake_fn is not None:
            got = self.wake_fn(agent, timeout_s)
            return (got or True) if isinstance(got, dict) else bool(got)
        if "pytest" in sys.modules and not getattr(self, "_allow_http_in_tests", False):
            time.sleep(min(0.2, timeout_s))  # same rule as _next_invoke: no live daemon from a test
            return False
        port = self._port or self._serve_port()
        if port is None:
            time.sleep(min(5.0, timeout_s))
            return False
        self._port = port
        import requests

        try:
            resp = requests.get(
                f"http://127.0.0.1:{port}/local/wake/next",
                params={"agent": agent, "wait": int(timeout_s * 1000)},
                headers=self._daemon_headers(agent),
                timeout=timeout_s + 10,
            )
        except Exception as exc:  # noqa: BLE001 — a dropped loopback connection is weather, not news
            _say(f"[spawner] {agent}: wake park failed ({type(exc).__name__}) — re-parking")
            self._port = None
            time.sleep(2.0)
            return False
        if resp.status_code == 204:
            return False  # nothing happened in the window; park again
        if resp.status_code == 200:
            try:
                report = ((resp.json() or {}).get("data") or {}).get("wake")
            except Exception:  # noqa: BLE001 — a 200 is a wake whatever its body; an unread body is the old answer
                report = None
            return (report or True) if isinstance(report, dict) else True
        # 400 UNKNOWN_AGENT means the serve daemon does not carry this agent: loud, and back off so a
        # misconfigured roster cannot turn into a request storm.
        _say(f"[spawner] {agent}: wake refused HTTP {resp.status_code} {resp.text[:160]}")
        # The roster is what is out of date, so ask for it to be read now rather than at its next
        # turn. Since a move makes the connector drop the agent at once (aimeat-protocol 17b6e20aa),
        # this is how the spawner hears of it: measured 2026-10-11, an agent moved away was refused
        # three times, eleven seconds apart, before the next 30-second read let go of it.
        self._roster_asked.set()
        time.sleep(REFUSED_BACKOFF_S)
        return False

    def _unwoken_work(self, agent: str) -> list[str]:
        """Task ids the node holds for this agent that this spawner has NOT already woken for.

        Deliberately the TOOL door, the same one a worker uses, so this sees exactly what the worker
        would see when it polls. A refusal or an unreachable node returns False and the next round
        tries again: this is a safety net, and a net that spawns on an error would be worse than the
        gap it covers.

        ACTIVE AND STALLED, because the worker's EXECUTE phase takes both. This asked for `active`
        only, and a task that went `stalled` was invisible to it forever. Measured 2026-09-19: the
        tasks the schedules created the night of 2026-09-06/07, when the connector still lost wakes,
        all went stalled, and each schedule then stopped producing (last_run frozen at that task):
        postman's 07:00 morning email, activity-reporter and feedback-wisdom since 09-07,
        workflow-inspector with five stalled inspections since 09-16. Nothing ever woke those agents
        again, because the only thing that looks for un-announced work could not see theirs.

        ONCE PER TASK, and that is the load-bearing half. A wake is not a promise that the task can be
        run: postman listens for `dms` only, so its scheduled task could not be executed by any worker,
        and waking on the open task every WORK_POLL_S gave 239 worker starts in 16 h — each one paying
        the model for its start-up — while workflow-inspector re-ran the Sanomat writing every time
        ($5.12 and 1 149 calls in one day, measured 2026-09-20). A task the spawner has already woken
        for is somebody else's problem to finish; this net exists for work nobody has heard about, not
        for work that will not move."""
        seen = self._open_tasks(agent, OPEN_WORK_STATUSES)
        if seen is None:
            return []  # a missed round is weather; the next one is WORK_POLL_S away
        woken = self._woken_tasks.setdefault(agent, set())
        return [tid for tid in seen if tid not in woken]

    def _open_tasks(self, agent: str, statuses: tuple[str, ...], *, first: bool = False) -> list[str] | None:
        """The ids of the tasks the node holds for `agent` in `statuses`, through the TOOL door a
        worker polls with. None when any read was not answered: NOT SEEN IS NOT "NONE THERE", and each
        caller decides what an unread list means (the backlog poll waits a round; the wake check starts
        the worker). `first` stops at the first status that holds a task, for the wake check, which
        only asks whether there is any."""
        if self.open_tasks_fn is not None:
            return self.open_tasks_fn(agent, statuses)
        if "pytest" in sys.modules and not getattr(self, "_allow_http_in_tests", False):
            return None  # no live daemon from a test: inject open_tasks_fn
        port = self._port or self._serve_port()
        if port is None:
            return None
        self._port = port
        import requests

        seen: list[str] = []
        for status in statuses:
            try:
                r = requests.post(
                    f"http://127.0.0.1:{port}/local/call/aimeat_task_list",
                    json={"status": status},
                    headers=self._daemon_headers(agent),
                    timeout=20,
                )
                if r.status_code != 200:
                    return None
                body = r.json() or {}
                if body.get("ok") is False:
                    return None
                data = body.get("data") or {}
            except Exception:  # noqa: BLE001 — an unanswered read is "not known", and the caller treats it so
                self._port = None
                return None
            for task in data.get("tasks") or data.get("items") or []:
                tid = str((task or {}).get("id") or "")
                if tid:
                    seen.append(tid)
            if first and seen:
                break
        return seen

    def _listening(self, agent: str) -> tuple[frozenset[str] | None, str]:
        """The surfaces `agent` listens for, or None and why that is not known.

        WHAT THE LAST WORKER LISTENED FOR, NOT WHAT A FILE SEEMS TO SAY. A crew's event surfaces are
        `CrewSpec.listen_for` plus what the scaffold adds at the start ("dms" for a DM-serviceable crew,
        "messages" for a self-monitor), and a Python crew may compute them; so the worker writes the
        list its daemon was started with into its note (spawn_state.subscribed_file), and only that
        list is read. Anything else is "not known", and an agent that is not known starts as before:
          - no note, or a note from a worker older than this field;
          - a note older than any crew file or crew definition on this computer (one of them may have
            added a surface; the next worker writes a fresh note);
          - a crew defined on the node whose definition, read now, names a surface the note does not:
            the owner can change it on the node without anything here changing.
        """
        note = spawn_state.read_json(spawn_state.subscribed_file(agent))
        listen = (note or {}).get("listen")
        if not isinstance(listen, list) or not all(isinstance(s, str) for s in listen):
            return None, "its last worker left no note of what it listens for"
        try:
            noted_at = spawn_state.subscribed_file(agent).stat().st_mtime
        except OSError:
            return None, "its note could not be read"
        for folder, pattern in (("crews", "*_crew.py"), ("crew_defs", "*.json")):
            for path in (self.root / folder).glob(pattern):
                try:
                    if path.stat().st_mtime > noted_at:
                        return None, f"{folder}/{path.name} changed after its last worker started"
                except OSError:
                    continue
        heard = frozenset(listen)
        man = agent_manifest.manifest_for(agent_manifest.agent_local_name(agent), self.root)
        if man is None or man.kind == "node":
            doc = (self.definition_fn or read_definition)(agent)
            if doc is None:
                return None, "its definition on the node could not be read"
            surfaces = doc.get("listen_for") or ["tasks"]
            if not isinstance(surfaces, list) or not set(surfaces) <= heard:
                return None, f"its definition on the node listens for {surfaces}"
        return heard, ""

    def _tasks_only(self, agent: str) -> tuple[bool, str]:
        """Whether `agent` listens for tasks and nothing else (`_listening`), and why not."""
        heard, why = self._listening(agent)
        if heard is None:
            return False, why
        if heard != TASKS_ONLY:
            return False, f"it listens for {sorted(heard)}"
        return True, ""

    @staticmethod
    def _report_kinds(report: dict) -> dict[str, int] | None:
        """Each kind in a wake report with how many came (`live + backlog`), or None when the report
        does not have the shape the connector documents: such a wake is treated as an old one."""
        kinds = report.get("kinds")
        if not isinstance(kinds, dict):
            return None
        counts: dict[str, int] = {}
        for kind, row in kinds.items():
            if not isinstance(row, dict):
                return None
            live, backlog = row.get("live", 0), row.get("backlog", 0)
            if not isinstance(live, int) or not isinstance(backlog, int):
                return None
            counts[str(kind)] = live + backlog
        return counts

    def _wake_needs_worker(self, agent: str, wake: bool | dict = True) -> bool:
        """Before a WAKE starts a worker: is there anything that worker could do?

        THE CONNECTOR SAYS WHAT WOKE THE AGENT (`wake` is its report, see `_park`): a worker is
        started when a kind the agent listens for is in it (WAKE_KINDS_HEARD), and also when the
        report carries a kind this code does not know or what the agent listens for is not known.
        A report for nobody, e.g. an owner message re-sent in every reconnect's backlog to an agent
        that listens for tasks only, or a cancellation alone, starts nothing, and that holds while a
        worker runs too: such a wake does not mark the agent dirty. No node read is made.

        THE CONNECTOR DOES NOT SAY (`wake` is True: aimeat 4.7.0 and older): the check of suositus 01
        vaihe A. False only when the agent listens for tasks only (`_tasks_only`) and the node
        answered that it holds no queued, active or stalled task for it. A busy or queued agent
        (on_wake coalesces or marks it dirty), an agent that listens for anything else, and a task
        list that was not read all start as before.

        A stopped agent always goes on to `on_wake`, which says why it ignores it. Only the
        connector's wake comes here. The spawner's own starts (poll, records, dirty, queued) go
        straight to `on_wake`/`_start`: each of them already knows why it starts a worker.
        """
        with self._lock:
            st = self.state.get(agent)
            if st is None or agent in STOPPED_ON_NODE:
                return True
            busy = st.busy or bool(st.queued_since)
        counts = self._report_kinds(wake) if isinstance(wake, dict) else None
        if counts is not None:
            return self._report_needs_worker(agent, counts, wake)
        if busy:
            return True
        tasks_only, _why = self._tasks_only(agent)
        if not tasks_only:
            return True
        found = self._open_tasks(agent, PRECHECK_STATUSES, first=True)
        if found is None:
            _say(
                f"[spawner] {agent}: wake for a tasks-only agent, and its task list could not be read — starting a worker as before"
            )
            return True
        if found:
            return True
        with self._lock:
            st = self.state.get(agent)
            if st is not None:
                st.wakes_skipped += 1
        _say(
            f"[spawner] {agent}: wake skipped — it listens for tasks only and the node holds no "
            f"{'/'.join(PRECHECK_STATUSES)} task for it"
        )
        return False

    def _report_needs_worker(self, agent: str, counts: dict[str, int], report: dict | None = None) -> bool:
        """The decision of `_wake_needs_worker` for a wake the connector described (`_report_kinds`).

        A TASK THE CONNECTOR HAD ALREADY TOLD, AND NOTHING ELSE THE AGENT HEARS (`task` with `live` 0
        and `new` 0: a reconnect's backlog re-sending what this connector process has seen): the node
        is asked whether a worker could do anything with it (`_only_waiting_tasks`). The backlog
        carries every queued task at every reconnect, also one that waits for a PERSON: a task held
        at the owner's start (an agent holding a permission on the node's task start floor, such as
        exchange:write) or an interactive agent's task, each already planned by the worker that first
        saw it. Measured 2026-12-20: web-researcher holds exchange:write, its 06:00 contract-check
        task stayed queued from 04:00 UTC, and the agent had 23 worker starts that day (134 min, ~455
        MB each) against 1-4 a day before, each one unable to start the task.
        """
        came = {kind: n for kind, n in counts.items() if n > 0}
        known = {k for kinds in WAKE_KINDS_HEARD.values() for k in kinds} | set(WAKE_KINDS_FOR_NOBODY)
        if not came or any(kind not in known for kind in came):
            return True  # a wake the report does not account for: start as before
        heard, _why = self._listening(agent)
        if heard is None:
            return True
        listened = {k for surface in heard for k in WAKE_KINDS_HEARD.get(surface, ())}
        heard_kinds = [kind for kind in came if kind in listened]
        if heard_kinds == ["task"] and self._resent_only(report, "task"):
            return self._only_waiting_tasks(agent)
        if heard_kinds:
            return True
        with self._lock:
            st = self.state.get(agent)
            if st is not None:
                st.wakes_skipped += 1
        what = ", ".join(f"{kind} {n}" for kind, n in sorted(came.items()))
        _say(
            f"[spawner] {agent}: wake skipped — the connector says it came for {what}, and it listens for {sorted(heard)}"
        )
        return False

    @staticmethod
    def _resent_only(report: dict | None, kind: str) -> bool:
        """Whether the report's `kind` came only in a backlog and none of it was new to the connector.
        False when `live` or `new` is missing or not a number: that is not known."""
        row = ((report or {}).get("kinds") or {}).get(kind)
        if not isinstance(row, dict):
            return False
        live, new = row.get("live"), row.get("new")
        return isinstance(live, int) and isinstance(new, int) and live == 0 and new == 0

    def _only_waiting_tasks(self, agent: str) -> bool:
        """For a wake of re-sent tasks only: True (start a worker) unless the node answered that it
        holds no active or stalled task for `agent` and every queued one already carries a plan.

        A worker's one cycle acts on an active or stalled task (EXECUTE) and on a queued task with no
        plan (PROPOSE); a planned queued task waits for a person, and nothing a worker does moves it.
        When the person starts it, the task is active, and the next backlog or the spawner's own poll
        for open tasks (`_work_poll_loop`, every WORK_POLL_S) starts the worker. A list that was not
        read starts the worker as before."""
        active = self._open_tasks(agent, OPEN_WORK_STATUSES, first=True)
        if active is None or active:
            return True
        unplanned = self._unplanned_queued(agent)
        if unplanned is None or unplanned:
            return True
        with self._lock:
            st = self.state.get(agent)
            if st is not None:
                st.wakes_skipped += 1
        _say(
            f"[spawner] {agent}: wake skipped — the connector re-sent tasks it had already told, and the node "
            f"holds no active or stalled task for it and no queued task without a plan (those wait for a person)"
        )
        return False

    def _unplanned_queued(self, agent: str) -> list[str] | None:
        """The ids of `agent`'s queued tasks that carry no plan (no todos), or None when the list was
        not read. Through the TOOL door a worker polls with, like `_open_tasks`."""
        fn = self.queued_tasks_fn
        rows = fn(agent) if fn is not None else self._task_rows(agent, "queued")
        if rows is None:
            return None
        return [str(t.get("id")) for t in rows if isinstance(t, dict) and t.get("id") and not t.get("todos")]

    def _task_rows(self, agent: str, status: str) -> list[dict] | None:
        """The task rows the node lists for `agent` in `status`, or None when the read was not answered."""
        if "pytest" in sys.modules and not getattr(self, "_allow_http_in_tests", False):
            return None  # no live daemon from a test: inject queued_tasks_fn
        port = self._port or self._serve_port()
        if port is None:
            return None
        self._port = port
        import requests

        try:
            r = requests.post(
                f"http://127.0.0.1:{port}/local/call/aimeat_task_list",
                json={"status": status},
                headers=self._daemon_headers(agent),
                timeout=20,
            )
            if r.status_code != 200:
                return None
            body = r.json() or {}
            if body.get("ok") is False:
                return None
            data = body.get("data") or {}
        except Exception:  # noqa: BLE001 — an unanswered read is "not known", and the caller treats it so
            self._port = None
            return None
        rows = data.get("tasks") or data.get("items") or []
        return [t for t in rows if isinstance(t, dict)]

    def _work_poll_loop(self, agent: str) -> None:
        """Ask for work a push may never have announced. Skipped while a worker runs — it is already
        draining the queue, and the wake it would get is the one it is answering.

        THE FIRST LOOK IS AT ONCE, WHEN THE AGENT JOINS. The loop used to wait a whole interval before
        it looked at all, and the one case where work is certain to be waiting un-announced is a new
        agent: the node creates its first task in the same request that approves it, before this
        spawner has a park for it, so no wake for that task can ever arrive. Measured on production
        2026-10-12 (koti-testi): approved 06:05:04 UTC, joined the roster 06:05:29, and the worker
        started at 06:07:29 with trigger=poll — two minutes of the owner's page reading "working"
        over an agent nobody had started. The look is the same one, with the same once-per-task
        rule; only its first turn moved."""
        mine = self.state.get(agent)
        joining = True
        while not self._stop.is_set():
            if not joining:
                self._stop.wait(WORK_POLL_S)
                if self._stop.is_set():
                    break
            was_joining, joining = joining, False
            st = self.state.get(agent)
            if st is None or st.retired or st is not mine:
                return  # this generation is over; a re-join started its own poll
            if st.busy:
                continue
            if agent in STOPPED_ON_NODE:
                continue  # the node holds its work and its own task list would answer agent_stopped
            fresh = self._unwoken_work(agent)
            if fresh:
                self._woken_tasks.setdefault(agent, set()).update(fresh)
                found = "work was already waiting when it joined" if was_joining else "open task with no wake"
                _say(f"[spawner] {agent}: {found} ({len(fresh)}) — starting a worker")
                self.on_wake(agent, trigger="poll")

    def _wake_loop(self, agent: str) -> None:
        """Hold this agent's wake park until the agent leaves the roster or is re-parked.

        THE GENERATION IS THE IDENTITY, NOT THE NAME. This loop used to test only `self._stop`, so a
        retired agent kept its park forever and `refresh_roster` re-added a SECOND one beside it —
        and a `retired` test alone would not have been enough either, because `_ensure_agent` puts a
        FRESH AgentState under the same name, which the old thread would read as perfectly alive.
        Measured 2026-09-08 during a serve-daemon restart: `news-writer-b` left the roster at
        20:13:06 and rejoined at 20:13:36, and the log then showed FOUR simultaneous re-park lines
        for it in the same second — four threads, four long-polls, one agent, growing by one on
        every churn. So the state object this thread was born with is what it serves; when the map
        holds a different one, this generation is over.
        """
        mine = self.state.get(agent)
        while not self._stop.is_set():
            if self.state.get(agent) is not mine or mine is None or mine.retired:
                return
            wake = self._park(agent, WAKE_WAIT_MS / 1000.0)
            if wake and self._wake_needs_worker(agent, wake):
                self.on_wake(agent)

    def _invoke_loop(self, agent: str) -> None:
        """Hold the server-initiated invoke poll for one agent — the Crew tab's Validate and Try.

        THIS PARK IS NOT OPTIONAL. The node drops a handler nobody has polled for 90 s
        (INVOKE_HANDLER_STALE_MS), and an idle spawn agent polls nothing, so without this the Crew
        tab answers NO_HANDLER for every spawn-mode agent. The park itself is a blocked socket in a
        process that has not imported crewai; the work is done by a worker that exits.
        """
        mine = self.state.get(agent)
        while not self._stop.is_set():
            st = self.state.get(agent)
            if st is None or st.retired or st is not mine:
                return
            frame = self._next_invoke(agent, WAKE_WAIT_MS / 1000.0)
            if frame:
                self._answer_invoke(agent, frame)

    def _next_invoke(self, agent: str, timeout_s: float) -> dict | None:
        if self.invoke_poll_fn is not None:
            return self.invoke_poll_fn(agent, timeout_s)
        if "pytest" in sys.modules:
            # A test must never reach the live daemon on the machine running the suite — the same
            # rule test_spawn_guards.py enforces for processes. Inject invoke_poll_fn to exercise it.
            time.sleep(min(0.2, timeout_s))
            return None
        port = self._port or self._serve_port()
        if port is None:
            time.sleep(min(5.0, timeout_s))
            return None
        import requests

        try:
            resp = requests.get(
                f"http://127.0.0.1:{port}/local/invoke/next",
                params={"agent": agent, "wait": int(timeout_s * 1000)},
                headers=self._daemon_headers(agent),
                timeout=timeout_s + 10,
            )
        except Exception:  # noqa: BLE001 — a dropped loopback connection is weather, not news
            time.sleep(2.0)
            return None
        if resp.status_code != 200:
            if resp.status_code != 204:
                # ANY refusal backs off. 404 is a connector predating the invoke surface; 400 is an
                # agent this daemon does not carry. Neither fixes itself by asking again at once, and
                # a long-poll that returns instantly is a tight loop: MEASURED 2026-09-02, one agent
                # the daemon did not carry produced 14 627 HTTP 400s against shared infrastructure
                # before the run was stopped. Say it once per minute, not once per millisecond.
                now = time.monotonic()
                if now - self._last_invoke_complaint.get(agent, 0.0) > 60.0:
                    self._last_invoke_complaint[agent] = now
                    _say(f"[spawner] {agent}: invoke poll HTTP {resp.status_code} — backing off")
                time.sleep(30.0)
            return None
        return (resp.json() or {}).get("data") or None

    def _answer_invoke(self, agent: str, frame: dict) -> None:
        """Run one invoke in a worker and post the answer. EVERY path posts: a button that spins
        forever is worse than one that says why."""
        inv_id = str(frame.get("id") or "")
        capability = str(frame.get("capability") or "")
        with self._lock:
            st = self.state.get(agent)
            if st is not None:
                st.invokes += 1
        payload = {"ok": False, "result": {"code": "HANDLER_ERROR", "message": "worker produced no answer"}}
        try:
            if self.stopping:
                payload["result"] = {
                    "code": "HANDLER_ERROR",
                    "message": "the agents on this computer are stopping. Try again when they have started.",
                }
            else:
                payload = self._run_invoke_worker(agent, frame) or payload
        except Exception as exc:  # noqa: BLE001
            payload = {"ok": False, "result": {"code": "HANDLER_ERROR", "message": f"{type(exc).__name__}: {exc}"}}
        port = self._port or self._serve_port()
        if port is None:
            return
        import requests

        try:
            requests.post(
                f"http://127.0.0.1:{port}/local/invoke/{inv_id}/result",
                headers=self._daemon_headers(agent),
                json=payload,
                timeout=30,
            )
        except Exception as exc:  # noqa: BLE001
            _say(f"[spawner] {agent}: could not post invoke result ({exc!r})")
        _say(f"[spawner] {agent}: invoke {capability} answered ok={payload.get('ok')}")

    def _run_invoke_worker(self, agent: str, frame: dict) -> dict | None:
        """Hand the frame to a short-lived worker and read its answer back.

        The frame travels through a file rather than argv: a crew definition is arbitrary JSON and
        has no business on a command line. The timeout follows the node's own `timeout_ms` for this
        call, so we stop when it has stopped waiting.
        """
        if self.invoke_fn is not None:
            return self.invoke_fn(agent, frame)
        if "pytest" in sys.modules:
            raise RuntimeError("refusing to spawn a real process under pytest — inject invoke_fn instead")
        job_dir = spawn_state.spawn_dir() / "invoke"
        job_dir.mkdir(parents=True, exist_ok=True)
        job = job_dir / f"{spawn_state._safe(agent)}-{spawn_state._safe(str(frame.get('id')))}.json"
        out = job.with_suffix(".out.json")
        job.write_text(
            json.dumps(
                {
                    "agent": agent,
                    "id": frame.get("id"),
                    "capability": frame.get("capability"),
                    "input": frame.get("input"),
                }
            ),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["AIMEAT_HOME"] = str(spawn_state.aimeat_home())
        deadline = frame.get("timeout_ms")
        timeout_s = (int(deadline) / 1000.0) if isinstance(deadline, (int, float)) and deadline > 0 else 300.0
        try:
            subprocess.run(  # noqa: S603 — argv list, no shell; the command is ours, not config
                [sys.executable, "-m", "crewaimeat.run_once", agent, "--answer-invoke", str(job)],
                cwd=str(self.root),
                env=env,
                capture_output=True,
                timeout=max(10.0, timeout_s),
                check=False,
            )
            return json.loads(out.read_text(encoding="utf-8")) if out.is_file() else None
        except subprocess.TimeoutExpired:
            return {"ok": False, "result": {"code": "TIMEOUT", "message": f"worker exceeded {timeout_s:.0f}s"}}
        finally:
            for f in (job, out):
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass

    # -------------------------------------------------------------- policy --- #
    def on_wake(self, agent: str, trigger: str = "wake") -> None:
        """A push arrived for `agent`. Decide: start it, mark it dirty, or queue it."""
        with self._lock:
            st = self.state.get(agent)
            if st is None:
                return
            now = time.monotonic()
            st.wakes += 1
            if self.stopping:
                # Nothing is acknowledged, so nothing is lost: the task stays on the node, a record or a
                # message in the connector's queue, and the next spawner's first look finds the work.
                _say(f"[spawner] {agent}: wake while stopping -> no worker, the work waits for the next start")
                return
            if agent in STOPPED_ON_NODE:
                # The node wakes no stopped agent (aimeat-protocol 9f7c3a565), so this is a wake sent
                # before the stop, or the backlog poll's: either way the owner's stop outranks it.
                st.dirty = False
                _say(f"[spawner] {agent}: wake ignored, the owner has stopped this agent on the node")
                return
            if st.busy:
                if (now - st.started_at) < self.debounce_s:
                    # THE SAME BURST THAT STARTED THIS WORKER. The debounce below only ever saw wakes
                    # for an agent with NO worker, and the first wake of a burst starts one at once —
                    # so the second wake of every burst landed here and bought a second process.
                    # Measured on the live fleet 2026-10-11, twice: one agent start gave two wake
                    # signals in the same second, the task was done in 13 s, and a second worker
                    # then started, found nothing and exited after 8 s. Coalescing is safe inside
                    # this window because the worker has not read anything yet: it lists its work
                    # only after its imports, which take longer than the window.
                    st.last_wake_at = now
                    _say(f"[spawner] {agent}: wake coalesced (within {self.debounce_s}s of the start)")
                    return
                # Single-flight: never a second process for the same agent. Not dropped — re-run on exit.
                st.dirty = True
                st.last_wake_at = now
                _say(f"[spawner] {agent}: wake while running -> queued behind the current run")
                return
            if st.queued_since:
                st.last_wake_at = now
                return  # already waiting for a slot
            if st.last_wake_at and (now - st.last_wake_at) < self.debounce_s:
                # A burst (e.g. one wake per workspace record) is ONE unit of work: the worker re-lists
                # everything anyway, so a second process would only race the first to the same batch.
                st.last_wake_at = now
                _say(f"[spawner] {agent}: wake coalesced (within {self.debounce_s}s)")
                return
            st.last_wake_at = now
            if self._live_workers() >= self.max_workers:
                st.queued_since = now
                self._queue.append(agent)
                _say(
                    f"[spawner] {agent}: all {self.max_workers} worker slots busy -> QUEUED "
                    f"(position {len(self._queue)}). Nothing is dropped.",
                )
                return
            self._start(st, trigger)

    def _live_workers(self) -> int:
        return sum(1 for s in self.state.values() if s.busy)

    def _lend_to(self) -> str | None:
        """The queued agent the ONE lent slot goes to now, or None. Caller holds the lock.

        A COORDINATOR THAT WAITS HOLDS THE SLOT ITS SUBTASK NEEDS. On a Solo place (SPAWN_MAX_WORKERS=1,
        the owner's number, unchanged by this) the agent it gave the work to stood in the queue behind
        it, the wait ran to its end and the subtask was cancelled, every time. While a running worker
        says it only waits (spawn_state.waiting_for), one more worker may run, and only the agent it
        waits for: every other queued agent still waits for an ordinary slot, in its order.

        ONE, and never more: max_workers + 1 processes is what was measured to fit the memory of every
        place size (2026-12-20). A worker in the lent slot is told so and gives no work of its own
        (workflow._NO_ROOM), so it cannot come to wait for a slot that does not exist."""
        if self._live_workers() != self.max_workers:
            return None  # an ordinary slot is free, or the lent one is in use
        for waiter in self.state.values():
            if not waiter.busy or not waiter.run_id:
                continue
            note = spawn_state.read_json(spawn_state.waiting_file(waiter.agent)) or {}
            if note.get("run_id") != waiter.run_id:
                continue  # none, or left by a run that was killed during its wait
            for agent in self._queue:
                if any(_same_agent(agent, str(name), waiter.agent) for name in note.get("agents") or []):
                    return agent
        return None

    def _start(self, st: AgentState, trigger: str, *, lent: bool = False) -> None:
        """Start one worker. Caller holds the lock."""
        run_id = f"{st.agent}-{int(time.time() * 1000):x}"
        st.lent = lent  # before the spawn: the worker's environment says it
        oom_kills = run_end.oom_kills()  # what the count was before this run (_end_code)
        try:
            proc = self._spawn(st.agent, run_id)
        except Exception as exc:  # noqa: BLE001 — surface it; do not silently stop serving the agent
            _say(f"[spawner] {st.agent}: SPAWN FAILED {type(exc).__name__}: {exc}")
            st.lent = False
            return
        st.proc, st.run_id, st.started_at, st.trigger = proc, run_id, time.monotonic(), trigger
        st.dirty = False
        st.runs += 1
        st.oom_kills = oom_kills
        pid_note = {"pid": proc.pid, "run_id": run_id, "started": _now(), "manager_pid": os.getpid()}
        _keep(f"{st.agent}: the pid file", lambda: spawn_state.write_json(spawn_state.pid_file(st.agent), pid_note))
        started = {
            "trigger": trigger,
            "started": _now(),
            "pid": proc.pid,
            "log": str(spawn_state.log_file(st.agent, run_id)),
            **({"lent_slot": True} if lent else {}),
        }
        _keep(f"{st.agent}: the audit record", lambda: spawn_state.merge_audit(st.agent, run_id, started))
        _say(f"[spawner] {st.agent}: run {run_id} started (pid {proc.pid}, trigger={trigger})")

    def run_timeout_for(self, agent: str) -> float | None:
        """How long ONE run of `agent` may take, in seconds; None when its crew declares no limit.

        ONE NUMBER FOR EVERY AGENT WAS WRONG (owner, 2026-10-11). The hour exists for a model stuck in
        a loop, where every further minute is paid for and nothing comes of it. It was also applied to
        an agent whose honest work is longer: a recorder's run is as long as the programme, and a film
        cut at the hour mark is the failure, not the guard. So the hour is the default, and a crew
        states its own with `RUN_TIMEOUT_S` (seconds, 0 for none). Read from the crew file through
        `agent_manifest`, never by importing it. An agent with no crew file here (its definition is on
        the node) has the default: the spawner cannot read a definition, and the node's roster row
        carries no such field yet.
        """
        m = agent_manifest.manifest_for(agent_manifest.agent_local_name(agent), self.root)
        return m.run_timeout(self.run_timeout_s) if m is not None else float(self.run_timeout_s)

    def _worker_env(self, agent: str, run_id: str) -> dict[str, str]:
        """The environment one worker starts in."""
        env = dict(os.environ)
        env["AIMEAT_SPAWN_RUN_ID"] = run_id
        env[spawn_state.SPAWN_AGENT_ENV] = agent  # so what the worker leaves for us is filed under our spelling
        env["AIMEAT_HOME"] = str(spawn_state.aimeat_home())
        env.pop(spawn_state.LENT_SLOT_ENV, None)
        st = self.state.get(agent)
        if st is not None and st.lent:
            env[spawn_state.LENT_SLOT_ENV] = "1"
        # The worker is told the limit it actually runs under (0 = none), so work that knows its own
        # length can refuse a job it would be ended in the middle of. Reading SPAWN_RUN_TIMEOUT_S in
        # the worker would not do: this spawner may have been started with --run-timeout instead, and
        # the agent may have a limit of its own.
        limit = self.run_timeout_for(agent)
        env["AIMEAT_SPAWN_RUN_TIMEOUT_S"] = "0" if limit is None else str(int(limit))
        # ...and WHEN it ends, as a wall-clock time, so a wait inside the run (a coordinator's
        # delegate_and_wait, workflow.py) can end before the run does instead of being killed with it.
        env.pop("AIMEAT_SPAWN_RUN_DEADLINE", None)
        if limit is not None:
            env["AIMEAT_SPAWN_RUN_DEADLINE"] = str(int(time.time() + limit))
        return env

    def _spawn(self, agent: str, run_id: str):
        if self.spawn_fn is not None:
            return self.spawn_fn(agent, run_id)
        if "pytest" in sys.modules:  # the same refusal tui.actions.start_fleet and stop_fleet make
            raise RuntimeError("refusing to spawn a real process under pytest — inject spawn_fn instead")
        env = self._worker_env(agent, run_id)
        # Keep the worker's console. A spawned run is over in seconds and its process is gone; if its
        # output went to DEVNULL the only record of WHAT HAPPENED would be an exit code, and "the task
        # did nothing" would be unanswerable after the fact.
        log = spawn_state.log_file(agent, run_id)
        log.parent.mkdir(parents=True, exist_ok=True)
        handle = open(log, "w", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(  # noqa: S603 — argv list, no shell; the command is ours, not config
            [sys.executable, "-m", "crewaimeat.run_once", agent, "--quiet"],
            cwd=str(self.root),
            env=env,
            # No stdin. A worker is never talked to, and an inherited console makes crewai's first-run
            # trace-consent prompt think it is interactive: it then holds the run up to 20 s for an
            # answer nobody can give (seen 2026-09-18 on a local probe; the prompt is in 1.15.18 too).
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
        )
        proc._crewaimeat_log = handle  # closed in _settle; a leaked handle would pin the file open
        return proc

    # --------------------------------------------------------------- reaper --- #
    def reap(self) -> None:
        """One pass: finish exited workers, kill overdue ones, fill free slots. Safe to call often.

        NOTHING THAT BLOCKS RUNS UNDER THE LOCK. Killing an overdue worker waits up to 20 s
        (terminate, grace, kill, wait); doing that while holding `_lock` would stall every wake thread
        for the same 20 s, and a manager that stops answering wakes is exactly the knot this run mode
        cannot afford. So the pass is three phases: decide under the lock, do the slow part outside it,
        settle under the lock again.
        """
        with self._lock:
            finished = []
            overdue = []
            for st in self.state.values():
                if not st.busy:
                    continue
                code = st.proc.poll()
                if code is None:
                    limit = self.run_timeout_for(st.agent)
                    if limit is not None and time.monotonic() - st.started_at > limit:
                        overdue.append(st)
                    continue
                finished.append((st, int(code)))

        for st in overdue:  # slow, outside the lock
            self._kill(st, f"exceeded {self.run_timeout_for(st.agent) or 0:.0f}s")

        # WHY IT ENDED, before the settling, which may start the next run of the same agent: a task has to
        # be failed while only the ended run can hold it.
        ends = {st.agent: end for st, code in finished if (end := self._end_code(st, code))}
        for agent, end in ends.items():
            self._fail_ended(self.state[agent], end)
        for st in overdue:
            if st.killed_last:  # the first timeout gets its one re-run (_settle), so its task stays open
                self._fail_ended(st, run_end.RUN_TIME_LIMIT)

        with self._lock:
            for st, code in finished:
                self._settle(st, code, killed=False, end=ends.get(st.agent))
            for st in overdue:
                if st.busy:
                    code = st.proc.poll()
                    self._settle(st, -1 if code is None else int(code), killed=True, end=run_end.RUN_TIME_LIMIT)
            self._drain_queue()

    def _end_code(self, st: AgentState, code: int) -> str | None:
        """The code for a worker that ended without us, when the computer is the reason (run_end)."""
        if code == run_end.EXIT_DISK_FULL:
            return run_end.RUN_DISK_FULL
        if code in run_end.SIGKILL_EXITS and run_end.ended_for_memory(code, st.oom_kills, run_end.oom_kills()):
            return run_end.RUN_OUT_OF_MEMORY
        # A worker that cannot write its own log cannot say why it ends: it exits 1, or 120 when the last
        # flush of its output fails.
        if code in (1, 120) and run_end.disk_is_full(spawn_state.aimeat_home()):
            return run_end.RUN_DISK_FULL
        return None

    def _fail_ended(self, st: AgentState, end: str) -> None:
        """Fail the tasks an ended run had started, with the code and what to do. Outside the lock.

        OFF UNLESS SPAWN_FAIL_ENDED_TASKS IS ON. Without it the task stays active on the node for a person
        to look at, as it always has. A person who rents the computer does not look into it, so there the
        task has to say what happened. It goes through `lifecycle.fail_open_tasks`, the path of a runtime
        that cannot start. The worker notes the tasks it starts in the audit record; a run that noted none
        was started for every task the node holds open, and none of them ran."""
        if self.stopping or st.agent in STOPPED_ON_NODE or not runtime_features.env_on(FAIL_ENDED_ENV):
            return
        run = spawn_state.read_json(spawn_state.audit_file(st.agent, st.run_id or "")) or {}
        noted = run.get("tasks")
        from crewaimeat.lifecycle import fail_open_tasks

        try:
            fail_open_tasks(
                self.call_fn or self._call_tool,
                st.agent,
                run_end.reason(end, self.run_timeout_for(st.agent)),
                message=run_end.message(end, self.run_timeout_for(st.agent)),
                only=set(noted) if isinstance(noted, list) and noted else None,
            )
        except Exception as exc:  # noqa: BLE001 — the audit record has the code, and the loop must go on
            _say(f"[spawner] {st.agent}: could not fail the task of run {st.run_id} ({exc!r}); it stays open")

    def _call_tool(self, agent: str, tool: str, args: dict) -> dict | None:
        """One node tool as `agent`, through the daemon. None when it was not answered or refused."""
        if "pytest" in sys.modules and not getattr(self, "_allow_http_in_tests", False):
            return None  # no live daemon from a test: inject call_fn
        port = self._serve_port()
        if port is None:
            return None
        import requests

        try:
            r = requests.post(
                f"http://127.0.0.1:{port}/local/call/{tool}", json=args, headers=self._daemon_headers(agent), timeout=20
            )
            body = r.json() or {}
        except Exception as exc:  # noqa: BLE001
            _say(f"[spawner] {agent}: {tool} was not answered ({exc!r})")
            return None
        if r.status_code != 200 or body.get("ok") is False:
            _say(f"[spawner] {agent}: {tool} refused HTTP {r.status_code} {r.text[:160]}")
            return None
        return body.get("data") or {}

    def _kill(self, st: AgentState, why: str) -> None:
        """Terminate a worker. Runs OUTSIDE the lock — it blocks for up to 20 s."""
        _say(f"[spawner] {st.agent}: run {st.run_id} {why} — terminating")
        try:
            st.proc.terminate()
            try:
                st.proc.wait(timeout=KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                st.proc.kill()
                st.proc.wait(timeout=KILL_GRACE_S)
        except Exception as exc:  # noqa: BLE001
            _say(f"[spawner] {st.agent}: kill failed ({exc!r})")
        # The caller settles it under the lock — this function must not touch shared state itself.

    def _settle(self, st: AgentState, code: int, *, killed: bool, end: str | None = None) -> None:
        """Record the ending and release the slot. Caller holds the lock. `end` is the run_end code when
        the computer, and not the agent, is the reason."""
        seconds = round(time.monotonic() - st.started_at, 1)
        run_id, agent = st.run_id, st.agent
        handle = getattr(st.proc, "_crewaimeat_log", None)
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        st.proc, st.run_id, st.last_exit, st.last_seconds = None, None, code, seconds
        st.lent = False
        for left in (spawn_state.pid_file(agent), spawn_state.waiting_file(agent)):
            try:
                left.unlink()
            except OSError:
                pass
        if run_id:
            fields = {"ended": _now(), "exit_code": code, "seconds": seconds, "killed": killed}
            if end:
                fields |= {"end_code": end, "end_reason": run_end.reason(end, self.run_timeout_for(agent))}
            _keep(f"{agent}: the audit record", lambda: spawn_state.merge_audit(agent, run_id, fields))
        note = (" KILLED" if killed else "") + (f" {end}" if end else "")
        _say(f"[spawner] {agent}: run {run_id} ended exit={code} in {seconds}s{note}")
        if code == 2:
            # The daemon's auth-failure exit. Re-running would hot-loop against a dead token.
            _say(
                f"[spawner] {agent}: token rejected (exit 2) — NOT re-spawning. Re-approve with "
                f"`npx aimeat@latest connect --agent {agent}`.",
            )
            st.dirty = False
            return
        if code == 3:
            # The node refused calls of that run for a missing permission (run_once's refused exit). A
            # wake that arrived while it ran would re-spawn it straight into the same refusal, and every
            # one of those runs is paid for: the permission is the owner's to give, not the runtime's to
            # wait out. The next genuine wake still starts a worker, so the agent comes back by itself
            # once the permission is given.
            _say(
                f"[spawner] {agent}: the node refused calls of that run (exit 3) — NOT re-running on its "
                f"own. The owner gives the missing permission in Profile > Agents > Manage access rights.",
            )
            st.dirty = False
            return
        if self.stopping:
            # A re-run would be ended with the spawner. The work is where the wake left it (on_wake).
            if st.dirty or killed:
                _say(f"[spawner] {agent}: the spawner is stopping -> not run again now, the work waits")
            st.dirty = False
            return
        if agent in STOPPED_ON_NODE:
            # STOPPED WHILE IT RAN. A wake held as `dirty`, or the re-run a killed run would get, is
            # work the owner has now said no to. Organisation node 2026-12-12: stopped at 08:50 UTC,
            # and at 09:05 this line still started the wake it had held from before the stop.
            if st.dirty or killed:
                _say(f"[spawner] {agent}: stopped on the node during the run -> nothing more is started")
            st.dirty = False
            st.killed_last = killed
            return
        if killed:
            # A wake during a run that was then KILLED does not buy a run of its own: the only re-run a
            # killed run gets is the one decided below. Without this the second kill kept the `dirty`
            # that wake had set and started a third run, then a fourth: on the organisation node
            # (4.-7.12.2026) every coordinator run was killed at the hour, a wake arrived during each
            # re-run, and one status-report task was given 76 times.
            st.dirty = False
        if killed and not st.killed_last:
            # A reaped worker leaves its task ACTIVE on the node, and the only thing that starts a
            # worker is a PUSH — which already happened, for the task that is still sitting there. So
            # without this the work waits for an unrelated event, indefinitely: on 2026-09-02 a worker
            # was killed at the hour mark and its task stayed active with nothing left to trigger it.
            # ONE retry, then stop: a run that times out twice is not transient, and re-spawning an
            # hour at a time forever is how a stuck agent becomes a bill.
            _say(f"[spawner] {agent}: run was killed — ONE re-run, then it waits for a person.")
            st.dirty = True
        st.killed_last = killed
        if st.dirty:
            st.dirty = False
            if self._live_workers() < self.max_workers:
                self._start(st, "dirty")
            else:
                st.queued_since = time.monotonic()
                self._queue.append(agent)

    def _drain_queue(self) -> None:
        """Give free slots to whoever has waited longest, and the lent slot to an agent a running worker
        waits for (_lend_to). Caller holds the lock."""
        while self._queue and not self.stopping:
            lent = None
            if self._live_workers() >= self.max_workers:
                lent = self._lend_to()
                if lent is None:
                    return
            agent = lent or self._queue[0]
            self._queue.remove(agent)
            st = self.state.get(agent)
            if st is None or st.busy:
                continue
            waited = round(time.monotonic() - st.queued_since, 1)
            st.queued_since = 0.0
            if agent in STOPPED_ON_NODE:
                st.dirty = False
                _say(f"[spawner] {agent}: stopped on the node while it waited {waited}s for a slot -> not started")
                continue
            if lent:
                _say(
                    f"[spawner] {agent}: a running worker stands still for it -> starting after {waited}s in one "
                    f"lent slot (over the {self.max_workers} of SPAWN_MAX_WORKERS)"
                )
            else:
                _say(f"[spawner] {agent}: slot free after {waited}s in queue -> starting")
            self._start(st, "queued", lent=bool(lent))

    # --------------------------------------------------------------- status --- #
    def snapshot(self) -> dict:
        with self._lock:
            return {
                "manager_pid": os.getpid(),
                "updated": _now(),
                "stopping": self.stopping,  # True while the running workers finish and nothing new starts
                "max_workers": self.max_workers,
                "live_workers": self._live_workers(),
                "lent_slot": next((a for a, s in self.state.items() if s.busy and s.lent), None),
                "queued": list(self._queue),
                "agents": {
                    a: {
                        "run_mode": "spawn",
                        "busy": s.busy,
                        "run_id": s.run_id,
                        "runs": s.runs,
                        "wakes": s.wakes,
                        "wakes_skipped": s.wakes_skipped,
                        "invokes": s.invokes,
                        "retired": s.retired,
                        "dirty": s.dirty,
                        "queued": bool(s.queued_since),
                        "last_exit": s.last_exit,
                        "last_seconds": s.last_seconds,
                        "seconds_running": round(time.monotonic() - s.started_at, 1) if s.busy else None,
                    }
                    for a, s in self.state.items()
                    if not s.retired
                },
            }

    def write_status(self) -> None:
        """The heartbeat that health and the TUI read."""
        _keep("the status file", lambda: spawn_state.write_json(spawn_state.status_file(), self.snapshot()))

    def sweep_orphans(self) -> list[str]:
        """Kill workers left behind by a dead manager, and clear their pidfiles.

        A worker whose manager is gone answers to nobody: nothing will reap it, time it out, or notice
        it finished. Run at startup, before parking, so a crashed spawner cannot leak processes.
        """
        killed: list[str] = []
        rdir = spawn_state.running_dir()
        if not rdir.is_dir():
            return killed
        for pf in sorted(rdir.glob("*.pid")):
            doc = spawn_state.read_json(pf) or {}
            pid, mgr = doc.get("pid"), doc.get("manager_pid")
            if not isinstance(pid, int):
                pf.unlink(missing_ok=True)
                continue
            if not spawn_state.pid_alive(pid):
                pf.unlink(missing_ok=True)
                continue
            if isinstance(mgr, int) and spawn_state.pid_alive(mgr) and mgr != os.getpid():
                _say(f"[spawner] {pf.stem}: worker pid {pid} has live manager {mgr} — leaving it")
                continue
            _say(f"[spawner] {pf.stem}: ORPHAN worker pid {pid} (manager {mgr} gone) — terminating")
            _terminate_pid(pid)
            killed.append(f"{pf.stem}:{pid}")
            pf.unlink(missing_ok=True)
        return killed

    # --------------------------------------------------------------- roster --- #
    def _ensure_agent(self, agent: str) -> bool:
        """Start serving `agent` if we are not already. Returns True when it is newly started."""
        with self._lock:
            st = self.state.get(agent)
            if st is not None and not st.retired:
                return False
            self.state[agent] = AgentState(agent)
        threads = [
            threading.Thread(target=self._wake_loop, args=(agent,), name=f"wake:{agent}", daemon=True),
            threading.Thread(target=self._invoke_loop, args=(agent,), name=f"invoke:{agent}", daemon=True),
            threading.Thread(target=self._work_poll_loop, args=(agent,), name=f"poll:{agent}", daemon=True),
        ]
        self._threads[agent] = threads
        for t in threads:
            t.start()
        return True

    def _retire_agent(self, agent: str) -> None:
        """Stop serving `agent`. Its three loops exit after the park in flight (<=25 s) because each
        one serves the AgentState it was born with and this marks that object retired; a RUNNING
        worker is left alone — the agent left the roster, its work did not stop being work."""
        with self._lock:
            st = self.state.get(agent)
            if st is None or st.retired:
                return
            st.retired = True
            if agent in self._queue:
                self._queue.remove(agent)
            if agent not in self._departed:
                self._departed.append(agent)
        _say(f"[spawner] {agent}: left the roster — no longer parking for it")

    def forget_departed(self) -> None:
        """Remove the runtime's own files of an agent that left the roster BECAUSE THE NODE DELETED IT.

        The connector removes the credential by itself when the node deletes an agent; what the
        runtime filed for it stayed for good: a start lock, the README cache, the onboarding marker,
        a pid file, and the audit record and log of every run. Measured 2026-10-12 (viive-testi):
        seven files, and nothing that would ever remove them.

        LEAVING THE ROSTER IS NOT BEING DELETED. An agent leaves when its owner moves it to another
        computer, changes how it runs, or the daemon lets go of it for a moment. What tells them
        apart is the node's own reason, and THE DAEMON HOLDS IT: it writes down each agent that left
        on the node's word, 'moved' or 'deleted', and answers it on loopback (`GET /local/departed`,
        aimeat-protocol 07c9090aa). So nothing is asked of the node: a record that says 'deleted'
        removes the files, one that says 'moved' removes nothing, and so does no record at all (a
        changed run mode, a deactivated account, a daemon that lost the agent for a moment).

        That reading works where asking the node could not: with the node unreachable, and when the
        agent that left was its owner's last one here, so that no caller was left to ask with.

        A DAEMON OLDER THAN THE ROUTE ANSWERS 404, and only then is the node asked instead, the way
        `retire --forget` asks it (as a neighbour of the same owner, never as the agent itself):
        does it still list this agent? Only a plain "no" removes anything. A daemon that does not
        answer at all is asked again later; nothing is removed on its silence.

        A worker still running is waited for: its ending is settled first (the pid file goes then),
        and its log is not pulled from under it. An agent back on the roster is no longer departed.
        """
        if self._departed and time.monotonic() < self._departed_retry_at:
            return
        with self._lock:
            waiting, self._departed = self._departed, []
            ready: list[str] = []
            for agent in waiting:
                st = self.state.get(agent)
                if st is not None and not st.retired:
                    continue  # it joined again
                if st is not None and st.busy:
                    self._departed.append(agent)  # read the reason when its worker has ended
                    continue
                ready.append(agent)
        if not ready:
            return
        read = (
            self.departed_fn if self.departed_fn is not None else (daemon_departed if self.roster_fn is None else None)
        )
        records = read() if read is not None else DEPARTED_UNSUPPORTED
        if records is None:  # the daemon did not answer: these wait, and it is asked again, not hammered
            with self._lock:
                self._departed = ready + self._departed
            self._departed_retry_at = time.monotonic() + REFUSED_BACKOFF_S
            return
        if records is DEPARTED_UNSUPPORTED:
            self._forget_by_asking_the_node(ready)
            return
        again: list[str] = []
        for agent in ready:
            reason = departure_reason(records, agent)
            if reason is None:
                # NO RECORD YET IS NOT NO RECORD. The roster can say an agent is gone a moment before
                # the daemon has written down why (the frame and the roster read travel separately),
                # so it is looked up twice more, a back-off apart, before it is left alone.
                looks = self._departed_looks.get(agent, 0) + 1
                if looks <= DEPARTED_LOOKS:
                    self._departed_looks[agent] = looks
                    again.append(agent)
                else:
                    self._departed_looks.pop(agent, None)
                continue
            self._departed_looks.pop(agent, None)
            if reason == "deleted":
                self._remove_runtime_files(agent, "deleted on the node, as the connector recorded")
            else:
                _say(f"[spawner] {agent}: moved to another connector — its local files stay")
        if again:
            with self._lock:
                self._departed = again + self._departed
            self._departed_retry_at = time.monotonic() + REFUSED_BACKOFF_S

    def _forget_by_asking_the_node(self, ready: list[str]) -> None:
        """The same decision for a daemon that has no `/local/departed`: ask the node, once per agent."""
        ask = self.gone_fn if self.gone_fn is not None else (node_still_lists if self.roster_fn is None else None)
        if ask is None:
            return
        for agent in ready:  # the node call and the deleting both block: outside the lock
            try:
                listed, why = ask(agent)
            except Exception as exc:  # noqa: BLE001 — a question that failed is a question unanswered
                listed, why = None, f"the node could not be asked ({exc!r})"
            if listed is not False:
                if listed is None:
                    _say(f"[spawner] {agent}: its local files stay — {why}")
                continue
            self._remove_runtime_files(agent, "deleted on the node")

    def _remove_runtime_files(self, agent: str, why: str) -> None:
        from crewaimeat import agent_files

        removed, running, failed = agent_files.remove(self.root, agent_files.runtime_files(self.root, [agent]))
        parts = [f"removed {len(removed)} local file(s)" + (f": {', '.join(removed)}" if removed else "")]
        if running:
            parts.append("left in place: " + "; ".join(running))
        if failed:
            parts.append("could NOT delete: " + "; ".join(failed))
        _say(f"[spawner] {agent}: {why} — " + "; ".join(parts))

    def forget_deleted_while_away(self) -> None:
        """At start: remove the runtime's files of every agent the node deleted while no spawner ran.

        The node says why an agent left once, and the daemon keeps that on disk for exactly this: a
        runtime that was not running then. An agent this spawner serves now is never touched (the
        daemon does not report an identity it carries again, and this checks its own roster too).
        A daemon without the route, or one that does not answer, changes nothing here.
        """
        read = (
            self.departed_fn if self.departed_fn is not None else (daemon_departed if self.roster_fn is None else None)
        )
        records = read() if read is not None else None
        if not isinstance(records, dict):
            return
        from crewaimeat import agent_files

        serving = {a for a, st in self.state.items() if not st.retired}
        for gaii, record in records.items():
            if record.get("reason") != "deleted" or gaii in serving:
                continue
            if agent_files.runtime_files(self.root, [gaii]):
                self._remove_runtime_files(gaii, "deleted on the node while this spawner was not running")

    def refresh_roster(self) -> None:
        """Re-read the roster and start/stop parks to match it.

        THE AGENT SET CHANGES UNDER US. The node's basic-agents button enrols new agents into a
        running daemon without a restart, so a roster read once at startup would never serve them.
        Adding one starts its two parks; the others are not touched.
        """
        current = {a for a, st in self.state.items() if not st.retired}
        unread: set[str] = set()
        try:
            wanted = list(self.roster_fn()) if self.roster_fn else discover_agents(self.root)
        except RosterUnreadable as exc:
            # A roster we could not READ is not a roster that is EMPTY. Treating the two alike retired
            # every agent on every blip -- measured 2026-09-14: nine times in thirty hours, once while
            # julkaisu-toimittaja was mid-run, and because a re-join replaces the AgentState the
            # supervisor loop never saw that worker end: its audit kept `ended: None` and the wake
            # queued behind it was lost. So an owner we could not ask keeps exactly what it had, and an
            # owner that DID answer is still followed, additions and removals both.
            kept = {a for a in current if "*" in exc.owners or _gaii_owner(a) in exc.owners or _gaii_owner(a) is None}
            # WHAT THIS CONNECTOR NO LONGER HOLDS IS KNOWN WITHOUT THE NODE. "Keep what it had" is for
            # what could not be asked; whether the daemon carries an agent can be, on loopback. An
            # agent it has dropped, or whose credential the node refused, cannot run here whatever the
            # roster says, and when it was the home's last working agent the roster cannot be read at
            # all any more. Measured 2026-10-11: the last two agents of a home were moved away, the
            # only one left was refused, and the park on a moved agent was refused every 11 s with
            # nothing able to end it. A daemon that does not answer (None) changes nothing.
            held = daemon_identities() if self.roster_fn is None else None
            if held is not None:
                gone = {a for a in kept if held.get(a, REFUSED) == REFUSED}
                if gone:
                    _note_once(
                        f"{len(gone)} agent(s) this connector no longer carries, let go while the node "
                        f"could not be asked: {_some(sorted(gone))}",
                        key="roster-gone",
                    )
                kept -= gone
            wanted = sorted(set(exc.agents) | kept)
            unread = set(exc.owners)
            _note_once(
                f"keeping {len(kept)} agent(s) of {', '.join(sorted(exc.owners))} until the node answers",
                key="roster-kept",
            )
        except Exception as exc:  # noqa: BLE001 — a bad roster read must not stop the ones we serve
            _say(f"[spawner] roster refresh failed ({exc!r}); keeping the current set")
            return
        else:
            _LAST_NOTE.pop("roster-kept", None)
        if self.roster_fn is None:
            # Only a roster the NODE gave is written down: `roster_fn` is a seam, and a list somebody
            # made up has no business in a connector home.
            _keep_roster(wanted, unread)
        for agent in sorted(set(wanted) - current):
            if self._ensure_agent(agent):
                _say(f"[spawner] {agent}: joined the roster — parking for it now")
        for agent in sorted(current - set(wanted)):
            self._retire_agent(agent)

    def roster_due(self, next_roster: float, last_roster: float) -> bool:
        """Read the roster now? At its regular turn, or sooner: when a park was refused, or when the
        daemon began to carry an identity it did not carry before.

        The early read after a refusal is paced by the refusal's own back-off: a roster that keeps
        listing an agent this daemon will not serve (a fault, not a move) costs one extra read per
        `REFUSED_BACKOFF_S` however many agents are refused, never one per refusal. A newly attached
        identity needs no pacing of its own: it is an edge, raised once per identity that appears.
        """
        now = time.monotonic()
        return (
            now >= next_roster
            or self._attached.is_set()
            or (self._roster_asked.is_set() and now - last_roster >= REFUSED_BACKOFF_S)
        )

    def daemon_attached_someone(self) -> bool:
        """True when the daemon carries an identity now that it did not at the last look.

        THE DAEMON KNOWS OF A NEW AGENT BEFORE THE ROSTER'S TURN COMES. The node enrols an agent into
        the running daemon the moment its owner approves it; this spawner then learned of it only at
        its next roster read, up to 30 s later (25 s on production 2026-10-12, between the approval
        and "joined the roster"). Reading the roster more often would poll the NODE for every home,
        all day, to save seconds on a rare event. The daemon's own status is loopback and reaches no
        node, so it is what is watched, and one roster read follows a change.

        The first look only takes stock: the roster was read a moment before. An identity the node
        refuses (`auth_failed`) is not carried, so it raises nothing; a daemon that does not answer
        leaves what was known as it was.
        """
        held = daemon_identities()
        if held is None:
            return False
        live = {identity for identity, transport in held.items() if transport != REFUSED}
        known, self._daemon_held = self._daemon_held, live
        return known is not None and bool(live - known)

    def publish_offers_at_start(self) -> list[str]:
        """Hand every crew-file agent this spawner serves to ONE offers publish pass. Returns them.

        A spawn-mode agent publishes its offers at its own worker's start, so a changed offer of an
        agent nobody wakes never reached the node: on 2026-10-16 julkaisu-toimittaja's new offer was
        missing after a fleet restart and the workflow step naming it was refused. The pass publishes
        only what differs from the node's copy (offers.publish_changed). It runs in a process of its
        own because building an offer imports crewai, and it starts no worker. A node-defined agent has
        no crew file to build an offer from, and a parked crew advertises nothing. Never raises: a
        pass that cannot start is said once and the spawner goes on.
        """
        agents = []
        for agent in sorted(a for a, st in self.state.items() if not st.retired):
            man = agent_manifest.manifest_for(agent_manifest.agent_local_name(agent), self.root)
            if man is not None and man.live:
                agents.append(agent)
        if not agents:
            return []
        try:
            (self.offers_fn or launch_offer_publish)(self.root, agents)
        except Exception as exc:  # noqa: BLE001 — offers are a description of the agents, not their work
            _say(f"[spawner] the offers publish pass did not start ({exc!r}); offers publish at each worker's start")
            return []
        _say(f"[spawner] offers: checking {len(agents)} crew-file agent(s) against the node, publishing what changed")
        return agents

    def declares_records(self, agent: str, daemon: object) -> bool | None:
        """Whether `agent` is woken by workspace records, by its own declaration. None = not known.

        A crew file answers statically and costs nothing. A crew defined on the node (no crew file, or
        one that says CREW_DEF_SOURCE = "node") answers with its `crews.registry.<agent>`, read through
        the daemon as the agent itself, ONCE per connector start: this is asked every few seconds for
        every parked agent the daemon holds no space for, and a definition changes far less often.
        """
        cached = self._declared.get(agent)
        if cached is not None and cached[0] == daemon:
            return cached[1]
        man = agent_manifest.manifest_for(agent_manifest.agent_local_name(agent), self.root)
        if man is not None and man.record_spaces is not None:
            answer: bool | None = man.record_spaces
        else:
            doc = (self.definition_fn or read_definition)(agent)
            answer = None if doc is None else agent_manifest.doc_declares_records(doc)
        self._declared[agent] = (daemon, answer)
        return answer

    def start_unsubscribed(self) -> list[str]:
        """Start one worker for each agent whose record spaces the connector does not hold. Returns
        the agents started.

        A RECORD SUBSCRIPTION IS MADE BY A WORKER AND KEPT BY THE CONNECTOR, IN MEMORY. So an agent
        that is woken by workspace records hears nothing after the connector restarts, and nothing
        before its first run on a computer (a new agent whose approval started no run, an agent the
        owner moved here). No push can announce that: the push is what is missing. Measured on a
        local node 2026-10-12: the daemon's status read `subscriptions: 0` after a restart, a record
        was published, and no worker started.

        The daemon's status is loopback and reaches no node. An agent the daemon holds no record
        space for is started when ONE of these says it watches records:
          - what it DECLARES: its crew file (`Manifest.record_spaces`, read statically), else its
            definition on the node (`crews.registry.<agent>`, read once per connector start);
          - the note its last worker left (`spawn_state.subscribed_file`): the spaces it asked for.
        An agent that declares nothing and left no note, and whose definition could not be read, is
        started too: it has not run here, and only a run can find out.

        WHY THE DECLARATION AND NOT ONLY THE NOTE. The note is written by a worker, and only a
        subscription makes a worker start for a record. So an agent with a crew file that had not run
        since the notes arrived was never subscribed and never ran again: web-researcher and
        cadence-followup on this machine, 2026-10-16 (a republished market-scan request started no
        worker; web-researcher's last run was 2026-09-06). An agent without records is never started
        here, so approving a tasks-only agent costs no worker.

        ONCE PER AGENT PER CONNECTOR START. A worker that cannot subscribe (a definition that does
        not load, a space the node refuses, no workspace to watch yet) leaves the daemon at zero, and
        without the limit that would be a new worker every few seconds for a fault no run can mend.
        """
        seen = (self.subscriptions_fn or daemon_subscriptions)()
        if seen is None:
            return []  # the daemon could not be asked: nothing is known, so nothing is started
        daemon, held = seen
        started: list[str] = []
        for agent, st in list(self.state.items()):
            if st.retired or st.busy or agent in STOPPED_ON_NODE or self._record_runs.get(agent) == daemon:
                continue
            holds = held.get(agent)
            if holds is None or holds > 0:
                continue  # not carried by this daemon (or no count reported), or already subscribed
            note = spawn_state.read_json(spawn_state.subscribed_file(agent))
            wants = len((note or {}).get("spaces") or [])
            declares = None if wants else self.declares_records(agent, daemon)
            if wants:
                why = f"the connector holds none of its {wants} record space(s)"
            elif declares:
                why = "it declares record spaces and the connector holds none of them"
            elif declares is None and note is None:
                why = "it has not run on this computer yet, and its definition could not be read"
            else:
                continue  # it watches no records
            self._record_runs[agent] = daemon
            _say(f"[spawner] {agent}: {why} — starting a worker, which subscribes and reads what it missed")
            self.on_wake(agent, trigger="records")
            started.append(agent)
        return started

    # ----------------------------------------------------------------- run --- #
    def serve_forever(self) -> int:
        """Serve until SIGTERM or Ctrl+C, then stop in order: no new worker, the running ones get
        `stop_grace_s` seconds to finish, what is left is ended. Returns 0."""
        give_back = self._stop_on_sigterm()
        try:
            self._serve()
        except KeyboardInterrupt:
            pass
        finally:
            _say(
                f"[spawner] stopping: no new worker is started, {self._live_workers()} running worker(s) "
                f"have {self.stop_grace_s:.0f}s to finish"
            )
            self.stopping = True
            self._stop.set()
            self._shutdown()
            give_back()
        return 0

    def _stop_on_sigterm(self) -> Callable[[], None]:
        """Make SIGTERM stop the spawner the way Ctrl+C does. Returns the call that puts the previous
        handler back.

        SIGTERM is how a container and a service manager stop a program, and its default ends the
        process on the spot, with its workers left behind. A handler can be set in the main thread only;
        elsewhere the owner of the main thread decides about signals.

        The handler runs between two instructions of the main thread, which may hold `_lock` or be in the
        middle of starting a worker. So it sets a flag, and it raises only while the loop does nothing but
        wait (`_waiting`)."""
        if not hasattr(signal, "SIGTERM") or threading.current_thread() is not threading.main_thread():
            return lambda: None

        def on_sigterm(_signum, _frame) -> None:
            self.stopping = True
            if self._may_interrupt:
                self._may_interrupt = False
                raise KeyboardInterrupt

        previous = signal.signal(signal.SIGTERM, on_sigterm)
        # None: the handler was not set from Python and cannot be given back from here.
        return lambda: signal.signal(signal.SIGTERM, previous if previous is not None else signal.SIG_DFL)

    @contextmanager
    def _waiting(self) -> Iterator[None]:
        """A part of the main loop that a stop may end at once: a pause, or a read from the network."""
        self._may_interrupt = True
        try:
            if self.stopping:  # the signal came just before this
                raise KeyboardInterrupt
            yield
        finally:
            self._may_interrupt = False

    def _serve(self) -> None:
        self.sweep_orphans()
        for agent in list(self.state):
            self.state.pop(agent)
        with self._waiting():
            self.refresh_roster()
        for agent in self.agents:  # an explicit --agents list is served even if discovery missed it
            self._ensure_agent(agent)
        live = sorted(a for a, st in self.state.items() if not st.retired)
        own = {a: self.run_timeout_for(a) for a in live}
        own_limits = ", ".join(
            f"{agent_manifest.agent_local_name(a)} {'none' if v is None else f'{v:.0f}s'}"
            for a, v in own.items()
            if v != float(self.run_timeout_s)
        )
        _say(
            f"[spawner] parked on {len(live)} agent(s): {', '.join(live) or '(none yet)'} "
            f"(max {self.max_workers} concurrent workers, run timeout {self.run_timeout_s}s"
            f"{f' except {own_limits}' if own_limits else ''}, "
            f"roster re-read every {self.roster_interval_s:.0f}s)",
        )
        for line in policy_lines(self.root):
            _say(line)
        self.forget_deleted_while_away()
        self.publish_offers_at_start()
        self.start_retention()
        next_roster = time.monotonic() + self.roster_interval_s
        last_roster = time.monotonic()
        next_attach_look = 0.0  # the first look takes stock of what the daemon carries now
        while not self._stop.is_set() and not self.stopping:
            self.reap()
            if self.roster_fn is None and time.monotonic() >= next_attach_look:
                next_attach_look = time.monotonic() + ATTACH_WATCH_S
                if self.daemon_attached_someone():
                    self._attached.set()
                self.start_unsubscribed()
            if self.roster_due(next_roster, last_roster):
                self._roster_asked.clear()
                self._attached.clear()
                with self._waiting():
                    self.refresh_roster()
                last_roster = time.monotonic()
                next_roster = last_roster + self.roster_interval_s
            if self._departed:
                self.forget_departed()
            self.write_status()
            with self._waiting():
                time.sleep(STATUS_INTERVAL_S)

    def start_retention(self) -> threading.Thread:
        """Remove run logs and audit records older than their retention, now and once a day, in a
        thread of its own so a slow disk never holds a wake (crewaimeat.spawn_retention)."""
        thread = threading.Thread(
            target=spawn_retention.loop,
            args=(self._stop, self.running_runs, _say),
            name="retention",
            daemon=True,
        )
        thread.start()
        return thread

    def running_runs(self) -> list[tuple[str, str]]:
        """(agent, run_id) of every worker this spawner is running now: their files are never removed."""
        with self._lock:
            return [(st.agent, st.run_id) for st in self.state.values() if st.busy and st.run_id]

    def _shutdown(self) -> None:
        deadline = time.monotonic() + self.stop_grace_s
        while True:
            self.reap()
            with self._lock:
                if self._live_workers() == 0:
                    break
            if time.monotonic() >= deadline:
                break
            # A drain may be long, and a reader calls an old heartbeat a dead spawner.
            self.write_status()
            time.sleep(DRAIN_INTERVAL_S)
        stuck = [st for st in self.state.values() if st.busy]
        for st in stuck:  # all of them first, so that their exits overlap instead of adding up
            try:
                st.proc.terminate()
            except Exception as exc:  # noqa: BLE001 — _kill below tries again and says why
                _say(f"[spawner] {st.agent}: terminate failed ({exc!r})")
        for st in stuck:  # blocking, so outside the lock (see reap)
            self._kill(st, f"still works {self.stop_grace_s:.0f}s after the stop")
        with self._lock:
            for st in stuck:
                if st.busy:
                    code = st.proc.poll()
                    self._settle(st, -1 if code is None else int(code), killed=True)
        try:
            spawn_state.status_file().unlink()
        except OSError:
            pass


def _terminate_pid(pid: int) -> None:
    """Kill a process TREE we did not spawn (a uv -> venv-shim -> python chain, on Windows)."""
    try:
        if os.name == "nt":
            subprocess.run(  # noqa: S603,S607 — fixed argv, no shell
                ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=20, check=False
            )
        else:
            os.kill(pid, 15)
    except Exception as exc:  # noqa: BLE001
        _say(f"[spawner] could not terminate pid {pid} ({exc!r})")


def _serve_doc() -> dict:
    return spawn_state.read_json(spawn_state.aimeat_home() / "serve.json") or {}


def local_spawn_agents(root: Path) -> list[str]:
    """Live crews in THIS repo declaring RUN_MODE = "spawn"."""
    return sorted(
        m.agent
        for m in agent_manifest.all_manifests(root, refresh=True)
        if m.live and m.agent and m.effective_run_mode == agent_manifest.RUN_SPAWN
    )


def policy_lines(root: Path) -> list[str]:
    """What the owner of this computer switched off, one line per setting; empty when nothing is.

    A name in CREW_TOOLS_DENY that is no tool is said: a spelling mistake leaves the tool open."""
    from crewaimeat import agent_scopes

    lines = []
    denied = sorted(runtime_features.denied_tools())
    if denied:
        unknown = [t for t in denied if t not in agent_scopes.SELECTOR_NEEDS and agent_scopes.tool_need(t) is None]
        lines.append(
            f"[spawner] tools switched off on this computer ({runtime_features.TOOLS_DENY_ENV}): {', '.join(denied)}"
            + (f". WARNING, no tool: {', '.join(unknown)}" if unknown else "")
        )
    if runtime_features.definitions_only():
        files = sorted(p.name for p in agent_manifest.ignored_crew_files(root).values())
        lines.append(
            f"[spawner] only definitions from the node run here ({runtime_features.DEFINITIONS_ONLY_ENV}); "
            f"crew files not started: {', '.join(files) or 'none'}"
        )
    return lines


def _keep_roster(agents: list[str], unread: set[str]) -> None:
    """Write the roster down where it survives the spawner stopping — see `spawn_state.roster_file`.

    Best-effort in the one way that is safe: a write that fails is said once per change and serving
    goes on. The agents this spawner parks on do not depend on the file; doctor's reading of them does.
    """
    try:
        spawn_state.write_json(
            spawn_state.roster_file(),
            {"read_at": _now(), "agents": sorted(set(agents)), "unread_owners": sorted(unread)},
        )
        _LAST_NOTE.pop("roster-file", None)
    except OSError as exc:
        _note_once(f"could not keep the roster at {spawn_state.roster_file()} ({exc!r})", key="roster-file")


class RosterUnreadable(RuntimeError):
    """The node's roster could not be read for some owner — which is NOT the same as an empty roster.

    `agents` is what the owners that DID answer listed; `owners` is who could not be asked ("*" when
    no owner could even be named, e.g. serve.json has no port). The caller keeps what those owners had.
    """

    def __init__(self, note: str, agents: list[str], owners: set[str]):
        super().__init__(note)
        self.note, self.agents, self.owners = note, agents, owners


def _gaii_owner(identity: str) -> str | None:
    """`owner` out of `<agent>#<owner>@<node>`; None for a bare name, which names no owner at all."""
    if "#" not in identity:
        return None
    return identity.split("#", 1)[1].split("@", 1)[0] or None


def _roster_rows(resp) -> tuple[list | None, str | None]:
    """`(rows, None)` for a well-formed answer, `(None, why)` for anything else — said by SHAPE.

    The old one-liner `((resp.json() or {}).get("data") or {}).get("agents")` turned different faults
    into one empty list or a bare `AttributeError`: a refusal (403 with an error body and no `data`)
    read as "this owner has no spawn agents", and a body of the wrong shape surfaced as
    `unreadable (AttributeError)` twice on 2026-09-14 with nothing to say what had come back.
    """
    status = getattr(resp, "status_code", None)
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 — not JSON is a finding, reported with the text itself
        text = str(getattr(resp, "text", ""))[:80].replace("\n", " ")
        return None, f"HTTP {status}, body is not JSON: {text!r}"
    if status != 200:
        err = body.get("error") if isinstance(body, dict) else None
        code = (err.get("code") if isinstance(err, dict) else err) or ""
        return None, f"HTTP {status} {code}".strip()
    if not isinstance(body, dict):
        return None, f"body is a {type(body).__name__}, not an object"
    data = body.get("data")
    if not isinstance(data, dict):
        return None, f"`data` is a {type(data).__name__}, not an object"
    rows = data.get("agents")
    if rows is None:
        return [], None
    if not isinstance(rows, list):
        return None, f"`data.agents` is a {type(rows).__name__}, not a list"
    return rows, None


def _join_notes(notes: list[str], agents: list[str]) -> str | None:
    return "; ".join(notes) + " — local crews only" if notes and not agents else ("; ".join(notes) or None)


def read_node_roster(run_mode: str = agent_manifest.RUN_SPAWN) -> tuple[list[str], list[str], set[str]]:
    """`(agents, notes, unreadable_owners)` — the roster, and WHO could not be asked. The answer of a
    read that reached the node is a `RosterRead`, which also says where the node places each agent.

    `run_mode` is which half is asked for: the spawner reads `spawn`, the fleet host reads `resident`
    for the agents that have only a definition on the node. One reader, so the two runtimes cannot
    come to different answers about the same rows.

    ONE CALL PER OWNER, and the identity is the GAII, not the name. Both follow from one connector
    home now serving more than one owner:

    * `GET /v1/agents` is owner-scoped — asked as one of alice's agents it returns alice's and only
      alice's — so a single call would quietly serve half the daemon.
    * the same NAME exists under both owners, and the daemon REFUSES a shared bare name (measured:
      400 UNKNOWN_AGENT naming both GAIIs). A roster of names could not be parked on at all.

    The node filters server-side (`?run_mode=spawn`), so the 30-second refresh asks for the handful
    it wants instead of fetching everything and sorting it out here.

    THE OWNER'S LIST, NOT THIS COMPUTER'S. The node answers with every agent of the owner in that run
    mode, whichever connector holds its key. `carried_here` cuts it down to this one.
    """
    doc = _serve_doc()
    port = doc.get("port")
    if not isinstance(port, int):
        return [], ["no serve daemon in serve.json — node roster skipped"], {"*"}
    callers = _owner_callers(doc)
    if not callers:
        return [], ["serve.json names no agents — node roster skipped"], {"*"}

    out: list[str] = []
    notes: list[str] = []
    unreadable: set[str] = set()
    placed: dict[str, str | None] = {}
    stopped: set[str] = set()
    for owner, candidates in sorted(callers.items()):
        if not candidates:
            notes.append(f"{owner}: no agent on this connector holds a credential the node accepts")
            unreadable.add(owner)
            continue
        try:
            resp = _ask_node_as(doc, candidates, "/v1/agents", {"run_mode": run_mode})
        except Exception as exc:  # noqa: BLE001 — an unreachable node must not empty the roster
            notes.append(f"{owner}: unreadable ({type(exc).__name__})")
            unreadable.add(owner)
            continue
        rows, problem = _roster_rows(resp)
        if rows is None:
            notes.append(f"{owner}: unreadable ({problem})")
            unreadable.add(owner)
            continue
        picked_rows = [
            r
            for r in rows
            if isinstance(r, dict)
            and (r.get("gaii") or r.get("name"))
            and agent_manifest.normalise_run_mode(r.get("run_mode") or r.get("runMode")) == run_mode
        ]
        if rows and not picked_rows:
            # An unknown query parameter is IGNORED, not refused, so a node that does not know this
            # filter answers with every agent it has. Taking that on trust would put the whole fleet
            # in spawn mode, so every row is re-checked and an unhonoured filter serves nothing.
            notes.append(f"{owner}: {len(rows)} agent(s), none marked run_mode={run_mode}")
            continue
        for r in picked_rows:
            identity = str(r.get("gaii") or r.get("name"))
            out.append(identity)
            if "install_id" in r:  # the key is there on every row of a node that sends it, null or not
                placed[identity] = str(r["install_id"]) if r["install_id"] else None
            if r.get("stopped") is True:
                stopped.add(identity)
    return RosterRead(sorted(set(out)), notes, unreadable, placed or None, stopped)


class RosterRead(tuple):
    """`(agents, notes, unreadable_owners)` exactly as before, and beside it `.placed`.

    `placed` is `{identity: install_id}` — the connector the NODE says holds each agent, or the one
    the agent waits for, None for an agent it places nowhere. The rows carry it from aimeat-protocol
    17b6e20aa on (`install_id` on `GET /v1/agents`). `placed` is None when no row carried the field:
    an older node, and then `carried_here` asks the connector list instead.

    `stopped` is the identities whose row says `stopped: true`: the owner stopped the agent on the
    node (POST /v1/agents/{name}/stop). They stay in `agents` — a stopped agent is still this
    connector's agent — and the node itself gives them no new work and does not wake them.

    A tuple of three with attributes, not more elements: every caller and every test double
    unpacks three, and a plain tuple standing in for this simply has no `placed` or `stopped`.
    """

    placed: dict[str, str | None] | None = None
    stopped: frozenset[str] = frozenset()

    def __new__(cls, agents: list[str], notes: list[str], unreadable: set[str], placed=None, stopped=()):
        self = super().__new__(cls, (agents, notes, unreadable))
        self.placed = placed
        self.stopped = frozenset(stopped)
        return self


CALLER_TRIES = 3  # how many of an owner's agents are asked to carry one read before it counts as failed


def _owner_callers(doc: dict) -> dict[str, list[str]]:
    """`{owner: [identity, ...]}` — every agent of each owner this daemon carries, in serve.json order.

    A node read is made AS one of the owner's agents (the listing is owner-scoped), and any of them
    will do — as long as its credential works.

    AN AGENT THE DAEMON ALREADY CALLS REFUSED IS NEVER THE CALLER. A call made as such an agent is
    not free and cannot succeed: the connector signs and sends a new token request for it every
    time, and answers 502. Measured 2026-10-11 with an agent moved while its connector was down: it
    was first in serve.json, so every roster read went out as that agent first, and the connector
    logged a fresh refusal every 30 seconds — the repeat was ours.

    An owner whose agents here are ALL refused is in the answer with an empty list: the owner is
    known, and nobody can ask for them. The reader says so and makes no call.

    THE COMPUTER'S CONNECTOR ANCHOR ASKS FIRST. It exists to hold the connection and read the owner's
    agent list (scopes agent:enrol and agent:read, nothing else; crewaimeat._home, ANCHOR_MARK), while
    an agent may lack agent:read, and only the first `CALLER_TRIES` candidates are ever asked. So the
    owner's anchor leads the list and the agents follow in serve.json order, as before; a home with
    no anchor reads exactly as it did.
    """
    from crewaimeat._home import anchor_names

    anchored = anchor_names(spawn_state.aimeat_home(), doc)
    leads: dict[str, list[str]] = {}
    rest: dict[str, list[str]] = {}
    for a in doc.get("agents") or []:
        owner, ident = a.get("owner"), (a.get("gaii") or a.get("agent"))
        if owner and ident:
            leads.setdefault(str(owner), [])
            rest.setdefault(str(owner), [])
            if a.get("transport") != REFUSED:
                (leads if a.get("agent") in anchored else rest)[str(owner)].append(str(ident))
    return {owner: leads[owner] + rest[owner] for owner in leads}


def _ask_node_as(doc: dict, candidates: list[str], path: str, params: dict | None = None):
    """GET `path` on the node through the daemon as the first of `candidates` that gets an answer.

    THE FIRST AGENT IN serve.json IS NOT ALWAYS ONE THAT CAN ASK. An agent the owner moved to
    another computer stays in this home's files with a key the node no longer accepts, and a read
    made as that agent fails at the daemon: measured 2026-10-11 on a local node, 502 PROXY_ERROR for
    the moved agent and 200 for its neighbour, same route, same second. One fixed caller per owner
    would therefore let one moved agent make the whole owner's roster unreadable for good. So a
    failed read is retried as the next agent of the same owner, `CALLER_TRIES` in all — a node that
    is really down costs three loopback calls, not one per agent in the home.
    """
    import requests

    resp = None
    for caller in candidates[:CALLER_TRIES]:
        resp = requests.get(
            f"http://127.0.0.1:{doc.get('port')}{path}",
            params=params,
            headers={"X-Aimeat-Agent": caller, **spawn_state.serve_auth_headers(doc)},
            timeout=30,
        )
        if getattr(resp, "status_code", None) == 200:
            break
    return resp


def node_still_lists(agent: str) -> tuple[bool | None, str]:
    """`(listed, why)`: does the NODE still list this agent? None when it could not be asked.

    Asked through the daemon as a NEIGHBOUR of the same owner — never as the agent itself, whose
    credential is the thing in doubt — and never as an agent the daemon already calls refused. The
    listing is owner-scoped. The owner comes from the identity when `agent` is one, else from the
    agent's registration here, and when that is already gone every owner this home serves is asked.

    `GET /v1/agents` unfiltered: every agent of the owner, whatever its run mode and whichever
    connector holds it. So an agent that was MOVED, or changed from spawn to always-on, is listed,
    and only one that no longer exists on the node is not.
    """
    name = agent_manifest.agent_local_name(agent)
    doc = _serve_doc()
    from crewaimeat._home import anchor_names

    # The node leaves the connector anchor out of every agent list on purpose, so "not listed" says
    # nothing about it: answered None, which every caller reads as "touch nothing".
    if name in anchor_names(spawn_state.aimeat_home(), doc):
        return None, f"'{name}' is this computer's connector anchor, which the node never lists as an agent"
    if not doc.get("port"):
        return None, "no serve daemon is running here, so the node cannot be asked"
    callers = _owner_callers(doc)
    own = agent_manifest.identity_owner(agent)
    owners = (
        [own]
        if own
        else sorted({str(a["owner"]) for a in doc.get("agents") or [] if a.get("agent") == name and a.get("owner")})
    )
    for owner in owners or sorted(callers):
        ask_as = [c for c in callers.get(owner, []) if agent_manifest.agent_local_name(c) != name]
        if not ask_as:
            return None, f"no other agent of {owner} on this machine can ask the node"
        try:
            resp = _ask_node_as(doc, ask_as, "/v1/agents")
            rows = ((resp.json() or {}).get("data") or {}).get("agents") if resp.status_code == 200 else None
        except Exception as exc:  # noqa: BLE001 — the daemon is down or answered something else
            return None, f"the node could not be asked ({exc!r})"
        if not isinstance(rows, list):
            return None, f"the node did not answer the agent list for {owner} (HTTP {resp.status_code})"
        if any(r.get("name") == name for r in rows if isinstance(r, dict)):
            return (
                True,
                f"the node still lists '{name}' for {owner}: delete it there first, or retire without --forget",
            )
    return False, f"the node lists no agent named '{name}'"


def install_id() -> str | None:
    """The id this home's connector presents to the node (`<home>/install-id`), None when it has none.

    The connector mints it on first use and sends it on every tunnel; the node's connector list and
    the roster rows name computers by it. Read as the connector reads it: trimmed, 64 characters.
    """
    try:
        return (spawn_state.aimeat_home() / "install-id").read_text(encoding="utf-8").strip()[:64] or None
    except OSError:
        return None


def placed_elsewhere() -> set[tuple[str, str]]:
    """`(owner, agent name)` for every agent the NODE places on ANOTHER connector of the same owner.

    THE SECOND READ, FOR A NODE WHOSE ROSTER ROWS DO NOT SAY. From aimeat-protocol 17b6e20aa the rows
    of `GET /v1/agents` carry `install_id` and `carried_here` takes the answer from there; this is
    what it asks when they do not.

    THE NODE KNOWS WHICH COMPUTER HOLDS AN AGENT (`GET /v1/agents/v2/connectors`, aimeat-protocol
    9353ccb7e), and this home knows which connector it is (`<home>/install-id`, the id the connector
    presents). The daemon's own status is not enough by itself: it turns `auth_failed` when a move
    happens under a running daemon, but a daemon STARTED after the move finds the old key file,
    fails to mint with it and reports the agent as plain `direct` — measured 2026-10-11, where the
    old computer's spawner took the moved agent back after a connector restart.

    USED ONLY TO TAKE AGENTS AWAY, NEVER TO DECIDE WHAT IS HERE. An agent missing from this
    connector's row is not dropped on that: the row follows sockets, and an agent whose socket
    blinked would be retired and re-joined, which is how a running worker's ending got lost on
    2026-09-14. An agent the node lists under a DIFFERENT connector, and not under this one, is the
    one statement taken from it.

    Empty when the node cannot say: no install id, an older node without the list (which then has
    no move either), a connector the node does not list, or a read that failed. The status cut
    still stands in every one of those.
    """
    doc = _serve_doc()
    if not isinstance(doc.get("port"), int):
        return set()
    here = install_id()
    if not here:
        return set()
    out: set[tuple[str, str]] = set()
    for owner, candidates in _owner_callers(doc).items():
        if not candidates:
            continue
        try:
            resp = _ask_node_as(doc, candidates, "/v1/agents/v2/connectors")
            rows = ((resp.json() or {}).get("data") or {}).get("connectors") if resp.status_code == 200 else None
        except Exception:  # noqa: BLE001 — the refinement is optional; the status cut already ran
            continue
        if not isinstance(rows, list) or not any(isinstance(c, dict) and c.get("id") == here for c in rows):
            continue  # the node does not list THIS connector for this owner: it says nothing about us

        def names(conns) -> set[str]:
            return {str(n) for c in conns for n in [*(c.get("agents") or []), *(c.get("waiting") or [])] if n}

        ours = names(c for c in rows if isinstance(c, dict) and c.get("id") == here)
        theirs = names(c for c in rows if isinstance(c, dict) and c.get("id") != here)
        out |= {(owner, n) for n in theirs - ours}
    return out


REFUSED = "auth_failed"  # the connector's word for an identity whose credential the node refused


# How often an agent that left with no record at the daemon is looked up again, a back-off apart.
DEPARTED_LOOKS = 2
# The daemon has no `/local/departed` (it answered 404): a connector older than aimeat-protocol
# 07c9090aa. Distinct from None, which is a daemon that did not answer at all.
DEPARTED_UNSUPPORTED = "unsupported"


def daemon_departed():
    """Who left this connector home on the node's word, as `{gaii: record}` with `reason` ('moved' or
    'deleted'), `agent`, `owner` and `at`. `DEPARTED_UNSUPPORTED` when the daemon has no such route
    (404), None when it could not be asked.

    Loopback, with the per-start secret from serve.json, and no node call: the daemon wrote the
    record when the node's `auth_revoked` frame arrived, and keeps it on disk for 30 days or until
    it carries the identity again.
    """
    doc = _serve_doc()
    port = doc.get("port")
    if not isinstance(port, int):
        return None
    import requests

    try:
        resp = requests.get(
            f"http://127.0.0.1:{port}/local/departed", headers=spawn_state.serve_auth_headers(doc), timeout=10
        )
        if resp.status_code == 404:
            return DEPARTED_UNSUPPORTED
        rows = ((resp.json() or {}).get("data") or {}).get("departed") if resp.status_code == 200 else None
    except Exception:  # noqa: BLE001 — a daemon mid-restart is weather; the caller asks again
        return None
    if not isinstance(rows, list):
        return None
    return {str(r["gaii"]): r for r in rows if isinstance(r, dict) and r.get("gaii")}


def departure_reason(records: dict, agent: str) -> str | None:
    """The node's reason for `agent` in the daemon's records, None when it has none.

    By full identity. An agent known here by its bare name only (a crew file's) is matched by name
    when exactly one record carries that name; two owners' agents of one name are never guessed.
    """
    record = records.get(agent)
    if record is None and "#" not in str(agent):
        named = [r for r in records.values() if r.get("agent") == agent]
        record = named[0] if len(named) == 1 else None
    reason = (record or {}).get("reason")
    return reason if reason in ("moved", "deleted") else None


def daemon_identities() -> dict[str, str] | None:
    """What the RUNNING daemon holds, as `{identity: transport}` — GAIIs and their bare names. None
    when the daemon could not be asked, which is not the same as holding nothing.

    ASKED OF THE DAEMON (`/local/status`), NOT READ FROM serve.json. The file is written when the
    daemon starts and when an agent attaches; it is not written when the node refuses a credential.
    So after the owner moves an agent to another computer, the file here still names it, and only
    the live status says `auth_failed` — the node's own verdict, arrived at through `auth_revoked`.
    The call is loopback and reaches no node.
    """
    doc = _serve_doc()
    port = doc.get("port")
    if not isinstance(port, int):
        return None
    import requests

    try:
        resp = requests.get(
            f"http://127.0.0.1:{port}/local/status", headers=spawn_state.serve_auth_headers(doc), timeout=10
        )
        rows = ((resp.json() or {}).get("data") or {}).get("agents") if resp.status_code == 200 else None
    except Exception:  # noqa: BLE001 — a daemon mid-restart is weather; the caller keeps what it had
        return None
    if not isinstance(rows, list):
        return None
    out: dict[str, str] = {}
    for a in rows:
        if not isinstance(a, dict):
            continue
        transport = str(a.get("transport") or "")
        for v in (a.get("gaii"), a.get("agent")):
            if v:
                out[str(v)] = transport
    return out


def launch_offer_publish(root: Path, agents: list[str]):
    """Start `python -m crewaimeat.offers --publish-changed <agents>` and do not wait for it.

    Its output goes to the spawn logs (`offers-<time>.log`), so what it published or could not is
    readable afterwards. None under pytest, where no real process is started."""
    if "pytest" in sys.modules:
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log = spawn_state.spawn_dir() / "logs" / f"offers-{stamp}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "w", encoding="utf-8", errors="replace") as handle:
        # The child keeps its own copy of the handle; closing ours here does not end its output.
        return subprocess.Popen(  # noqa: S603 — argv list, no shell; the command is ours
            [sys.executable, "-m", "crewaimeat.offers", "--publish-changed", *agents],
            cwd=str(root),
            env=dict(os.environ),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
        )


# crew_registry.REGISTRY_PREFIX, spelled here because importing crew_registry imports crew_def and with it
# crewai (~160 MB); the spawner's value is that idling is free. A test holds the two equal.
_REGISTRY_PREFIX = "crews.registry."


def definition_key(agent: str) -> str:
    """`crews.registry.<name>`: the same key crew_registry.registry_key builds, by the agent's NAME."""
    return _REGISTRY_PREFIX + agent_manifest.agent_local_name(agent)


def read_definition(agent: str) -> dict | None:
    """The crew definition the node holds for `agent`, or None when it could not be read or there is none.

    Read through the daemon AS the agent (its own namespace, owner_scope as a worker reads it), with
    the daemon's secret. The stored value is an envelope `{.., doc}` or a bare document; a JSON
    string is parsed. Nothing here validates it: the spawner only asks whether it watches records.
    """
    doc = _serve_doc()
    port = doc.get("port")
    if not isinstance(port, int):
        return None
    import requests

    try:
        r = requests.post(
            f"http://127.0.0.1:{port}/local/call/aimeat_memory_read",
            json={"key": definition_key(agent), "owner_scope": True},
            headers={"X-Aimeat-Agent": agent, **spawn_state.serve_auth_headers(doc)},
            timeout=20,
        )
        data = (r.json() or {}).get("data") if r.status_code == 200 else None
    except Exception:  # noqa: BLE001 — not read is "not known", and the caller treats it so
        return None
    value = data.get("value") if isinstance(data, dict) else None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    return value["doc"] if isinstance(value.get("doc"), dict) else value


def daemon_subscriptions() -> tuple[object, dict[str, int]] | None:
    """`(which daemon start this is, {identity: record spaces it holds for that agent})`, by GAII and
    by bare name. None when the daemon could not be asked.

    The count is the daemon's own (`/local/status`, loopback): it is what the connector re-sends to
    the node on every reconnect, and it is empty again after the daemon restarts. An agent the node
    refuses is left out, and so is a row with no count (a connector older than the field): absent
    means not known, never zero.
    """
    doc = _serve_doc()
    port = doc.get("port")
    if not isinstance(port, int):
        return None
    import requests

    try:
        resp = requests.get(
            f"http://127.0.0.1:{port}/local/status", headers=spawn_state.serve_auth_headers(doc), timeout=10
        )
        rows = ((resp.json() or {}).get("data") or {}).get("agents") if resp.status_code == 200 else None
    except Exception:  # noqa: BLE001 — a daemon mid-restart is weather; it is asked again in a moment
        return None
    if not isinstance(rows, list):
        return None
    out: dict[str, int] = {}
    for a in rows:
        count = a.get("subscriptions") if isinstance(a, dict) else None
        if not isinstance(count, int) or isinstance(count, bool) or str(a.get("transport") or "") == REFUSED:
            continue
        for v in (a.get("gaii"), a.get("agent")):
            if v:
                out[str(v)] = count
    return (doc.get("pid"), port), out


def carried_here(agents: list[str], *, what: str, say=None, placed=None) -> list[str] | None:
    """`agents` cut down to the ones THIS connector carries with a credential the node accepts.
    None when the daemon could not be asked.

    ONE OWNER, SEVERAL COMPUTERS. The node's roster is the owner's whole list, and each agent's key
    lives on exactly one connector. Parking on an agent this daemon does not hold is refused every
    time (400 UNKNOWN_AGENT) and never heals: read from the code 2026-10-10, a second computer
    beside one with 50 agents makes 50 refused calls and 50 log lines every ten seconds. The same
    cut is what makes a MOVE work without anything being told: the new computer's daemon gains the
    agent and its next roster read serves it, the old one's status turns `auth_failed` and its next
    read drops it.

    TWO SOURCES, ONE FOR EACH THING IT IS GOOD AT. The daemon's live status says what this home
    holds a working credential for; the node says which of those it has since given to another
    computer, which the status misses after a restart. The node's word is `placed` — the roster
    read's own `.placed`, each row's `install_id` — and costs no call. Without it (an older node,
    or a caller that has no read to pass) the connector list is asked (`placed_elsewhere`).

    Every kind of absence is said once per change, because an agent that is quietly not served
    looks exactly like an agent with nothing to do. `what` names the caller's half ("spawn",
    "resident") so the two runtimes' notes do not overwrite each other, and `say(note_or_None, key=)`
    is the caller's own log line (the fleet host passes its own; the default is the spawner's).
    """
    held = daemon_identities() if agents else {}  # nobody listed: nothing to ask the daemon about
    if held is None:
        return None
    say = say or _note_or_clear
    here = install_id() if placed is not None else None
    mine = [a for a in agents if a in held and held[a] != REFUSED]
    refused = sorted(a for a in agents if held.get(a) == REFUSED)
    # Ordered to THIS computer and not taken by its connector yet: the enrolment is on its way, or
    # the connector is older than the offer. Not "on another computer", and worth saying apart.
    waiting = sorted(a for a in agents if a not in held and here and (placed or {}).get(a) == here)
    elsewhere = sorted(a for a in agents if a not in held and a not in waiting)
    if mine:
        if placed is not None:
            # Only a row that names a DIFFERENT connector takes an agent away. A row that names none,
            # an agent the read did not cover, a home with no install id: the status stands.
            moved = [a for a in mine if here and placed.get(a) and placed[a] != here]
        else:
            gone = placed_elsewhere()
            moved = [
                a
                for a in mine
                if any(n == agent_manifest.agent_local_name(a) and _gaii_owner(a) in (o, None) for o, n in gone)
            ]
        mine = [a for a in mine if a not in moved]
        elsewhere = sorted({*elsewhere, *moved})
    say(
        f"{len(waiting)} {what} agent(s) ordered to this computer that its connector has not taken yet: "
        f"{_some(waiting)}"
        if waiting
        else None,
        key=f"{what}-waiting",
    )
    say(
        f"{len(elsewhere)} {what} agent(s) of the same owner are on another connector and are left to it: "
        f"{_some(elsewhere)}"
        if elsewhere
        else None,
        key=f"{what}-elsewhere",
    )
    say(
        f"{len(refused)} {what} agent(s) whose credential on this connector the node has refused (moved to "
        f"another computer, or waiting for a new approval), not served here: {_some(refused)}"
        if refused
        else None,
        key=f"{what}-refused",
    )
    return mine


def _some(identities: list[str], shown: int = 8) -> str:
    """Names for a log line: the first few, and how many more. The whole list is on the node's page."""
    names = [agent_manifest.agent_local_name(a) for a in identities]
    return ", ".join(names[:shown]) + (f" (+{len(names) - shown})" if len(names) > shown else "")


def discover_agents(root: Path) -> list[str]:
    """The agents this spawner serves: THE NODE'S ROSTER, cut to what this connector carries.

    A crew file's `RUN_MODE = "spawn"` is a REQUEST, not a fact. It used to be added to this roster
    directly, and that is the same mistake as listing `crews/*.py` as an owner's delegable peers: a
    checkout holds whatever the developer is working on, and a connector home is somebody's real
    fleet. On a real machine (2026-09-03, 58 crews / 68 node agents / one owner) the difference is
    not academic — the repo's own demo crew would have been served as if the owner had asked for it.

    `fleet_host` reads the SAME source to decide which crews it must not thread, so the two runtimes
    cannot both claim an agent. When the node cannot be asked, this raises `RosterUnreadable`; the
    host asks again for a bounded time at its start, and past that runs every crew as a thread.
    """
    read = read_node_roster()
    node, notes, unreadable = read
    note = _join_notes(notes, node)
    if note:
        _note_once(note)
    if unreadable:
        # Raised before the unmet-request note below: with an owner unread, "the node does not list
        # it" is not something this call can know.
        #
        # THE OWNERS THAT ANSWERED ARE STILL CUT TO THIS CONNECTOR. Their rows are each owner's whole
        # list, on every computer. Raised uncut (measured 2026-10-12, a home of two owners where one
        # account was deactivated), the three agents the other owner keeps on a second connector
        # joined this roster on that read and were refused a park every 11 seconds. A daemon that
        # does not answer for itself leaves everybody where they are.
        answered = carried_here(sorted(set(node)), what=agent_manifest.RUN_SPAWN, placed=getattr(read, "placed", None))
        if answered is None:
            raise RosterUnreadable("the serve daemon did not say which agents it carries", [], {"*"})
        raise RosterUnreadable(note or "node roster unreadable", answered, unreadable)
    # Said out loud, because a crew declaring spawn and NOT getting it is otherwise invisible: it
    # simply runs as a thread, which looks like nothing happened.
    asked = set(local_spawn_agents(root))
    unmet = sorted(asked - {agent_manifest.agent_local_name(a) for a in node})
    if unmet:
        _note_once(
            f"crew(s) declaring RUN_MODE=spawn that the node does not list as spawn, left to the "
            f"fleet host: {', '.join(unmet)}"
        )
    mine = carried_here(sorted(set(node)), what=agent_manifest.RUN_SPAWN, placed=getattr(read, "placed", None))
    if mine is None:
        # The daemon that answered the roster a moment ago did not answer for itself. Nobody is
        # retired on that: the caller keeps every agent it has, as for an owner that could not be asked.
        raise RosterUnreadable("the serve daemon did not say which agents it carries", [], {"*"})
    # STOPPED ON THE NODE IS NOT GONE FROM HERE. The agent keeps its parks: the node sends a stopped
    # agent no wake, so nothing starts, and when the owner starts it again the node's push finds the
    # park already there — no roster read in between. Said once per change, because an agent that
    # does nothing on purpose looks exactly like one that is broken.
    held_back = sorted(set(mine) & set(getattr(read, "stopped", ())))
    STOPPED_ON_NODE.clear()
    STOPPED_ON_NODE.update(held_back)
    _note_or_clear(
        f"{len(held_back)} spawn agent(s) the owner has stopped on the node; they stay parked and start no "
        f"work until started again: {_some(held_back)}"
        if held_back
        else None,
        key="spawn-stopped",
    )
    return mine


_LAST_NOTE: dict[str, str] = {}
# The agents of the last roster read that the node marks stopped. One spawner per process reads it.
STOPPED_ON_NODE: set[str] = set()


def _note_once(note: str, key: str = "roster") -> None:
    """Say a roster limitation once per change, not every 30 s."""
    if _LAST_NOTE.get(key) != note:
        _LAST_NOTE[key] = note
        _say(f"[spawner] roster: {note}")


def _note_or_clear(note: str | None, key: str) -> None:
    """Say `note` once per change, and forget it when the condition ends so its return is said again."""
    if note:
        _note_once(note, key=key)
    else:
        _LAST_NOTE.pop(key, None)


def select_agents(root: Path, wanted: list[str] | None = None) -> list[str]:
    """Live crews declaring RUN_MODE = "spawn". Undeclared stays CONTINUOUS — fleet_host keeps those."""
    try:
        spawn = discover_agents(root)
    except RosterUnreadable as exc:
        spawn = exc.agents  # at start-up there is nothing to keep; the 30 s refresh fills in the rest
    if not wanted:
        return sorted(spawn)
    chosen, unknown = [], []
    for w in wanted:
        if w in spawn:
            chosen.append(w)
        else:
            unknown.append(w)
    if unknown:
        # Loud: silently serving fewer agents than asked for is how a fleet goes quiet unnoticed.
        _say(
            f"[spawner] NOT spawn-mode (or not a live crew), refusing to park on: {', '.join(unknown)}. "
            'Declare RUN_MODE = "spawn" in the crew file.',
        )
    return sorted(chosen)


def _acquire_singleton():
    """One spawner per home, enforced by the OS so a crash never leaves a lock behind.

    Same mechanism serve_watchdog uses — chosen there over a heartbeat file because the OS releases
    the lock the instant the holder dies, so a crashed manager never blocks its successor.
    """
    path = spawn_state.lock_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fh = open(path, "a+")
    except OSError:
        return True  # cannot create the lock -> do not block a legitimate start
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="crewaimeat spawner",
        description="Run spawn-mode agents on demand: park on their wake, start a worker process per run.",
    )
    ap.add_argument("--agents", nargs="*", default=None, help="subset of spawn-mode agents (default: all)")
    ap.add_argument("--root", default=None, help="repo root holding crews/ (default: cwd)")
    ap.add_argument("--list", action="store_true", help="list spawn-mode agents and exit")
    ap.add_argument("--max-workers", type=int, default=MAX_WORKERS)
    ap.add_argument("--run-timeout", type=int, default=RUN_TIMEOUT_S)
    a = ap.parse_args(argv)

    root = Path(a.root) if a.root else Path.cwd()
    os.environ.setdefault("AIMEAT_HOME", str(root / ".aimeat"))
    from crewaimeat import env_guard

    env_guard.load_env()

    agents = select_agents(root, a.agents)
    if a.list:
        print("\n".join(agents) if agents else '(no crew declares RUN_MODE = "spawn")')
        return 0
    if not agents and a.agents:
        return 1  # the named agents are not this connector's spawn agents; select_agents said which
    if not agents:
        # AN EMPTY ROSTER IS A STATE, NOT AN ERROR. This used to exit 1 with "add RUN_MODE to a crew
        # file", from the days the roster came from crew files; the watchdog then restarted it every
        # 20 s for as long as the roster stayed empty. Since an owner chooses the computer an agent
        # runs on, a connector with no spawn agent yet is what every newly added computer looks like,
        # and the roster re-read is what brings its first agent in. Measured 2026-10-11: a second
        # computer whose only spawn agent had been moved away exited here.
        _say(
            f"[spawner] the node lists no spawn agent on this connector yet — waiting "
            f"(the roster is re-read every {ROSTER_INTERVAL_S:.0f}s)."
        )

    lock = _acquire_singleton()
    if lock is None:
        _say("[spawner] another spawner already serves this AIMEAT_HOME — exiting.")
        return 0
    return Spawner(agents=agents, root=root, max_workers=a.max_workers, run_timeout_s=a.run_timeout).serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
