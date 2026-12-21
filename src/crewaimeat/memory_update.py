"""One read-modify-write of a node memory key that cannot lose another writer's change.

WHY. A key that two runs rebuild by reading it, changing the value in code and writing it back loses
the first writer's change when the two overlap: both read the same list, and the second write is built
from a list that does not have the first one's entries. Measured on a local node (suositus 11, osa B,
tests/test_memory_version_live.py): editorial-writer runs two tasks at once, and two editions that
finished together left one of them off the Sanomat front-page index `newspaper.frontpage`, while both
writers answered "OK". Nothing failed and nobody was told.

HOW. The node's optimistic lock: the write sends the version it read as `expected_version` (0 for a key
that is not there yet), and the node refuses it with VERSION_CONFLICT when the key has moved since
(aimeat-protocol services/memory/write.ts; connector 4.9.0 forwards the field). On a conflict the key
is read again and the change is made again from what is there now, at most ATTEMPTS times. When every
attempt meets a newer version, or the node refuses for any other reason, the update raises and says
why: an update that did not land is never reported as written.

A read that could not be made is not "the key is empty". Only the node's NOT_FOUND starts from
nothing; a read that got no answer raises, because writing over a list nobody could read is the same
loss by another road.

Use it only where two writers of one key are possible and the loss was shown; a write whose value does
not come from what it read gains nothing from it.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

from crewaimeat.aimeat_crew import _aimeat_call

# Each conflict means another writer landed in between, which a re-read takes in. Five is far more
# than the writers one key has (two concurrent tasks of one agent); running out says the key is being
# rewritten without pause, which a person should look at rather than a sixth try.
ATTEMPTS = 5


class MemoryUpdateFailed(RuntimeError):
    """The update did not land. The message says why, in the node's words where there are some."""


def _refusal(answer: Any) -> tuple[str, str] | None:
    if isinstance(answer, dict) and answer.get("ok") is False:
        err = answer.get("error") or {}
        return str(err.get("code") or "REFUSED"), str(err.get("message") or "")
    return None


def read_with_version(agent_name: str, key: str) -> tuple[Any, int]:
    """`(value, version)` of the agent's own key; `(None, 0)` when the node says it is not there."""
    answer = _aimeat_call(agent_name, "aimeat_memory_read", {"key": key}, quiet=True, return_error=True)
    refused = _refusal(answer)
    if refused:
        if refused[0] == "NOT_FOUND":
            return None, 0
        raise MemoryUpdateFailed(f"Reading {key} failed: {refused[0]}: {refused[1]}")
    if not isinstance(answer, dict):
        raise MemoryUpdateFailed(f"Reading {key} got no answer, so it was not written over")
    version = answer.get("version")
    # The refusal envelope carries the protocol's "v1" under the same name; a record's version is a number.
    if not isinstance(version, int) or isinstance(version, bool):
        raise MemoryUpdateFailed(f"Reading {key} answered without a record version ({version!r})")
    return answer.get("value"), version


def update_key(
    agent_name: str,
    key: str,
    change: Callable[[Any], Any],
    *,
    visibility: str,
    tags: list[str] | None = None,
) -> Any:
    """Read `key`, write `change(value)` back unless the key moved in between, and answer what was
    written. `change` gets None for a key that is not there and is called again after each conflict,
    so it must build its answer from its argument alone."""
    last = ""
    for _attempt in range(ATTEMPTS):
        current, version = read_with_version(agent_name, key)
        value = change(current)
        payload: dict[str, Any] = {"key": key, "value": value, "visibility": visibility, "expected_version": version}
        if tags:
            payload["tags"] = list(tags)
        # quiet: a conflict is the lock doing its work, and every other refusal is raised below in the
        # node's words, so the connector's own "failed" line would only say it twice or wrongly.
        answer = _aimeat_call(agent_name, "aimeat_memory_write", payload, quiet=True, return_error=True)
        refused = _refusal(answer)
        if refused is None and answer is not None:
            return value
        if refused is None:
            raise MemoryUpdateFailed(f"Writing {key} got no answer from the node")
        if refused[0] != "VERSION_CONFLICT":
            raise MemoryUpdateFailed(f"Writing {key} was refused: {refused[0]}: {refused[1]}")
        last = refused[1]
        print(f"[{agent_name}] {key} changed while it was being updated; reading it again", file=sys.stderr)
    raise MemoryUpdateFailed(f"{key} changed under every one of {ATTEMPTS} attempts, so it was not written. {last}")
