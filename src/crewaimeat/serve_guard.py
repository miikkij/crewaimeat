"""Hard single-instance guarantee for the shared loopback serve daemon.

WHY THIS EXISTS: two `aimeat connect serve` daemons steal each other's tunnels (a reconnect storm),
so the node's dispatched tasks aren't delivered to the agents and workflow steps silently time out —
the exact "(L)AIMEAT Sanomat just didn't update, no error" failure. The root race: `ensure_serve(
auto_start=True)` is idempotent but NOT atomic across processes, so start_fleet's `ensure_serve.py` and
the serve-watchdog's first tick could both observe "no daemon" and both spawn before either wrote
serve.json — two daemons, same second.

This module makes "EXACTLY ONE" a hard invariant, two ways that back each other up:
  1. a CROSS-PROCESS LOCK serializes the check->spawn critical section (no birth-race), and
  2. a DEDUP pass KILLS any serve daemon that is not the one serve.json points at — run on every
     watchdog tick, so even a daemon that somehow slipped through is reaped within seconds.

A RECORD NAMING SOMEBODY ELSE'S PROCESS IS SET ASIDE. `ensure_serve` trusts serve.json while its pid
is alive, and refuses to start a second daemon when that pid does not answer, so that a hung daemon is
reported rather than doubled. After a container restart the home on the persistent disk still names
the old pid, and in the new container that number belongs to some other process: on test place
guestkoe90ysx4 (2026-12-04) the watchdog retried for over an hour with "the pid is alive, but
/local/status does not answer" and a scheduled task never ran. So before trusting a silent live pid,
its command line is read: when it is provably not this home's `aimeat connect serve`, the record is
moved aside (never deleted) and a fresh daemon starts. A pid that IS this home's daemon, or one whose
command line cannot be read, is left as before: a hung daemon is still reported, never killed here.

Every spawn path (scripts/ensure_serve.py at fleet start, and crewaimeat.serve_watchdog on its timer,
through `keep_single_serve()`) goes through `ensure_single_serve()`. Crews never spawn (they discover, auto_start=False).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from crewaimeat import spawn_state

_LOCK = Path("logs/.locks/serve-spawn.lock")


def _say(msg: str, *, err: bool = False) -> None:
    """Print one timestamped line so reap/re-point/error events line up on the supervisor log timeline."""
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", file=sys.stderr if err else sys.stdout, flush=True)


def _aimeat_home() -> Path:
    """The connector home for THIS process — crewaimeat._home.aimeat_home(), the single source
    (AIMEAT_HOME env wins, else <cwd>/.aimeat, matching the connector + aimeat_crewai). This used to
    re-derive with a legacy ~/.aimeat fallback, so an env-less caller inside a repo scoped to a
    PHANTOM home: this_home_serve_pids() found nothing and restart_serve() silently no-opped while
    ensure_serve (cwd precedence) adopted the old daemon — a mixed-home resolution in one call.
    Every home still gets its OWN serve daemon; foreign homes are never reaped.

    Through spawn_state.aimeat_home(): the same answer (AIMEAT_HOME wins, an unset env falls through to
    the shared resolver), without importing aimeat_crewai, which drags in crewai: 3.6 s measured
    2026-12-21, longer than a container's health check may take."""
    return spawn_state.aimeat_home()


def _norm(p: str | Path | None) -> str | None:
    if not p:
        return None
    try:
        return os.path.normcase(os.path.realpath(str(p)))
    except OSError:
        return None


# ── per-home daemon PID registry ─────────────────────────────────────────────
# The env-read ownership check (_process_aimeat_home) is fragile on Windows (ReadProcessMemory can
# return None for a daemon that IS ours), and a None result means "leave it alone" — so a same-home
# duplicate whose env we can't read would survive and steal tunnels. Defence in depth: we also RECORD
# the pid of every serve daemon we spawn/adopt in a per-home file, so the reap can positively identify
# our OWN stale daemons by pid even when the env-read fails. The file lives under AIMEAT_HOME (per-home,
# so prod/dev never see each other's pids). Dead pids are pruned on every touch; pid-reuse is guarded by
# only reaping a registered pid whose env does NOT positively read as a DIFFERENT home.
def _registry_path() -> Path:
    return _aimeat_home() / ".serve-daemons.json"


