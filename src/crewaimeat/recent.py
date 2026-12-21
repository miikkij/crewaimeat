"""One deterministic pass, once per worker: a result this recent in the same process answers again.

A spawned worker runs the crew's `idle_hook` once at its start (run_once), and a crew whose task is
the same pass (`on_task`) then ran it a second time in the same minute, for the same answer:
workflow-inspector inspected the evening workflow twice in each run after 18:30 (35 s each), postman
swept the mail twice. The node's schedule sets the cadence; the second pass added nothing.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

REUSE_SECONDS = 120.0
_DONE: dict[str, tuple[float, Any]] = {}
_LOCK = threading.Lock()


def once(key: str, fn: Callable[[], Any], *, within: float = REUSE_SECONDS) -> Any:
    """`fn()`, unless the same `key` ran in this process less than `within` seconds ago: then that
    run's result. A pass that raised is not kept, so the next call runs it again."""
    now = time.monotonic()
    with _LOCK:
        kept = _DONE.get(key)
    if kept is not None and now - kept[0] < within:
        return kept[1]
    result = fn()
    with _LOCK:
        _DONE[key] = (time.monotonic(), result)
    return result


def forget() -> None:
    with _LOCK:
        _DONE.clear()
