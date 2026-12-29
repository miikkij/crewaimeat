"""Where the spawned run mode keeps its state on disk, and how a run is measured.

ONE definition of the layout, imported by the spawner, the worker (`run_once`) and the TUI, so they
can never disagree about where a pidfile or an audit record lives. Everything hangs off AIMEAT_HOME —
NOT off the current working directory. That is deliberate: the connector home IS the tenant boundary
(it holds serve.json and the tokens), so anchoring here is what lets two users run same-named agents
side by side without their state colliding.

Deliberately free of crewai, requests and every heavy import: the spawner sits idle almost all the
time and must stay small enough that idle is genuinely free.

    <AIMEAT_HOME>/spawn/
      .spawner.lock            OS advisory lock — one spawner per home
      .spawner_status.json     heartbeat the TUI reads (same shape idea as logs/.host_status.json)
      roster.json              the node's last roster answer; outlives the spawner (doctor reads it)
      resident_roster.json     the same for the fleet host: node-defined agents it keeps resident here
      running/<agent>.pid      {pid, run_id, started, manager_pid} — the orphan sweep reads these
      waiting/<agent>.json     {run_id, agents}: whom a running worker stands still for (the lent slot)
      audit/<agent>/<run>.json one record per run: who woke it, what it cost, how it ended
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path


def aimeat_home() -> Path:
    """The connector home — resolved WITHOUT importing `aimeat_crewai`, when the env allows it.

    `crewaimeat._home.aimeat_home()` deliberately prefers `aimeat_crewai.paths` so the two can never
    drift. That is right for a crew, and wrong here: importing `aimeat_crewai` drags in crewai, and
    MEASURED that turns an idle spawner from ~25 MB into 193.8 MB — it would spend the whole day
    holding the very import the spawned run mode exists to avoid paying while idle.

    AIMEAT_HOME wins in the package's own precedence too, so when it is set (every fleet entrypoint
    pins it, and `spawner.main` sets it) this answers identically at zero import cost. Only an unset
    env falls through to the shared resolver, where correctness matters more than the megabytes.
    """
    env = os.environ.get("AIMEAT_HOME")
    if env:
        return Path(env)
    from crewaimeat._home import aimeat_home as _shared

    return _shared()


def serve_auth_headers(doc: dict | None) -> dict[str, str]:
    """The header the serve daemon requires, from its serve.json: `Authorization: Bearer <secret>`.

    `aimeat_crewai.serve_auth_headers` answers the same, and a crew uses that one; this copy exists for
    the same reason `aimeat_home` above does — importing the package loads crewai, which the idle
    spawner and the agency cockpit must not hold. tests/test_serve_secret.py pins the two to one answer.
    A daemon older than serve.json schema 3 writes no secret and checks none: the header is then empty.
    """
    secret = (doc or {}).get("secret")
    return {"Authorization": f"Bearer {secret}"} if isinstance(secret, str) and secret else {}


def spawn_dir() -> Path:
    return aimeat_home() / "spawn"


def running_dir() -> Path:
    return spawn_dir() / "running"


def audit_dir(agent: str) -> Path:
    return spawn_dir() / "audit" / _safe(agent)


def pid_file(agent: str) -> Path:
    return running_dir() / f"{_safe(agent)}.pid"


def log_file(agent: str, run_id: str) -> Path:
    """Where one worker's console output lands. A run whose log went to /dev/null cannot be audited —
    "montako kutsua, mita tapahtui" has to be answerable AFTER the process is gone."""
    return spawn_dir() / "logs" / f"{_safe(agent)}-{_safe(run_id)}.log"


def status_file() -> Path:
    return status_file_in(aimeat_home())


def status_file_in(home: Path) -> Path:
    """The spawner's heartbeat under `home`: it rewrites `updated` about every 20 s while it runs and
    deletes the file on a clean stop (crewaimeat.health and the fleet TUI read it)."""
    return Path(home) / "spawn" / ".spawner_status.json"


def roster_file() -> Path:
    """The node's last answer to "who does this spawner serve", kept after the spawner stops.

    Separate from the status heartbeat on purpose: that file is deleted on shutdown because it says
    the spawner is ALIVE, while this one says who the NODE lists — and a stopped fleet's agents are
    still the node's agents. `crewaimeat doctor` reads no node, so this is how it tells an agent
    defined on the node from a registration whose crew file vanished."""
    return spawn_dir() / "roster.json"


def resident_roster_file() -> Path:
    """The same for the fleet host's half: the node-defined agents it keeps resident on this
    connector. They have no crew file either, and the spawner's roster does not hold them (they are
    not spawn), so without this doctor would call every always-on agent a ghost."""
    return spawn_dir() / "resident_roster.json"


def lock_file() -> Path:
    return spawn_dir() / ".spawner.lock"


# The spawner names the agent to its worker in this variable, spelled as the spawner spells it (the
# node's identity), so what the worker leaves for the spawner is filed where the spawner looks.
SPAWN_AGENT_ENV = "AIMEAT_SPAWN_AGENT"


def subscribed_file(agent: str) -> Path:
    """Which workspace record spaces `agent`'s last worker asked the connector to subscribe.

    THE CONNECTOR FORGETS THEM WHEN IT RESTARTS. A record subscription lives in the serve daemon's
    memory and is made only by a worker's own start, so after a connector restart nothing wakes a
    records-driven agent until something else happens to start it (measured on a local node
    2026-10-12: subscriptions 0 after the restart, a published record started no worker). The worker
    cannot notice that, because it is not running. So it leaves the list here, and the spawner, which
    is running, compares it with what the daemon holds. An agent that watches no space leaves an
    empty list, which also says: this agent has run on this computer.

    The same note says what the worker LISTENED FOR (`listen`: the event surfaces its daemon was
    started with, after the scaffold added "dms" and "messages" to the crew's own list). The spawner
    reads it before it starts a worker for a wake: a wake does not say what woke it, and an agent that
    listens for tasks only has nothing to do for any wake but a task (spawner.Spawner._wake_needs_worker)."""
    return spawn_dir() / "subscribed" / f"{_safe(agent)}.json"


def note_subscribed(spaces: list[dict], listen: list[str] | None = None) -> None:
    """Called by a worker at start. Does nothing outside a spawned worker (no spawner reads it)."""
    agent = os.environ.get(SPAWN_AGENT_ENV)
    if agent:
        note: dict = {"spaces": list(spaces or [])}
        if listen is not None:
            note["listen"] = [str(x) for x in listen]
        write_json(subscribed_file(agent), note)


# Set to "1" for a worker the spawner started in the LENT slot (one over SPAWN_MAX_WORKERS): it was
# started only because a coordinator is standing still for it, and there is no second slot to lend.
LENT_SLOT_ENV = "AIMEAT_SPAWN_LENT_SLOT"


def in_lent_slot() -> bool:
    return os.environ.get(LENT_SLOT_ENV) == "1"


def waiting_file(agent: str) -> Path:
    """Which agents `agent`'s running worker stands still for.

    A COORDINATOR THAT WAITS HOLDS THE SLOT ITS SUBTASK NEEDS. With SPAWN_MAX_WORKERS=1 (a hosted Solo
    place) the agent it gave the work to is queued behind it, so the wait ran to its end and the subtask
    was cancelled, every time (incident 2026-12-20). Only the worker knows that it waits and for whom,
    so it leaves the names here for as long as the wait lasts, and the spawner lends one slot to an
    agent named here (spawner.Spawner._lend_to)."""
    return spawn_dir() / "waiting" / f"{_safe(agent)}.json"


_waits: dict[object, list[str]] = {}  # one entry per wait going on in this process (a crew may run tasks side by side)
_waits_lock = threading.Lock()


def _write_waits() -> None:
    """The union of this process's waits, on disk for the spawner. Caller holds the lock."""
    agent, run_id = os.environ.get(SPAWN_AGENT_ENV), os.environ.get("AIMEAT_SPAWN_RUN_ID")
    if not agent or not run_id:
        return  # not a spawned worker: nothing holds a slot and nobody reads the note
    names = sorted({n for w in _waits.values() for n in w})
    path = waiting_file(agent)
    try:
        if names:
            write_json(path, {"run_id": run_id, "agents": names})
        else:
            path.unlink(missing_ok=True)
    except OSError as exc:
        # The wait itself still works; what is lost is the lent slot, so say which file and why.
        print(f"[{agent}] could not note who this run waits for ({path}): {exc}", file=sys.stderr)


@contextlib.contextmanager
def waiting_for(agents: Iterable[str]) -> Iterator[Callable[[Iterable[str]], None]]:
    """Held around a wait for other agents' work. Yields a setter for a wait whose list gets shorter."""
    token = object()

    def update(names: Iterable[str]) -> None:
        now = sorted({str(n) for n in names if n})
        with _waits_lock:
            if _waits.get(token) != now:
                _waits[token] = now
                _write_waits()

    update(agents)
    try:
        yield update
    finally:
        with _waits_lock:
            _waits.pop(token, None)
            _write_waits()


def audit_file(agent: str, run_id: str) -> Path:
    return audit_dir(agent) / f"{_safe(run_id)}.json"


def _safe(name: str) -> str:
    """A filename that cannot escape its directory or upset Windows."""
    return "".join(c if (c.isalnum() or c in "._-") else "_" for c in str(name))[:120] or "unnamed"


def write_json(path: Path, payload: dict) -> None:
    """Atomic write — a reader (the TUI polls every 2 s) must never catch a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def merge_audit(agent: str, run_id: str, fields: dict) -> Path:
    """Fold `fields` into this run's audit record, creating it if needed.

    Two writers touch one record and they do not overlap: the WORKER writes what only it knows (peak
    memory, the model's own view of the cycle) just before it exits, and the SPAWNER writes what only
    it knows (why it woke, when it started it, the exit code, whether it had to kill it) after the
    process is gone. Read-modify-write is therefore safe here, and a lost update would cost a field in
    a log rather than correctness.
    """
    path = audit_file(agent, run_id)
    with _audit_lock:  # a worker writes from its memory heartbeat and from each task it starts
        doc = read_json(path) or {"agent": agent, "run_id": run_id}
        doc.update(fields)
        write_json(path, doc)
    return path


_audit_lock = threading.Lock()
_started_tasks: list[str] = []  # what this worker has started, in order
_started_lock = threading.Lock()


def note_task_started(task_id: object) -> None:
    """Called by a worker when it takes a task up: the audit record's `tasks`. When the worker is ended
    from outside, this list is how the spawner knows which tasks were in its hands. Does nothing outside
    a spawned worker, and never raises: a missing note must not cost the run."""
    agent, run_id = os.environ.get(SPAWN_AGENT_ENV), os.environ.get("AIMEAT_SPAWN_RUN_ID")
    if not agent or not run_id or not task_id:
        return
    with _started_lock:
        if str(task_id) in _started_tasks:
            return
        _started_tasks.append(str(task_id))
        try:
            merge_audit(agent, run_id, {"tasks": list(_started_tasks)})
        except OSError as exc:
            print(f"[{agent}] could not note that task {task_id} started: {exc}", file=sys.stderr)


def peak_rss_mb() -> float | None:
    """This process's PEAK resident memory in MB, or None if the platform will not say.

    Peak, not current: a run's cost is the high-water mark it forced the machine to hold, and sampling
    "current" from outside would miss it between polls. Windows exposes PeakWorkingSetSize directly;
    POSIX gives ru_maxrss (KB on Linux, BYTES on macOS — hence the split).
    """
    try:
        if os.name == "nt":
            import ctypes
            import ctypes.wintypes as wt

            class _PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", wt.DWORD),
                    ("PageFaultCount", wt.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(_PMC), wt.DWORD]
            psapi.GetProcessMemoryInfo.restype = wt.BOOL
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = wt.HANDLE
            counters = _PMC()
            counters.cb = ctypes.sizeof(_PMC)
            if not psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                return None
            return round(counters.PeakWorkingSetSize / 1048576, 1)
        import resource

        raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round((raw if sys.platform == "darwin" else raw * 1024) / 1048576, 1)
    except Exception:  # noqa: BLE001 — a missing measurement must never fail a run
        return None


def pid_alive(pid: int) -> bool:
    """True when `pid` is a live process. Mirrors serve_guard's check rather than inventing a second."""
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            code = ctypes.c_ulong()
            ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
            k32.CloseHandle(handle)
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        os.kill(pid, 0)
        return True
    except OSError:
        return False
    except Exception:  # noqa: BLE001
        return False