def _load_registry() -> set[int]:
    try:
        data = json.loads(_registry_path().read_text(encoding="utf-8"))
        return {int(x) for x in data} if isinstance(data, list) else set()
    except Exception:  # noqa: BLE001 — missing/corrupt registry is just an empty set
        return set()


def _save_registry(pids: set[int]) -> None:
    try:
        p = _registry_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(sorted(pids)), encoding="utf-8")
    except OSError as exc:
        # This registry IS the single-serve invariant's memory. Losing it silently lets a second
        # daemon survive the next dedup pass — the tunnel-stealing failure this module exists for.
        print(f"[serve] registry write FAILED, dedup may miss a daemon: {exc!r}", file=sys.stderr)


def _record_daemon(pid: int | None) -> None:
    """Remember `pid` as one of OUR serve daemons, pruning any registered pid no longer a live serve."""
    live = set(_serve_pids())
    reg = (_load_registry() | ({int(pid)} if pid else set())) & live
    _save_registry(reg)


def _process_aimeat_home(pid: int) -> str | None:
    """Best-effort: the AIMEAT_HOME env of another process, normalized. None if it can't be read
    (in which case the caller MUST NOT reap it — we only ever kill serves we can prove are ours)."""
    # POSIX: /proc/<pid>/environ is a NUL-separated KEY=VALUE list.
    if os.name != "nt":
        try:
            data = Path(f"/proc/{pid}/environ").read_bytes().decode("utf-8", "ignore")
            for kv in data.split("\x00"):
                if kv.startswith("AIMEAT_HOME="):
                    return _norm(kv.split("=", 1)[1])
            return _norm(str(Path(os.path.expanduser("~")) / ".aimeat"))  # env unset → legacy home
        except OSError:
            return None
    # Windows: read the target PEB → ProcessParameters → Environment via ctypes (x64). Any failure
    # (dead pid, access denied, layout mismatch) returns None → the process is left alone.
    try:
        import ctypes
        import struct

        k = ctypes.windll.kernel32
        ntdll = ctypes.windll.ntdll
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        h = k.OpenProcess(0x0410, False, int(pid))  # QUERY_INFORMATION | VM_READ
        if not h:
            return None
        try:
            buf = (ctypes.c_void_p * 6)()
            if ntdll.NtQueryInformationProcess(ctypes.c_void_p(h), 0, buf, ctypes.sizeof(buf), None) != 0:
                return None
            peb = buf[1]
            if not peb:
                return None

            def rd(addr: int, size: int) -> bytes | None:
                b = ctypes.create_string_buffer(size)
                n = ctypes.c_size_t()
                if not k.ReadProcessMemory(ctypes.c_void_p(h), ctypes.c_void_p(addr), b, size, ctypes.byref(n)):
                    return None
                return b.raw

            d = rd(peb + 0x20, 8)
            if not d:
                return None
            pp = struct.unpack("<Q", d)[0]
            env_ptr = struct.unpack("<Q", rd(pp + 0x80, 8))[0]
            env_len = struct.unpack("<Q", rd(pp + 0x3F0, 8))[0]
            if not env_ptr:
                return None
            raw = rd(env_ptr, min(env_len or 32768, 1 << 20))
            if not raw:
                return None
            for kv in raw.decode("utf-16-le", "ignore").split("\x00"):
                if kv[:1] and "=" in kv[1:] and kv.split("=", 1)[0].upper() == "AIMEAT_HOME":
                    return _norm(kv.split("=", 1)[1])
            return _norm(str(Path(os.path.expanduser("~")) / ".aimeat"))  # env unset → legacy home
        finally:
            k.CloseHandle(ctypes.c_void_p(h))
    except Exception:  # noqa: BLE001
        return None


