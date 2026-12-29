"""How long the spawner keeps a run's log and its audit record, and the pass that removes older ones.

Each worker leaves two files: its console log (`spawn/logs/<agent>-<run>.log`) and its audit record
(`spawn/audit/<agent>/<run>.json`). Before this module only `Spawner.forget_departed` removed them,
when an agent left the node, so a home that keeps its agents kept every run forever. Measured on the
fleet's own home on 2026-12-21: `spawn/` held 522 MB, 11 625 logs (472 MB) and 12 152 audit records,
the oldest from 2026-08-31. A hosted place keeps the same under `/data/crew/.aimeat/spawn` on the
customer's disk.

THE NUMBERS ARE THE OWNER'S (Jouni, 2026-12-21): logs 60 days, audit records 180 days. Each can be
changed per place in the environment, `SPAWN_LOG_RETENTION_DAYS` and `SPAWN_AUDIT_RETENTION_DAYS`
(whole days; 0 keeps everything). A value that is not a whole number removes nothing and says so on
every pass: a typo must not become a retention nobody chose.

What reads these files, and how old (read 2026-12-21): `agent_files` lists all of an agent's runs to
remove them (any age); the agency cockpit's `procs.tail` shows an agent's two newest logs; the
suositus 01 count reads audit records from 2026-12-20. `crewaimeat stats`, `costs`, the TUI and
doctor read none of them (stats has its own `<home>/stats/`).

A run that is still going keeps its files whatever their age: its log is being written and the
spawner merges its audit record when it ends. Those runs are the ones in `spawn/running/*.pid` plus
the ones the spawner itself holds (`protected`), so a pid file lost in a crash does not expose a run.

THREE MORE KINDS IN THE CONNECTOR HOME grew without a limit (read 2026-12-29). The first two are kept for
good unless the computer sets a number of days; a rented computer with a small disk does:

- `stats/runs-YYYY-MM.jsonl` (`SPAWN_STATS_RETENTION_DAYS`, 0). `crewaimeat stats` and the rollup read
  30 days unless `--days` asks for more; 400 days keeps the same month of the year before.
- `media/*.png` (`SPAWN_MEDIA_RETENTION_DAYS`, 0). `map_snapshot` writes a map there. No code reads it
  back, but it is the only copy when the upload to the node failed.
- `serve.log`, 100 MB (`SERVE_LOG_MAX_MB`, 0 = no limit). No code reads it. The connector holds it open
  for append, so it cannot be renamed: the content is copied to `serve.log.1`, which replaces the copy
  before it, and the file is emptied in place. A line written between the two steps is lost. Only on
  POSIX, where an inherited handle still appends. On Windows the child process writes on at its old
  position, so the log is left as it is and the pass says that it is over the limit.

NEVER TOUCHED HERE: `local_memory.db`, `brains.db` and `crew_memory/`. They are what the agents
remember, not a trace of a run, and only the owner of the agent decides about them.

Free of crewai and every heavy import, like `spawn_state`: the spawner imports this.
"""

from __future__ import annotations

import os
import shutil
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from crewaimeat import run_end, spawn_state

LOG_DAYS_ENV = "SPAWN_LOG_RETENTION_DAYS"
AUDIT_DAYS_ENV = "SPAWN_AUDIT_RETENTION_DAYS"
STATS_DAYS_ENV = "SPAWN_STATS_RETENTION_DAYS"
MEDIA_DAYS_ENV = "SPAWN_MEDIA_RETENTION_DAYS"
SERVE_LOG_MB_ENV = "SERVE_LOG_MAX_MB"
LOG_DAYS_DEFAULT = 60  # the owner's number, 2026-12-21
AUDIT_DAYS_DEFAULT = 180  # the owner's number, 2026-12-21
STATS_DAYS_DEFAULT = 0  # keep everything until the computer sets a number
MEDIA_DAYS_DEFAULT = 0  # the same: a map here can be the only copy
SERVE_LOG_MB_DEFAULT = 100
# Once a day, and once at the spawner's start (the start is the pass after a long stop).
INTERVAL_S = 24 * 3600.0
# serve.log has a limit by size, and an error that repeats can pass it in less than a day.
SERVE_LOG_INTERVAL_S = 3600.0
CAN_TRIM_OPEN_LOG = os.name == "posix"

_DAY_S = 86400.0
_MB = 1_000_000


