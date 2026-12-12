"""Fleet actions for the TUI — thin, safety-respecting wrappers over the existing control functions.
Each returns a short human result string and is called from a thread worker behind a confirm modal.

Safety (docs/internal/tui-plan.md):
  - every agent is served by the fleet's spawner (run_mode=spawn) or its host, so there is no per-crew
    start: `start_crew` says so, and `restart_crew` ends a running worker so the next wake starts a fresh
    one (forge.restart). Fleet start runs scripts/start_fleet, the one entrypoint (serve daemon +
    spawner + host). The per-process model, one watchdog per crew, was removed on 2026-12-12.
  - stop kills WATCHDOG-then-daemon by crew filename only (forge.stop_crew) — never the serve daemon.
    Fleet stop uses the authoritative scripts/terminate_fleet.ps1 (correct kill order).
Imports are lazy so importing this module (and the TUI) stays cheap and side-effect-free.
"""

from __future__ import annotations

import os
import subprocess


# ── single crew ───────────────────────────────────────────────────────────────
def start_crew(agent: str) -> str:
    """There is nothing to start: the spawner runs the agent when the node wakes it (a task, a message,
    a record), and the fleet host runs a resident one for as long as the fleet runs."""
    return (
        f"'{agent}' needs no start: the fleet's spawner runs it when it is woken, and a resident agent runs "
        "in the fleet host. Start the fleet if it is down (S), or stop the agent on its page on the node."
    )


def stop_crew(agent: str) -> str:
    from crewaimeat.forge import stop_crew as _stop

    return _stop(agent)


def restart_crew(agent: str) -> str:
    from crewaimeat.forge import restart  # end the running worker; the next wake starts a fresh one

    return restart(agent)


def reauth_crew(agent: str) -> str:
    from crewaimeat.forge import reauth as _reauth  # plain fn (not the @tool wrapper)

    return _reauth(agent)


# ── whole fleet ─────────────────────────────────────────────────────────────────
def start_fleet() -> str:
    """Bring the fleet up through its one entrypoint, scripts/start_fleet (serve daemon, spawner, host),
    as a hidden background process that outlives the TUI. Its output goes to logs/start_fleet.tui.log."""
    # A started fleet outlives the test run and serves REAL agents from the machine. Tests mock this.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return "fleet start skipped (pytest — mock actions.start_fleet in the test)"
    from pathlib import Path

    from crewaimeat.forge import _project_root

    root = Path(_project_root())
    logs = root / "logs"
    logs.mkdir(exist_ok=True)
    log_path = logs / "start_fleet.tui.log"
    logf = open(log_path, "ab")  # noqa: SIM115 — handed to the child, which keeps writing after we return
    if os.name == "nt":
        cmd = [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(root / "scripts" / "start_fleet.ps1"),
        ]
        kwargs: dict = {"creationflags": 0x08000000 | 0x00000200}  # CREATE_NO_WINDOW | NEW_PROCESS_GROUP
    else:
        cmd = ["bash", str(root / "scripts" / "start_fleet.sh")]
        kwargs = {"start_new_session": True}
    proc = subprocess.Popen(
        cmd, cwd=str(root), stdout=logf, stderr=logf, stdin=subprocess.DEVNULL, close_fds=True, **kwargs
    )
    return f"scripts/start_fleet started (pid {proc.pid}); its log is logs/start_fleet.tui.log."


def stop_fleet(*, strict: bool = False) -> str:
    """Tear the fleet down in the correct order. Windows: scripts/terminate_fleet.ps1 (kills the
    serve-watchdog → connectors → crews). Elsewhere: best-effort pkill of watchdog/crews/serve."""
    # terminate_fleet kills REAL processes scoped to this checkout — under pytest that is the live dev
    # fleet. Tests mock actions.stop_fleet; this backstop catches the one that forgets.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        if strict:
            raise RuntimeError("fleet stop refused under pytest; mock actions.stop_fleet")
        return "fleet stop skipped (pytest — mock actions.stop_fleet in the test)"
    if os.name == "nt":
        from crewaimeat.forge import _project_root

        script = _project_root() / "scripts" / "terminate_fleet.ps1"
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                capture_output=True,
                text=True,
                timeout=120,
            )
            tail = (r.stdout or "").strip().splitlines()[-1:] or [""]
            if r.returncode != 0:
                raise RuntimeError(f"terminate_fleet.ps1 exit {r.returncode}: {(r.stderr or '').strip()}")
            return f"terminate_fleet.ps1 ran. {tail[0]}"
        except Exception as exc:  # noqa: BLE001
            if strict:
                raise
            return f"terminate_fleet.ps1 failed: {exc!r}"
    killed = []
    for pat in ("watchdog.sh", "crews/", "connect serve"):  # watchdogs first, then crews, then serve
        try:
            r = subprocess.run(["pkill", "-f", pat], capture_output=True, timeout=20)
            if strict and r.returncode not in (0, 1):
                raise RuntimeError(f"pkill {pat}: exit {r.returncode}")
            killed.append(f"{pat}:{'ok' if r.returncode in (0, 1) else 'err'}")
        except Exception:  # noqa: BLE001
            if strict:
                raise
            killed.append(f"{pat}:err")
    return "fleet stop (posix pkill): " + ", ".join(killed)


def restart_fleet() -> str:
    return f"{stop_fleet()}  |  {start_fleet()}"


def reap_serve_daemons() -> str:
    """Enforce exactly one serve daemon (lock + dedup). Returns what it found/reaped."""
    from crewaimeat.serve_guard import ensure_single_serve

    doc = ensure_single_serve()
    reaped = doc.get("_reaped_duplicates", 0)
    return f"serve daemon: pid {doc.get('pid')} port {doc.get('port')}, {len(doc.get('agents') or [])} agents" + (
        f" — reaped {reaped} duplicate(s)" if reaped else " — already single"
    )