class _CrossProcessLock:
    """Exclusive lock across processes (msvcrt on Windows, fcntl elsewhere). On timeout it proceeds
    anyway — the dedup pass is the real guarantee, so blocking forever is never worth it."""

    def __init__(self, path: Path, timeout: float = 60.0) -> None:
        self.path = path
        self.timeout = timeout
        self._fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+")
        deadline = time.time() + self.timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() > deadline:
                    _say("[serve-guard] lock wait timed out — proceeding (dedup will enforce one)", err=True)
                    return self
                time.sleep(0.3)

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fh.close()
            except OSError:
                pass


def _serve_pids() -> list[int]:
    """PIDs of every live `aimeat connect serve` process (matches the daemon's command line)."""
    if os.name != "nt":
        try:
            out = subprocess.run(["pgrep", "-f", "connect.*serve"], capture_output=True, text=True, timeout=15).stdout
            return [int(x) for x in out.split()]
        except Exception:  # noqa: BLE001
            return []
    ps = (
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'connect.*serve' "
        "-and $_.Name -notmatch 'pwsh|powershell' } | ForEach-Object { $_.ProcessId }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=20
        ).stdout
        return [int(x) for x in out.split() if x.strip().isdigit()]
    except Exception as exc:  # noqa: BLE001
        _say(f"[serve-guard] could not enumerate serve daemons: {exc}", err=True)
        return []


def _kill(pid: int) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=15)
        else:
            os.kill(pid, 9)
    except Exception as exc:  # noqa: BLE001
        _say(f"[serve-guard] failed to kill stray serve daemon {pid}: {exc}", err=True)


def _our_serve_pids(our_home: str | None, registry: set[int]) -> list[int]:
    """The live serve daemons that are OURS: they EITHER read as our home (env) OR we previously
    recorded them (registry). Pid-reuse guard: a registered pid whose env POSITIVELY reads as a
    DIFFERENT home was reused by another home's daemon and is not ours."""
    return [
        p
        for p in _serve_pids()
        if _process_aimeat_home(p) == our_home or (p in registry and _process_aimeat_home(p) in (our_home, None))
    ]


def _reap_duplicates(keep_pid: int | None) -> int:
    """Kill duplicate serve daemons FOR THIS HOME only. A serve daemon belongs to whichever
    AIMEAT_HOME it was launched with; the desktop's isolated home and the user's global ~/.aimeat
    fleet each run their own serve and must NOT reap each other (that caused a relaunch storm where
    the desktop's serve killed the fleet's and the fleet watchdog relaunched all 40 agents). So we
    only kill a process we can POSITIVELY confirm shares our home; unknown/other-home serves are
    left untouched. Returns how many were reaped."""
    our_home = _norm(_aimeat_home())
    registry = _load_registry()
    pids = _our_serve_pids(our_home, registry)
    reaped = 0
    if keep_pid is None:
        if len(pids) <= 1:
            return 0
        keep_pid = min(pids)  # keep the oldest-ish of OUR home's serves
    for pid in pids:
        if pid != keep_pid:
            _kill(pid)
            reaped += 1
            _say(f"[serve-guard] reaped duplicate serve daemon pid {pid} (kept {keep_pid}, home {our_home})")
    if reaped:  # prune the killed pids from the registry so a future reused pid can't match
        _save_registry((registry | {keep_pid}) & set(_serve_pids()))
    return reaped


