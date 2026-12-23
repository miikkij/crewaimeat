"""The processes agency 2.0 owns: ONE spawner for all local agents, and this home's serve daemon.

An agent costs nothing while it waits. `crewaimeat.aimeatagency.spawn` parks on every local agent's wake and
starts a worker (`crewaimeat.run_once <agent>`) only when a task arrives; the worker exits when the task
is done. "Running" for an agent therefore means ON DUTY: the spawner is alive and the agent is on its
roster (connected here, not stopped). The roster is re-read every 30 s; a change restarts the spawner
so it takes hold at once — the spawner holds no work (tasks live on the node), so a restart loses none.

A FIRST CYCLE runs right after an agent is approved or given its first definition: a spawned agent
only runs when there is work, and until it has run once its staged definition is not published and
its identity (tags, offer, README) is not on the node. One `run_once` does that and exits.

Every pid is written under `.agency2/pids/`, and a stop KILLS ONLY a process whose command line still
names the module it was started as: a pid reused after a reboot must never take down an innocent
process tree (the rule the 0.8.x cockpit learned for ollama).
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from crewaimeat.aimeatagency import engine, node, paths

SPAWN = "crewaimeat.aimeatagency.spawn"
RUN_ONCE = "crewaimeat.run_once"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _pid_path(key: str) -> Path:
    d = paths.state_dir() / "pids"
    d.mkdir(parents=True, exist_ok=True)
    return paths.contained(d / f"{key}.json")


def _known(name: str) -> str:
    from crewaimeat.aimeatagency import store

    n = store.known(name)
    if n is None:
        raise ValueError(f"no agent '{name}' on this machine")
    return n


def log_path(name: str) -> Path:
    return paths.contained(paths.logs_dir() / f"{_known(name)}.log")


def _cmdline(pid: int) -> str | None:
    """The live process's command line, or None when it is gone."""
    from crewaimeat.serve_guard import _command_line

    said = _command_line(pid)  # read from the process itself; a PowerShell takes seconds on a busy computer
    if said is not None:
        return said
    if os.name == "nt":
        ps = f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True,
                text=True,
                timeout=20,
                creationflags=_NO_WINDOW,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
        return out or None
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return None


def _alive(key: str, module: str) -> dict | None:
    rec = paths.read_json(_pid_path(key), None)
    if not rec:
        return None
    if module in (_cmdline(int(rec["pid"])) or "").split():
        return rec
    _pid_path(key).unlink(missing_ok=True)  # stale: the process is gone (or the pid is someone else's)
    return None


def _launch(key: str, argv: list[str], log: Path) -> dict:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError("procs spawns processes — never under pytest")
    fh = open(paths.contained(log), "ab")  # noqa: SIM115 — handed to the child, closed below
    try:
        p = subprocess.Popen(
            argv,
            cwd=str(paths.data_dir()),
            env=engine.child_env(),
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
            creationflags=_NO_WINDOW,
        )
    finally:
        fh.close()
    rec = {"pid": p.pid, "started": time.time()}
    paths.write_json(_pid_path(key), rec)
    return rec


def _kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=_NO_WINDOW)
    else:
        import signal

        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


# ── the spawner ──────────────────────────────────────────────────────────────


_SEEN: tuple[float, dict | None] = (-1e9, None)


def spawner() -> dict | None:
    """The live spawner. Remembered for 3 s: asking Windows for a command line starts a PowerShell (about a
    second), and one page asks this once per agent."""
    global _SEEN
    if time.monotonic() - _SEEN[0] > 3:
        _SEEN = (time.monotonic(), _alive("_spawner", SPAWN))
    return _SEEN[1]


def _forget_seen() -> None:
    global _SEEN
    _SEEN = (-1e9, None)


def ensure_spawner() -> dict:
    _forget_seen()
    rec = spawner()
    if not rec:
        rec = _launch("_spawner", [engine.python_exe(), "-m", SPAWN], paths.logs_dir() / "spawner.log")
        _forget_seen()
    return rec


def stop_spawner() -> bool:
    _forget_seen()
    rec = spawner()
    _pid_path("_spawner").unlink(missing_ok=True)
    _forget_seen()
    if not rec:
        return False
    _kill_tree(int(rec["pid"]))
    return True


def restart_spawner() -> dict:
    """Take a roster change (or a new daemon) into use now rather than at the next 30-second read."""
    stop_spawner()
    time.sleep(0.5)  # the OS releases the singleton lock when the old process is gone
    return ensure_spawner()


def running(name: str) -> dict | None:
    """On duty: the spawner is alive, and this agent is connected here and not stopped."""
    from crewaimeat.aimeatagency import store

    a = store.agent(name)
    return spawner() if a and a.get("connected") and a.get("autostart", True) else None


def on_duty(name: str) -> bool:
    """The spawner itself says it waits for this agent's work (its status file)."""
    from crewaimeat import spawn_state

    snap = spawn_state.read_json(spawn_state.status_file()) or {}
    return any(str(a).split("#")[0] == name for a in snap.get("agents") or {})


def first_cycle(name: str) -> dict:
    """One `run_once` right away: publish a staged first definition, push the identity, drain the queue.
    The argument is the name from the app's own list, never the request's string."""
    n = _known(name)
    return _launch(f"first-{n}", [engine.python_exe(), "-m", RUN_ONCE, n], log_path(n))


