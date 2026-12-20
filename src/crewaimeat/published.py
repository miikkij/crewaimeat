"""What this runtime last wrote to the node about one agent, kept as a digest per kind, so a start writes
only what changed.

WHY. A worker's start wrote the agent's capabilities, services, offers, README and model road to the node
on every start, whether or not any of it had changed: 814 worker starts in eight days, nearly all of them
rewriting the same values. Nothing on the node needs the repetition. A memory record has no expiry unless
its writer sets one (aimeat-protocol services/memory/write.ts, `ttlHours: input.ttlHours ?? null`), the
capability set and the offers are stored with no time anyone reads (services/agent/profile-write.ts
setAgentCapabilities; services/exchange/projection.ts reads the offers' content), the runtime report's
`reportedAt` is read by nothing (only its `llm` is, in services/own-key-coverage.ts), and an agent's
`lastSeen` is touched by every authenticated request (auth/middleware.ts), not by these writes. Measured
2026-12-20 on a local node: these writes, and the two reads the offer's sample took, were 6 of the 14 node
calls a start made before its first task.

HOW. `digest(value)` is a sha256 of the value as JSON with sorted keys, so the digest changes exactly
when the content does. A digest is REMEMBERED ONLY AFTER THE NODE TOOK THE WRITE: a refused or
unanswered write leaves the old digest (or none), and the next start writes again. A crew-file change
changes the built value and so the digest, and the next start writes it, as before.

WHERE. One small JSON file per agent in the connector home, `<home>/logs/.published/<stem>.json`, the
stem being `agent_file_stem` (`name_owner_node` for a full identity), so two owners' agents of one name
keep their own. A deleted agent's file goes with its other runtime files (`agent_files.runtime_files`).
A file that cannot be read or written costs a write, never a run: unknown means "write it".
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

from crewaimeat.agent_manifest import agent_file_stem

_LOCK = threading.Lock()


def digest(value: Any) -> str:
    """The content's digest: sha256 over canonical JSON (sorted keys, no whitespace)."""
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def path_for(agent: str) -> Path:
    from crewaimeat._home import aimeat_home

    return aimeat_home() / "logs" / ".published" / f"{agent_file_stem(agent)}.json"


def _read(agent: str) -> dict:
    p = path_for(agent)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        print(f"[{agent}] {p.name}: unreadable ({exc!r}); everything is written again", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


def _write(agent: str, data: dict) -> None:
    p = path_for(agent)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, sort_keys=True, indent=1), encoding="utf-8")
        os.replace(tmp, p)
    except OSError as exc:
        print(f"[{agent}] {p.name}: not saved ({exc!r}); the next start writes again", file=sys.stderr)


def unchanged(agent: str, kind: str, value: Any) -> bool:
    """True when `value` is what was last written to the node as `kind` for `agent`."""
    with _LOCK:
        return _read(agent).get(kind) == digest(value)


def remember(agent: str, kind: str, value: Any) -> None:
    """Record that the node took `value` as `kind`. Call only after the write was accepted."""
    with _LOCK:
        data = _read(agent)
        data[kind] = digest(value)
        _write(agent, data)


def forget(agent: str, *kinds: str) -> None:
    """Drop the named digests (all of them with no kinds), so the next look writes them again."""
    with _LOCK:
        data = _read(agent)
        if not data:
            return
        for kind in kinds or tuple(data):
            data.pop(kind, None)
        _write(agent, data)


def accepted(answer: Any) -> bool:
    """Whether a `_aimeat_call` answer says the node took the write: something came back, and it is not
    the `{"ok": False}` shape a refusal has."""
    if not answer:
        return False
    return not (isinstance(answer, dict) and answer.get("ok") is False)