def this_home_serve_pids() -> list[int]:
    """PIDs of serve daemons that serve THIS AIMEAT_HOME. terminate_fleet uses this to stop ONLY our
    own daemon — never another home's (the desktop's isolated serve must survive our shutdown). A pid
    whose home cannot be read is treated as NOT ours (fail-safe: leave foreign/unknown serves alone)."""
    our_home = _norm(_aimeat_home())
    return [p for p in _serve_pids() if _process_aimeat_home(p) == our_home]


# What a serve daemon's command line holds: the same match `_serve_pids` finds them by.
_SERVE_COMMAND = re.compile(r"connect.*serve")


def _windows_command_line(pid: int) -> str | None:
    """The command line of a Windows process from its PEB (x64), read the way `_process_aimeat_home`
    reads its environment, with no subprocess. None on any failure."""
    try:
        import ctypes
        import struct

        k = ctypes.windll.kernel32
        ntdll = ctypes.windll.ntdll
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        h = k.OpenProcess(0x0410, False, int(pid))  # QUERY_INFORMATION | VM_READ
        if not h:
            return None
        try:
            buf = (ctypes.c_void_p * 6)()
            if ntdll.NtQueryInformationProcess(ctypes.c_void_p(h), 0, buf, ctypes.sizeof(buf), None) != 0:
                return None

            def rd(addr: int, size: int) -> bytes | None:
                b = ctypes.create_string_buffer(size)
                n = ctypes.c_size_t()
                if not k.ReadProcessMemory(ctypes.c_void_p(h), ctypes.c_void_p(addr), b, size, ctypes.byref(n)):
                    return None
                return b.raw

            peb = buf[1]
            d = rd(peb + 0x20, 8) if peb else None
            if not d:
                return None
            pp = struct.unpack("<Q", d)[0]
            # RTL_USER_PROCESS_PARAMETERS.CommandLine, a UNICODE_STRING: Length (bytes) at 0x70, Buffer at 0x78.
            head = rd(pp + 0x70, 16)
            if not head:
                return None
            length = struct.unpack("<H", head[:2])[0]
            text = rd(struct.unpack("<Q", head[8:16])[0], length) if length else None
            return text.decode("utf-16-le", "ignore").strip() or None if text else None
        finally:
            k.CloseHandle(ctypes.c_void_p(h))
    except Exception:  # noqa: BLE001
        return None


def _command_line(pid: int) -> str | None:
    """The process's command line, or None when it cannot be read (gone, another user's, no way to ask)."""
    if os.name == "nt":
        return _windows_command_line(pid)
    try:
        raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
        return raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip() or None
    except OSError:
        pass
    try:  # macOS has no /proc
        out = subprocess.run(["ps", "-o", "command=", "-p", str(int(pid))], capture_output=True, text=True, timeout=15)
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


def _is_foreign(pid: int) -> bool:
    """True only when `pid` provably is NOT this home's serve daemon: another program, or another home's
    serve. A command line that cannot be read is not proof, and keeps the old behaviour."""
    command = _command_line(pid)
    if command is None:
        return False
    if not _SERVE_COMMAND.search(command):
        return True
    home = _process_aimeat_home(pid)
    return home is not None and home != _norm(_aimeat_home())


def is_foreign_pid(pid: int) -> bool:
    """True only when `pid` provably is not this home's serve daemon (crewaimeat.health reads it: a
    serve.json naming somebody else's live process is not a running tunnel). Imports nothing heavy."""
    return _is_foreign(pid)