def tail(name: str, max_bytes: int = 24_000) -> str:
    """The agent's own log (first cycles) followed by its latest spawned runs — by BYTES, never whole
    files (0.8.21: reading a grown log OOMed the cockpit)."""
    # SELECTED from what the folders hold, by comparison — no path is built from the name.
    parts: list[Path] = []
    own = {p.stem: p for p in paths.logs_dir().glob("*.log")}.get(name)
    if own is not None:
        parts.append(own)
    runs = paths.aimeat_home() / "spawn" / "logs"
    if runs.is_dir():
        from crewaimeat import spawn_state

        # The spawner's own naming (`<agent>-<run_id>.log`), taken from it rather than restated here. It
        # calls an agent by its identity; an older app's runs were filed under the bare name.
        ids = [name, node.served_agents().get(name, {}).get("gaii")]
        starts = tuple(spawn_state.log_file(i, f"{i}-X").name[: -len("X.log")] for i in ids if i)
        mine = sorted((p for p in runs.glob("*.log") if p.name.startswith(starts)), key=lambda p: p.stat().st_mtime)
        parts.extend(mine[-2:])
    out = []
    budget = max_bytes
    for p in reversed(parts):
        with p.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            take = min(size, budget)
            f.seek(size - take)
            out.append(f.read().decode("utf-8", errors="replace"))
        budget -= take
        if budget <= 0:
            break
    return "\n".join(reversed(out))


# The connection program is waited for this long while it is alive. It says its first word in 4 s on a free
# computer; on one whose processor was full it needed more than a minute (measured 2026-12-23: the same
# program's help text took 31 s, and over 170 s at the worst moment).
SERVE_START_S = 300

_SERVE_LOCK = threading.Lock()  # one start at a time: the watcher (link.py) and the person's own job
_GUARD: subprocess.Popen | None = None


class NotStarted(RuntimeError):
    """The connection program was started and did not come up; the text holds its own last words."""


# ── the serve daemon of THIS home ───────────────────────────────────────────


def _serve_guard(action: str) -> dict:
    """Run serve_guard in a SHORT-LIVED child and return its discovery doc.

    serve_guard needs `aimeat_crewai.ensure_serve`, and importing aimeat_crewai loads crewai: done in the
    cockpit it kept ~170 MB resident all day for a call that takes seconds (measured: idle cockpit
    198 MB). The daemon it starts is a detached node process, so it outlives the child; the child's
    memory goes back the moment it prints the doc."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError("procs spawns processes — never under pytest")
    code = "\n".join(
        [
            "import json",
            "from crewaimeat.aimeatagency import engine",
            "engine.quiet_env(); engine.apply_to_process()",
            "from crewaimeat import serve_guard",
            f"doc = serve_guard.{action}(start_timeout={SERVE_START_S})",
            "print('AGENCY2-SERVE ' + json.dumps({k: doc.get(k) for k in ('port', 'pid')}))",
        ]
    )
    global _GUARD
    with _SERVE_LOCK:
        p = _GUARD = subprocess.Popen(
            [engine.python_exe(), "-c", code],
            cwd=str(paths.data_dir()),
            env=engine.child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_NO_WINDOW,
        )
        try:
            out, err = p.communicate(timeout=SERVE_START_S + 120)
        except subprocess.TimeoutExpired:
            _kill_tree(p.pid)
            out, err = p.communicate()
            err = f"no answer in {SERVE_START_S + 120} s. {err}"
        finally:
            _GUARD = None
    for line in (out or "").splitlines():
        if line.startswith("AGENCY2-SERVE "):
            import json

            return json.loads(line[len("AGENCY2-SERVE ") :])
    raise NotStarted(f"serve_guard.{action} failed (exit {p.returncode}): {(err or out)[-800:]}")


def ensure_serve() -> dict:
    """Exactly one daemon for this home (serve_guard is home-scoped: another fleet's daemon is left alone)."""
    return _serve_guard("ensure_single_serve")


def restart_serve() -> dict:
    """After a new agent is approved: the connector loads its agent set only at startup."""
    return _serve_guard("restart_serve")


def stop_serve() -> None:
    from crewaimeat.serve_guard import _kill, this_home_serve_pids

    starting = _GUARD
    if starting is not None:  # else it would start the program after the app has closed
        _kill_tree(starting.pid)
    for pid in this_home_serve_pids():
        _kill(pid)


def stop_children() -> list[int]:
    """What this app itself has started and is still going (npm fetching a connector, a trial): left alone it
    holds files that an update replaces. By name, because a browser window the app opened is its child too."""
    if os.name != "nt" or os.environ.get("PYTEST_CURRENT_TEST"):
        return []
    ps = (
        f"Get-CimInstance Win32_Process -Filter 'ParentProcessId={os.getpid()}' | "
        "Where-Object Name -in 'node.exe','python.exe' | ForEach-Object ProcessId"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=_NO_WINDOW,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pids = [int(x) for x in out.split()]
    for pid in pids:
        _kill_tree(pid)
    return pids


def python_is_this() -> str:  # for the health view: which interpreter runs the agents
    return sys.executable
