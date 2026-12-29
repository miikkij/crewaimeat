"""Why a worker's run ended when the agent did not end it itself: a stable code and one plain sentence.

Three ends say nothing about the agent and everything about the computer: the time limit, the memory
and the disk. The run's audit record carries `end_code` and `end_reason`, and a task that is failed for
one of them carries `<code>: <sentence>`. A program compares the code; the sentence is for the person.

WHO SEES WHAT. The spawner ends a run at its time limit, and it sees that the system ended one
(SIGKILL), so it names these two. A full disk is an exception inside the worker, so the worker names it
(`disk_full_said`, `EXIT_DISK_FULL`); the spawner looks at the free space only when a worker could not
even say that.

Nothing heavy is imported: the spawner uses this module.
"""

from __future__ import annotations

import errno
import functools
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

RUN_TIME_LIMIT = "RUN_TIME_LIMIT"
RUN_OUT_OF_MEMORY = "RUN_OUT_OF_MEMORY"
RUN_DISK_FULL = "RUN_DISK_FULL"

EXIT_DISK_FULL = 4  # run_once's exit code for a run that met a full disk (0 to 3 are in run_once's docstring)

POSIX = os.name == "posix"
SIGKILL_EXITS = (-9, 137)  # Popen says -9; a shell between us and the worker says 128 + 9
FULL_BELOW_BYTES = 1024 * 1024  # less free space than this is a full disk


def reason(code: str, seconds: float | None = None) -> str:
    """The sentence for `code`: what happened, and what the person can do."""
    if code == RUN_TIME_LIMIT:
        limit = f" ({seconds:.0f} seconds)" if seconds else ""
        return (
            f"the run took longer than one run may take on this computer{limit}, so it was ended. Give the "
            "agent a smaller job, or split the job into several tasks"
        )
    if code == RUN_OUT_OF_MEMORY:
        return (
            "the computer ran out of memory, and the system ended the run. Give the agent a smaller job, or "
            "use a computer with more memory"
        )
    if code == RUN_DISK_FULL:
        return (
            "the disk of the computer is full, so the run could not finish. Free space on it, or use a "
            "computer with a larger disk, and then start the task again"
        )
    raise KeyError(code)


def message(code: str, seconds: float | None = None) -> str:
    """What a failed task carries."""
    return f"{code}: {reason(code, seconds)}."


# ── memory ────────────────────────────────────────────────────────────────────────────────────────
def oom_kills(proc: Path = Path("/proc"), cgroup: Path = Path("/sys/fs/cgroup")) -> int | None:
    """How many processes the system has ended for memory in this process's cgroup (v2). None when it
    cannot be read: not Linux, cgroup v1, or a container that does not show it."""
    try:
        lines = (proc / "self" / "cgroup").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    own = next((line[3:] for line in lines if line.startswith("0::")), None)
    if own is None:
        return None
    # A container with its own cgroup namespace reads "/", and one without it a path of the host that
    # its mount does not hold: there the mount's root is the container itself.
    for folder in (cgroup / own.strip().lstrip("/"), cgroup):
        try:
            for line in (folder / "memory.events").read_text(encoding="utf-8").splitlines():
                name, _, count = line.partition(" ")
                if name == "oom_kill":
                    return int(count)
        except (OSError, ValueError):
            continue
    return None


def ended_for_memory(exit_code: int, before: int | None, after: int | None) -> bool:
    """Did the system end a worker for memory? Ask it only for a worker that this program did not kill.

    SIGKILL alone is not enough where the count can be read: a person may have sent it."""
    if not POSIX or exit_code not in SIGKILL_EXITS:
        return False
    return before is None or after is None or after > before


# ── disk ──────────────────────────────────────────────────────────────────────────────────────────
class DiskFull(RuntimeError):
    """A run met a full disk. Its text is what the task carries."""


_disk_full_seen = False


def is_disk_full(exc: BaseException | None) -> bool:
    """Is `exc`, or what caused it, a write to a full disk? SQLite says it in its own code (13)."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
            return True
        if getattr(exc, "sqlite_errorcode", None) == 13:
            return True
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return False


def note_disk_full(exc: BaseException | None) -> bool:
    """`is_disk_full`, and remember it for this worker's exit code."""
    global _disk_full_seen
    if is_disk_full(exc):
        _disk_full_seen = True
        return True
    return False


def disk_full_seen() -> bool:
    return _disk_full_seen


def disk_full_said(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Make `fn` raise `DiskFull` with the code and the sentence in place of a bare "No space left on
    device". The daemon writes the exception's text into the task it fails."""

    @functools.wraps(fn)
    def _said(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except DiskFull:
            raise
        except Exception as exc:
            if not note_disk_full(exc):
                raise
            raise DiskFull(message(RUN_DISK_FULL)) from exc

    return _said


def disk_is_full(path: Path) -> bool:
    """Is there no room left where `path` is? False when that cannot be read."""
    try:
        return shutil.disk_usage(path).free < FULL_BELOW_BYTES
    except OSError:
        return False