def _set_aside_foreign_record() -> bool:
    """Move serve.json aside when it names a live pid that does not answer and is not this home's serve
    daemon, so `ensure_serve` starts a fresh one instead of refusing for ever. True when it was moved."""
    try:
        from aimeat_crewai.mcp_client import (
            _pid_alive,
            _probe_serve,
            _read_discovery,
            serve_discovery_path,
            serve_secret,
        )
    except Exception:  # noqa: BLE001 — a package that moved these: ensure_serve reports as before
        return False
    path = serve_discovery_path()
    doc = _read_discovery(path)
    pid = int((doc or {}).get("pid") or 0)
    if not pid or not _pid_alive(pid):
        return False  # no record, or a dead pid: ensure_serve replaces it itself
    if _probe_serve(doc["port"], pid, secret=serve_secret(doc)) or not _is_foreign(pid):
        return False
    aside = path.with_name(f"{path.name}.stale-{time.strftime('%Y%m%dT%H%M%S')}")
    try:
        os.replace(path, aside)
    except OSError as exc:
        _say(
            f"[serve-guard] serve.json names pid {pid}, which is not this home's serve daemon, and could not be moved aside: {exc}",
            err=True,
        )
        return False
    _say(
        f"[serve-guard] serve.json named pid {pid}, which is alive but is not this home's serve daemon "
        f"(a pid reused after a restart): moved the record to {aside.name} so a fresh daemon starts"
    )
    return True


def _assert_serve_json_owner(doc: dict) -> bool:
    """Make serve.json name the kept LIVE daemon described by `doc`, atomically.

    The Node daemon owns serve.json writes, but a LOSER daemon that wrote serve.json naming itself
    right before we reaped it leaves serve.json pointing at a now-dead pid — the exact stale window a
    crew's `ensure_serve(auto_start=False)` hard-crashes on ("No live serve daemon … auto_start=False"),
    which then crash-loops the crew. After the reap we re-assert the kept daemon as serve.json's owner:
    only when its pid is alive AND answers /local/status (so we never publish a doc for a dead daemon),
    and only when serve.json doesn't already name it. The write is atomic (temp file + os.replace) so a
    concurrent reader never sees a half-written file. Returns True when serve.json names the kept live
    daemon afterwards."""
    pid = doc.get("pid")
    port = doc.get("port")
    if not pid or not isinstance(port, int):
        return False
    try:
        from aimeat_crewai.mcp_client import (
            _pid_alive,
            _probe_serve,
            _read_discovery,
            serve_discovery_path,
            serve_secret,
        )
    except Exception:  # noqa: BLE001 — a future version moving these -> skip (the Node daemon still owns the file)
        return False
    path = serve_discovery_path()
    cur = _read_discovery(path)
    if cur and cur.get("pid") == pid and _pid_alive(pid):
        return True  # serve.json already names the kept live daemon — nothing to do
    # Only ever publish a doc for a daemon we can PROVE is live right now. The probe carries the kept
    # daemon's OWN secret: left to itself it looks the secret up in serve.json by port, and serve.json is
    # exactly what names another daemon here, so it would send none and read the 401 as "not live".
    if not (_pid_alive(pid) and _probe_serve(port, pid, secret=serve_secret(doc))):
        return False
    clean = {k: v for k, v in doc.items() if not str(k).startswith("_")}  # drop internal markers
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(clean, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)  # it carries the daemon's secret; the daemon writes it owner-only too
        os.replace(tmp, path)  # atomic on Windows + POSIX
        _say(f"[serve-guard] serve.json re-pointed to kept live daemon pid {pid} port {port}")
        return True
    except OSError as exc:
        _say(f"[serve-guard] could not rewrite stale serve.json: {exc}", err=True)
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def default_install_name() -> str:
    """`<computer> (<folder>)` — the name this home's connector reports when nobody chose one.

    The node lists an owner's connectors as named computers (`GET /v1/agents/v2/connectors`) and the
    owner picks one when ordering an agent. Left alone the connector reports the host name, and that
    is ONE name for every home on the machine: this checkout's fleet, a dev clone beside it and a
    desktop appliance would be three rows called the same. The folder the home sits in is what tells
    them apart, and it is the name the person gave that folder.
    """
    import socket

    host = socket.gethostname() or "computer"
    place = _aimeat_home().resolve().parent.name
    return f"{host} ({place})" if place else host


