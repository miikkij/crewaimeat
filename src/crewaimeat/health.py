"""`python -m crewaimeat.health`: is this home's crew runtime able to run its agents? From FILES only.

A container asks this every minute (aimeat-commercial images/crew-health.sh, Docker HEALTHCHECK). Until
2026-12-21 that script carried its own copy of what crewaimeat and the connector write: the credential
folders, the spawner's heartbeat file and its `updated` field, serve.json's `pid`. The answer now lives
beside the code that writes those files, so a change to one is a change to both.

NO NETWORK, NO PORT, NO crewai. The check reads files and asks the kernel whether a pid is alive and
what its command line is; it imports only crewaimeat's light modules (spawn_state, _home, serve_guard:
about 120 ms for the whole process on a developer machine, 2026-12-21). `aimeat_crewai` is never
imported, because it drags in crewai (3.6 s measured), longer than the container's check may take.

THE FIVE CASES (the container's own rules since 2026-10-02; the third since 2026-12-29):
  not sold, no agent  -> healthy: a pooled place waits for its sale, and nothing is missing.
  sold, no agent      -> UNHEALTHY: the first credential is written at the sale, a step that is
                         non-fatal by design, so this is the one place its failure shows. An anchor
                         does not change it: the sale also writes the first agent.
  not sold, an anchor -> a rented computer: connected to its owner's account through the connector
  and no agent           anchor (_home.ANCHOR_MARK), no agent yet. Checked like the next case, because
                         only a running connector and spawner can take the first agent on.
  agents              -> both must hold:
    1. the spawner's heartbeat (`spawn/.spawner_status.json`, field `updated`) is at most
       SPAWNER_STALE_S old: the spawner rewrites it about every 20 s, so older means it is gone or
       wedged;
    2. serve.json names a live pid that is not provably another program (serve_guard.is_foreign_pid):
       the tunnel is up. A pid whose command line cannot be read counts as alive, as before.

`--require-spawner` asks for a fresh spawner heartbeat even when no agent is there: an image's smoke boot.

SOLD comes from `--sold` / `--not-sold`, else from the environment: AIMEAT_BASE_URL is set on a sold
place only (AFCS sets it from the place's address; crewaimeat.public_url reads the same variable).

Exit 0 healthy, 1 not; one line says why. 2 is a usage error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from crewaimeat import spawn_state
from crewaimeat._home import credential_count

# The spawner rewrites its heartbeat about every 20 s (spawner.py, the status loop). The container's
# check runs every minute on half a core, so a heartbeat is called stale only after five minutes: the
# figure crew-health.sh has used since 2026-09-09 without a false red.
SPAWNER_STALE_S = 300


def _sold_from_env() -> bool:
    return bool((os.environ.get("AIMEAT_BASE_URL") or "").strip())


def _heartbeat_age(home: Path, now: datetime) -> tuple[float | None, str]:
    path = spawn_state.status_file_in(home)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        updated = datetime.fromisoformat(str(doc["updated"]).replace("Z", "+00:00"))
    except FileNotFoundError:
        return None, f"no spawner heartbeat ({path.name} is missing)"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return None, f"no readable spawner heartbeat: {exc}"
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)
    return (now - updated).total_seconds(), ""


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)  # signal 0: existence only, touches nothing
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # alive, another user's
    return not _ended_unreaped(pid)


def _ended_unreaped(pid: int, proc: Path = Path("/proc")) -> bool:
    """Did `pid` end without its parent reading the exit code (state Z, Linux)? Signal 0 still finds it.

    That happens in a container whose first process does not reap, and it made a dead connector look
    alive. False where the state cannot be read."""
    try:
        text = (proc / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    after_name = text.rpartition(")")[2].split()  # "pid (name) state ...", and the name may hold ")"
    return after_name[:1] in (["Z"], ["X"])


def _serve_state(home: Path) -> tuple[int | None, int | None, str]:
    """(pid, port, why-not). `why-not` is empty when serve.json names this home's live daemon."""
    try:
        doc = json.loads((home / "serve.json").read_text(encoding="utf-8"))
        pid = int(doc["pid"])
    except FileNotFoundError:
        return None, None, "serve daemon not running (no serve.json)"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return None, None, f"serve.json unreadable: {exc}"
    port = doc.get("port")
    if not _pid_alive(pid):
        return pid, port, f"serve daemon not alive (serve.json names pid {pid}, which is gone)"
    from crewaimeat import serve_guard

    if serve_guard.is_foreign_pid(pid):
        return pid, port, f"serve.json names pid {pid}, which is another program, not this home's serve daemon"
    return pid, port, ""


def check(
    *, sold: bool, home: Path | None = None, now: datetime | None = None, require_spawner: bool = False
) -> tuple[int, str]:
    """(exit code, one line). Reads files under `home` (default: this process's connector home).

    `require_spawner`: the spawner's heartbeat must be fresh even with no agent. An image's smoke boot
    asks it, because the spawner runs and writes its heartbeat in an empty container too (about every
    20 s, `agents: {}`; measured 2026-12-21 on aimeat-fleet crew119), so an image whose spawner never
    starts fails there instead of on its first sale."""
    home = Path(home) if home is not None else spawn_state.aimeat_home()
    now = now or datetime.now(UTC)
    agents = credential_count(home)
    connected = not sold and agents == 0 and credential_count(home, anchors=True) > 0
    if agents == 0 and not connected:
        if not sold:
            if require_spawner:
                age, why = _heartbeat_age(home, now)
                if age is None:
                    return 1, f"idle, but the spawner is not running: {why}"
                if age > SPAWNER_STALE_S:
                    return 1, f"idle, but the spawner heartbeat is {age:.0f}s old (stale after {SPAWNER_STALE_S}s)"
                return 0, f"idle: not sold yet, no agent to run; the spawner runs (heartbeat {age:.0f}s)"
            return 0, "idle: not sold yet, so no agent to run; the crew starts when the place is assigned"
        return 1, (
            "sold, but the crew has no agent: the first credential was never written (see the "
            "assignment job's 'crew runtime bootstrap' step)"
        )
    age, why = _heartbeat_age(home, now)
    if age is None:
        return 1, why
    if age > SPAWNER_STALE_S:
        return 1, f"spawner heartbeat is {age:.0f}s old (stale after {SPAWNER_STALE_S}s)"
    pid, port, why = _serve_state(home)
    if why:
        return 1, why
    who = "no agent yet, the connection waits for one" if connected else f"{agents} agent(s)"
    return 0, f"ok: {who}, spawner {age:.0f}s, serve pid {pid} port {port}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m crewaimeat.health", description=__doc__.split("\n\n")[0])
    sold = ap.add_mutually_exclusive_group()
    sold.add_argument("--sold", dest="sold", action="store_true", default=None, help="the place is sold")
    sold.add_argument("--not-sold", dest="sold", action="store_false", help="the place waits for its sale")
    ap.add_argument("--home", help="the connector home (default: AIMEAT_HOME)")
    ap.add_argument(
        "--require-spawner",
        action="store_true",
        help="the spawner's heartbeat must be fresh even with no agent (an image's smoke boot)",
    )
    args = ap.parse_args(argv)
    if args.home:
        # serve_guard compares a serve daemon's home with this process's: both read the same one.
        os.environ["AIMEAT_HOME"] = args.home
    code, line = check(
        sold=_sold_from_env() if args.sold is None else args.sold,
        home=Path(args.home) if args.home else None,
        require_spawner=args.require_spawner,
    )
    print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
