"""Single source of truth for the AIMEAT connector home (the directory holding serve.json, tokens/,
agents/, config.yaml, and the serve daemon).

Resolution (mirrors the connector's own precedence):
  1. aimeat-crewai >= 0.6.0 ships `aimeat_crewai.paths.aimeat_home()` — prefer it so we never drift
     from the package (AIMEAT_HOME env wins, else <cwd>/.aimeat).
  2. Fallback for 0.5.0 (no paths module): AIMEAT_HOME env wins, else ~/.aimeat (the 0.5.0 default).

The fleet PINS AIMEAT_HOME in every entrypoint (start_fleet / serve_watchdog / spawner_watchdog → inherited
by the spawner's workers and the host), so the env is set and BOTH branches agree on the
pinned path regardless of the process's cwd. The fallback's base only matters for a bare standalone run
with no env set. Use this everywhere instead of duplicating `os.environ.get("AIMEAT_HOME") or ~/.aimeat`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def aimeat_home() -> Path:
    """The resolved AIMEAT connector home directory."""
    try:
        from aimeat_crewai.paths import aimeat_home as _pkg_home  # 0.6.0+

        return Path(_pkg_home())
    except Exception:  # noqa: BLE001 — 0.5.0 has no paths module; fall back to the env/legacy default
        env = os.environ.get("AIMEAT_HOME")
        return Path(env) if env else (Path.home() / ".aimeat")


def serve_json_path() -> Path:
    """Path of the serve daemon's discovery file (`<AIMEAT_HOME>/serve.json`)."""
    return aimeat_home() / "serve.json"


# Where the connector files an agent's credential in its home (aimeat src/cli/connect/keychain.ts
# listAllTokens: `tokens/<name>@<owner>.token`, a bearer; agent-key.ts listAllAgentKeys:
# `keys/<name>@<owner>.key`, a key, every agent enrolled since 2026-09). One list, read by
# `credentials` (whose agent is this file) and `health` (how many agents this home carries).
CREDENTIAL_FOLDERS: tuple[tuple[str, str], ...] = (("tokens", ".token"), ("keys", ".key"))


def credential_count(home: Path, *, anchors: bool = False) -> int:
    """How many agent credentials `home` holds: what the connector itself loads at start.

    The computer's connector anchor (see `anchor_identities`) is left out unless `anchors` is true:
    it holds the connection and does no work, so it is not an agent this runtime runs.
    """
    skip = set() if anchors else anchor_identities(home) | _anchor_rows(home)
    n = 0
    for folder, suffix in CREDENTIAL_FOLDERS:
        try:
            n += sum(
                1 for p in (home / folder).iterdir() if p.name.endswith(suffix) and p.name[: -len(suffix)] not in skip
            )
        except OSError:
            continue
    return n


# THE CONNECTOR ANCHOR (aimeat src/services/agent/anchor.ts, aimeat-protocol 2026-12-21). An identity
# that holds this computer's connection, takes on the agents the owner approves, reads the owner's
# agent list and does nothing else: no task, no message, no crew file. The node leaves it out of the
# owner's agent list, so to every reader here it would look like an agent the node "no longer lists"
# (retire --forget would delete its key, doctor would call it a ghost). Two local marks name it, and
# either one is enough: its per-agent config says `anchor: true` (written by `aimeat connect anchor`,
# and the one a program reads while no serve daemon runs), and its serve.json row carries
# `anchor: true` (the connector copies the config). The node's tag is the authority behind both.
ANCHOR_MARK = "anchor"


def is_anchor_row(row: object) -> bool:
    """Is this serve.json `agents[]` row the computer's connector anchor?"""
    return isinstance(row, dict) and row.get(ANCHOR_MARK) is True


def anchor_identities(home: Path) -> set[str]:
    """`name@owner` of every connector anchor in `home`, read from `agents/<owner>/<name>/config.yaml`."""
    found: set[str] = set()
    try:
        owners = [p for p in (home / "agents").iterdir() if p.is_dir()]
    except OSError:
        return found
    for owner in owners:
        try:
            names = [p for p in owner.iterdir() if p.is_dir()]
        except OSError:
            continue
        for name in names:
            try:
                text = (name / "config.yaml").read_text(encoding="utf-8")
            except OSError:
                continue
            if any(line.strip() == f"{ANCHOR_MARK}: true" for line in text.splitlines()):
                found.add(f"{name.name}@{owner.name}")
    return found


def _anchor_rows(home: Path) -> set[str]:
    """`name@owner` of every connector anchor that `home`'s serve.json marks."""
    try:
        rows = json.loads((home / "serve.json").read_text(encoding="utf-8")).get("agents") or []
        return {f"{r.get('agent')}@{r.get('owner')}" for r in rows if is_anchor_row(r)}
    except (OSError, ValueError, AttributeError, TypeError):
        return set()


def anchor_names(home: Path, serve_doc: dict | None = None) -> set[str]:
    """The bare names of this home's connector anchors, from its configs and from `serve_doc`'s rows."""
    names = {ident.split("@", 1)[0] for ident in anchor_identities(home)}
    for row in (serve_doc or {}).get("agents") or []:
        if is_anchor_row(row) and row.get("agent"):
            names.add(str(row["agent"]))
    return names