def _name_this_install() -> None:
    """Give the daemon about to be started its name, unless the environment already carries one.

    HERE, AND NOT IN A START SCRIPT, because every path that can start the daemon ends in this
    module: the fleet's start, the serve watchdog on its timer, the appliance, and a crew that has to
    reload the daemon to attach itself. A name set in one of them would change with whichever
    happened to restart the daemon last. `AIMEAT_INSTALL_NAME` in the environment wins (a hosted
    place sets the customer's own name), and the owner can rename the computer on the node anyway.

    The RUN MODES are deliberately not decided here: `resident` is a promise that a fleet host runs
    beside this daemon, and only the entrypoint that starts one can make it (scripts/start_fleet.*).
    """
    os.environ.setdefault("AIMEAT_INSTALL_NAME", default_install_name())
    # WHAT THE RUNTIME ON THIS COMPUTER CAN DO, for the same reason in the same place. The connector
    # sends it to the node for the computer, so the new-agent page can offer a choice (an agent woken
    # by a workspace's records) on a computer that carries no agent yet to ask. It is the list
    # `crew.menu` answers from, never a string typed into a start script: a script would announce a
    # feature the installed code does not have, or keep quiet about one it has.
    from crewaimeat.runtime_features import FEATURES_ENV, features

    os.environ.setdefault(FEATURES_ENV, ",".join(features()))


def _guard_pytest() -> None:
    """A test must NEVER spawn or kill a real serve daemon. Every existing test mocks these functions;
    this backstop makes a forgotten mock fail LOUD instead of silently mutating the live machine."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError("refusing to touch the serve daemon under pytest — mock serve_guard in the test")


def _patience(start_timeout: float | None) -> dict:
    """How long a daemon that was started may take to answer. Unset: the package's own minute."""
    return {} if start_timeout is None else {"start_timeout": start_timeout}


def ensure_single_serve(timeout: float = 60.0, *, start_timeout: float | None = None) -> dict:
    """Ensure EXACTLY ONE serve daemon is running and return its discovery doc.

    Serializes the check->spawn with a cross-process lock, then reaps any daemon that is not the one
    serve.json points at, and re-asserts serve.json's owner so it never names a reaped/dead pid.
    Idempotent + safe to call on a timer."""
    _guard_pytest()
    from aimeat_crewai import ensure_serve

    from crewaimeat.node_engine import serve_command

    _name_this_install()
    with _CrossProcessLock(_LOCK, timeout):
        _set_aside_foreign_record()  # a record naming a reused pid would block the start for ever
        # serve_command() resolves the connector CLI even when a JUST-installed one isn't on this
        # process's PATH yet (the appliance's engine step installs it mid-session).
        # discovers, or spawns one
        doc = ensure_serve(aimeat_command=serve_command(), auto_start=True, **_patience(start_timeout))
        _record_daemon(doc.get("pid"))  # remember our canonical daemon so the reap can ID our strays by pid
        reaped = _reap_duplicates(doc.get("pid"))
        # A reaped loser may have left serve.json naming a now-dead pid — re-point it at the kept live
        # daemon atomically so a crew's auto_start=False discovery never reads a stale (dead) pid.
        _assert_serve_json_owner(doc)
        if reaped:
            doc["_reaped_duplicates"] = reaped
        return doc