def retention_days(env: str, default: int) -> int | None:
    """Days to keep from `env`, else `default`. 0 = keep everything. None = the value is not a whole
    number of days, and nothing is removed until it is."""
    raw = os.environ.get(env)
    if raw is None or not raw.strip():
        return default
    try:
        days = int(raw.strip())
    except ValueError:
        return None
    return days if days >= 0 else None


@dataclass
class Sweep:
    """What one pass did, for the one line the spawner prints."""

    logs: int = 0
    log_bytes: int = 0
    audits: int = 0
    audit_bytes: int = 0
    kept_running: int = 0
    failed: int = 0
    # What went from the connector home beside `spawn/`: said only when something did.
    home: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def line(self, log_days: int | None, audit_days: int | None) -> str:
        def part(kind: str, count: int, size: int, days: int | None) -> str:
            if days is None:
                return f"{kind} NOT CLEANED"
            if days == 0:
                return f"{kind} all kept (retention 0)"
            return f"removed {count} {kind} ({size / 1_000_000:.1f} MB, older than {days} d)"

        parts = [
            part("run logs", self.logs, self.log_bytes, log_days),
            part("audit records", self.audits, self.audit_bytes, audit_days),
            *self.home,
        ]
        if self.kept_running:
            parts.append(f"{self.kept_running} old file(s) kept for a run still going")
        if self.failed:
            parts.append(f"{self.failed} file(s) could not be removed")
        tail = f"; {'; '.join(self.notes)}" if self.notes else ""
        return f"[spawner] retention: {', '.join(parts)}{tail}"


def running_files(extra: Iterable[tuple[str, str]] = ()) -> set[Path]:
    """The log and audit paths of every run still going: the pid files on disk, plus `extra`
    (agent, run_id) pairs the caller holds in memory."""
    keep: set[Path] = set()
    rdir = spawn_state.running_dir()
    if rdir.is_dir():
        for pf in rdir.glob("*.pid"):
            run_id = (spawn_state.read_json(pf) or {}).get("run_id")
            if isinstance(run_id, str) and run_id:
                # The pid file is named after the agent already made safe, the same way the log is.
                keep.add(spawn_state.spawn_dir() / "logs" / f"{pf.stem}-{spawn_state._safe(run_id)}.log")
                keep.add(spawn_state.spawn_dir() / "audit" / pf.stem / f"{spawn_state._safe(run_id)}.json")
    for agent, run_id in extra:
        keep.add(spawn_state.log_file(agent, run_id))
        keep.add(spawn_state.audit_file(agent, run_id))
    return keep


def _remove_older(files: Iterable[Path], cutoff: float, keep: set[Path], sweep: Sweep) -> tuple[int, int]:
    count = size = 0
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue  # gone already (a forget, another pass)
        if st.st_mtime >= cutoff:
            continue
        if p in keep:
            sweep.kept_running += 1
            continue
        try:
            p.unlink()
        except OSError:
            sweep.failed += 1  # Windows: a file another process still holds open
            continue
        count += 1
        size += st.st_size
    return count, size


def _files(directory: Path) -> Iterable[Path]:
    if not directory.is_dir():
        return ()
    return (p for p in directory.iterdir() if p.is_file())


def sweep(
    log_days: int | None,
    audit_days: int | None,
    running: Iterable[tuple[str, str]] = (),
    now: float | None = None,
) -> Sweep:
    """Remove run logs older than `log_days` and audit records older than `audit_days` (by the
    time each file was last written). 0 or None for either removes none of that kind."""
    result = Sweep()
    now = time.time() if now is None else now
    keep = running_files(running)
    spawn = spawn_state.spawn_dir()
    if log_days is None:
        result.notes.append(f"{LOG_DAYS_ENV}={os.environ.get(LOG_DAYS_ENV)!r} is not a whole number of days")
    elif log_days > 0:
        result.logs, result.log_bytes = _remove_older(_files(spawn / "logs"), now - log_days * _DAY_S, keep, result)
    if audit_days is None:
        result.notes.append(f"{AUDIT_DAYS_ENV}={os.environ.get(AUDIT_DAYS_ENV)!r} is not a whole number of days")
    elif audit_days > 0:
        audit_root = spawn / "audit"
        folders = [d for d in audit_root.iterdir() if d.is_dir()] if audit_root.is_dir() else []
        records = (p for d in folders for p in _files(d))
        result.audits, result.audit_bytes = _remove_older(records, now - audit_days * _DAY_S, keep, result)
    # The per-agent audit folders stay even when empty: a worker may be creating its first record in
    # one at this moment (merge_audit makes the folder, then the file), and an empty folder costs nothing.
    return result


