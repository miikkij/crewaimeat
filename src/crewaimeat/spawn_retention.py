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

Free of crewai and every heavy import, like `spawn_state`: the spawner imports this.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from crewaimeat import spawn_state

LOG_DAYS_ENV = "SPAWN_LOG_RETENTION_DAYS"
AUDIT_DAYS_ENV = "SPAWN_AUDIT_RETENTION_DAYS"
LOG_DAYS_DEFAULT = 60  # the owner's number, 2026-12-21
AUDIT_DAYS_DEFAULT = 180  # the owner's number, 2026-12-21
# Once a day, and once at the spawner's start (the start is the pass after a long stop).
INTERVAL_S = 24 * 3600.0

_DAY_S = 86400.0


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


def run_pass(running: Callable[[], Iterable[tuple[str, str]]], say: Callable[[str], None]) -> Sweep:
    """One pass with the environment's retention, said in one line."""
    log_days = retention_days(LOG_DAYS_ENV, LOG_DAYS_DEFAULT)
    audit_days = retention_days(AUDIT_DAYS_ENV, AUDIT_DAYS_DEFAULT)
    try:
        result = sweep(log_days, audit_days, running())
    except Exception as exc:  # noqa: BLE001 — a cleanup must never stop the spawner; say why instead
        say(f"[spawner] retention: pass FAILED {type(exc).__name__}: {exc}")
        return Sweep(failed=1)
    say(result.line(log_days, audit_days))
    return result


def loop(
    stop: object,
    running: Callable[[], Iterable[tuple[str, str]]],
    say: Callable[[str], None],
    interval_s: float = INTERVAL_S,
) -> None:
    """A pass now, then one every `interval_s` until `stop` (a threading.Event) is set."""
    while True:
        run_pass(running, say)
        if stop.wait(interval_s):  # type: ignore[attr-defined]
            return