def _live_pid(port: int, doc: dict) -> int | None:
    """The pid the daemon on `port` answers with on /local/status, or None when it does not answer."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/local/status", headers=spawn_state.serve_auth_headers(doc)
    )
    try:
        with urllib.request.urlopen(request, timeout=2.0) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict) or body.get("ok") is not True:
        return None
    pid = (body.get("data") or {}).get("pid")
    return pid if isinstance(pid, int) else None


def live_serve() -> dict | None:
    """The discovery doc when this home has exactly one serve daemon and it answers, else None.

    Reads only: a file, one loopback request and the process list. It never imports aimeat_crewai, so a
    process that asks all day does not hold crewai. None means ensure_single_serve has something to do."""
    doc = spawn_state.read_json(_aimeat_home() / "serve.json")
    pid, port = (doc or {}).get("pid"), (doc or {}).get("port")
    if not doc or not isinstance(pid, int) or not isinstance(port, int) or _live_pid(port, doc) != pid:
        return None
    if any(p != pid for p in _our_serve_pids(_norm(_aimeat_home()), _load_registry())):
        return None
    return doc


# How long the child of keep_single_serve may take: ensure_single_serve waits a minute for the lock and a
# minute for the daemon it starts, and importing crewai on a busy computer takes its own time.
_CHILD_TIMEOUT_S = 300
_ANSWER = "SERVE-GUARD "


def _ensure_in_child() -> dict:
    """Run ensure_single_serve in a SHORT-LIVED child and return its discovery doc.

    ensure_single_serve needs aimeat_crewai, and importing it loads crewai, about 170 MB that stays for as
    long as the process lives. The daemon it starts is a detached node process and outlives the child. The
    child prints no secret: the caller reads the doc from serve.json."""
    _guard_pytest()
    out = subprocess.run(
        [sys.executable, "-m", "crewaimeat.serve_guard", "--answer"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_CHILD_TIMEOUT_S,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    answer = None
    for line in out.stdout.splitlines():
        if line.startswith(_ANSWER):
            answer = json.loads(line[len(_ANSWER) :])
        elif line.strip():
            print(line, flush=True)  # what the guard did (a reap, a record set aside) belongs in this log
    if answer is None:
        raise RuntimeError(f"serve guard failed (exit {out.returncode}): {(out.stderr or out.stdout)[-600:]}")
    doc = spawn_state.read_json(_aimeat_home() / "serve.json") or {}
    return {**doc, **answer}


def keep_single_serve() -> dict:
    """ensure_single_serve for a process that asks on a timer: the cheap look first, and the child only when
    there is a daemon to start or a duplicate to stop."""
    return live_serve() or _ensure_in_child()


def restart_serve(timeout: float = 60.0, *, start_timeout: float | None = None) -> dict:
    """Replace THIS home's serve daemon with a single fresh one — atomically vs the watchdog/guard.

    The connector loads its agent set ONLY at startup (no hot-reload route), so attaching a brand-new
    agent needs a restart. Doing the kill+respawn OUTSIDE the spawn lock is what produced the churn: the
    watchdog could spawn a second daemon in the gap, and serve.json transiently named the just-killed pid
    (the crew's crash trigger). Here the kill and the single respawn happen UNDER the spawn lock, and
    serve.json is re-pointed at the fresh daemon before returning — one coordinated replacement, no race."""
    _guard_pytest()
    from aimeat_crewai import ensure_serve

    from crewaimeat.node_engine import serve_command

    _name_this_install()
    with _CrossProcessLock(_LOCK, timeout):
        for pid in this_home_serve_pids():
            _kill(pid)
        _set_aside_foreign_record()
        # dead pid -> fresh spawn, waits live
        doc = ensure_serve(aimeat_command=serve_command(), auto_start=True, **_patience(start_timeout))
        _record_daemon(doc.get("pid"))
        _reap_duplicates(doc.get("pid"))
        _assert_serve_json_owner(doc)
        return doc


if __name__ == "__main__":
    d = ensure_single_serve()
    if "--answer" in sys.argv[1:]:
        print(_ANSWER + json.dumps({k: d[k] for k in ("pid", "port", "_reaped_duplicates") if k in d}), flush=True)
        sys.exit(0)
    print(
        f"[serve-guard] single serve daemon for home {_norm(_aimeat_home())}: "
        f"pid {d.get('pid')} port {d.get('port')} agents {len(d.get('agents') or [])}"
        + (f" (reaped {d['_reaped_duplicates']} duplicate(s))" if d.get("_reaped_duplicates") else "")
    )