def sweep_home(result: Sweep, now: float | None = None) -> None:
    """Remove old stats and media files, with the environment's days. Only the names this package writes."""
    now = time.time() if now is None else now
    home = spawn_state.aimeat_home()
    for kind, folder, pattern, env, default in (
        ("stats files", "stats", "runs-*.jsonl", STATS_DAYS_ENV, STATS_DAYS_DEFAULT),
        ("media files", "media", "*.png", MEDIA_DAYS_ENV, MEDIA_DAYS_DEFAULT),
    ):
        days = retention_days(env, default)
        if days is None:
            result.notes.append(f"{env}={os.environ.get(env)!r} is not a whole number of days")
        elif days > 0:
            files = [p for p in _files(home / folder) if p.match(pattern)]
            count, size = _remove_older(files, now - days * _DAY_S, set(), result)
            if count:
                result.home.append(f"removed {count} {kind} ({size / _MB:.1f} MB, older than {days} d)")


def trim_serve_log() -> str | None:
    """Empty serve.log when it is over its limit, with its content kept in serve.log.1. Returns what
    to say, or None when there was nothing to do."""
    limit = retention_days(SERVE_LOG_MB_ENV, SERVE_LOG_MB_DEFAULT)
    if limit is None:
        return f"{SERVE_LOG_MB_ENV}={os.environ.get(SERVE_LOG_MB_ENV)!r} is not a whole number of megabytes"
    log = spawn_state.aimeat_home() / "serve.log"
    try:
        size = log.stat().st_size
    except OSError:
        return None  # no connector has written here
    if limit == 0 or size <= limit * _MB:
        return None
    if not CAN_TRIM_OPEN_LOG:
        return (
            f"serve.log is {size / _MB:.0f} MB, over its limit of {limit} MB, and was left: it cannot be "
            "emptied on this system while the connector writes to it"
        )
    said = f"serve.log was over {limit} MB: its content is now in serve.log.1"
    try:
        try:
            with log.open("rb") as source, log.with_name("serve.log.1").open("wb") as copy:
                shutil.copyfileobj(source, copy)
        except OSError as exc:
            if not run_end.is_disk_full(exc):
                raise
            # The space matters more than the old lines: what fitted in the copy is what is kept.
            said = f"serve.log was over {limit} MB and was emptied, not all of it copied: the disk is full"
        os.truncate(log, 0)
    except OSError as exc:
        return f"serve.log could not be trimmed: {type(exc).__name__}: {exc}"
    return said


def run_pass(running: Callable[[], Iterable[tuple[str, str]]], say: Callable[[str], None]) -> Sweep:
    """One pass with the environment's retention, said in one line."""
    log_days = retention_days(LOG_DAYS_ENV, LOG_DAYS_DEFAULT)
    audit_days = retention_days(AUDIT_DAYS_ENV, AUDIT_DAYS_DEFAULT)
    try:
        result = sweep(log_days, audit_days, running())
        sweep_home(result)
        trimmed = trim_serve_log()
    except Exception as exc:  # noqa: BLE001 — a cleanup must never stop the spawner; say why instead
        say(f"[spawner] retention: pass FAILED {type(exc).__name__}: {exc}")
        return Sweep(failed=1)
    if trimmed:
        result.notes.append(trimmed)
    say(result.line(log_days, audit_days))
    return result


def _look_at_serve_log(say: Callable[[str], None]) -> None:
    """The look between two daily passes. What it cannot do is said once a day, by the pass."""
    if not CAN_TRIM_OPEN_LOG or retention_days(SERVE_LOG_MB_ENV, SERVE_LOG_MB_DEFAULT) is None:
        return
    try:
        trimmed = trim_serve_log()
    except Exception as exc:  # noqa: BLE001 — as in run_pass: say why, never stop the thread
        trimmed = f"serve.log FAILED {type(exc).__name__}: {exc}"
    if trimmed:
        say(f"[spawner] retention: {trimmed}")


def loop(
    stop: object,
    running: Callable[[], Iterable[tuple[str, str]]],
    say: Callable[[str], None],
    interval_s: float = INTERVAL_S,
) -> None:
    """A pass now, then one every `interval_s` until `stop` (a threading.Event) is set. Between two
    passes only the size of serve.log is looked at, every `SERVE_LOG_INTERVAL_S`."""
    while True:
        run_pass(running, say)
        due = time.monotonic() + interval_s
        while (left := due - time.monotonic()) > 0:
            if stop.wait(min(left, SERVE_LOG_INTERVAL_S)):  # type: ignore[attr-defined]
                return
            _look_at_serve_log(say)
