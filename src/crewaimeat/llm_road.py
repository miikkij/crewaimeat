"""Tell the node which ROAD an agent's model calls take: 'node' (its /v1/llm, with the agent's own
credential) or 'machine' (a provider, with a key on the machine the crew runs on).

WHY. An owner who saves their own AI key on their node expects their agents to use it. The node can
only say "your key reaches your crews" when every one of them reported the node road
(GET /v1/chat/status `own_key.agents`, the owner's AI page). Nothing in crewaimeat reported it, so the
answer was always "unknown" (aimeat-protocol brief doc-muqud1ah2zvl, 2026-10-02).

WHEN. `llm.report_road` resolves the road at a worker's start and `llm.get_llm` on every build; this
reports it only when what it would say differs from what the node last ACCEPTED, which is kept on disk
(`crewaimeat.published`, kind `llm_road`), so a new process does not say it again. Until 2026-12-20 the
memory was the process's own, and every spawned worker (one per run) reported its road anew. What it
says changes when the owner switches the agent to the node or back, when a JSON definition's revision
moves, or with the runtime's version. A report the node refuses is logged, not repeated by the same
process, and not remembered, so the next process tries again: since aimeat-protocol 6e999056d an agent
reports ITSELF with no permission word, and an older node that still wants agent:write will want it
next time too.

WHAT. `aimeat_agent_runtime_report` replaces the agent's runtime record, so it carries everything this
side knows: the kind (a JSON crew-def, or a python crew file), the runtime and its version, the road,
for a JSON crew the definition revision that is live, and (suositus 10, 2026-12-21) which crewaimeat
commit runs and, for a python crew, the crew file and its sha256. The commit comes from the git checkout
the package runs from, else from what a fleet image baked in (env CREWAIMEAT_COMMIT, or the file
CREWAIMEAT_COMMIT beside the checkout: aimeat-commercial images/Dockerfile.crew.git), else it is left out
and the runtime's version is all the record says. A value this side cannot read is left out, never guessed.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import threading
from functools import lru_cache
from pathlib import Path

_LOCK = threading.Lock()
# agent -> the (road, revision) last reported, so a road is said once and a change is said at once.
_REPORTED: dict[str, tuple[str, int | None]] = {}
# agent -> the live JSON definition's revision (None: a definition without one). Absent: a python crew.
_DEFINITIONS: dict[str, int | None] = {}


def note_definition(agent_name: str, revision) -> None:
    """A JSON crew's definition was loaded: it is a crew-def, at this revision."""
    rev = revision if isinstance(revision, int) and not isinstance(revision, bool) else None
    with _LOCK:
        _DEFINITIONS[agent_name] = rev


def _runtime() -> str:
    try:
        from importlib.metadata import version

        return f"crewaimeat {version('crewaimeat')}"
    except Exception:  # noqa: BLE001 -- a checkout without metadata still runs
        return "crewaimeat unknown"


# The checkout this package runs from: src/crewaimeat/llm_road.py -> the repository (or /opt/crewfive in a
# fleet image, where the package is installed from the checkout in place).
_CHECKOUT = Path(__file__).resolve().parents[2]
_SHA = re.compile(r"^[0-9a-f]{7,40}$")


@lru_cache(maxsize=1)
def runtime_commit() -> str | None:
    """The crewaimeat commit this process runs, or None when nothing here says.

    A git checkout answers itself (its HEAD, read from its files); a fleet image (a git archive with no .git) carries the commit it was
    built from as CREWAIMEAT_COMMIT and as a file beside the checkout. Read once per process: the code a
    process runs does not change under it."""
    head = _git_head(_CHECKOUT / ".git")
    if head:
        return head
    baked = (os.environ.get("CREWAIMEAT_COMMIT") or "").strip().lower()
    if not baked:
        try:
            baked = (_CHECKOUT / "CREWAIMEAT_COMMIT").read_text(encoding="utf-8").strip().lower()
        except OSError:
            baked = ""
    return baked if _SHA.match(baked) else None


def _git_head(dot_git: Path) -> str | None:
    """HEAD's commit, read from the repository's own files (no git process: a worker starts per run).

    `.git` is a directory, or in a worktree a file naming the real one (`gitdir: ...`), whose `commondir`
    holds the shared refs. HEAD is a sha (detached) or `ref: refs/heads/<name>`, found as a loose ref or
    in packed-refs."""
    try:
        if dot_git.is_file():
            line = dot_git.read_text(encoding="utf-8").strip()
            if not line.startswith("gitdir:"):
                return None
            git_dir = (dot_git.parent / line[len("gitdir:") :].strip()).resolve()
        elif dot_git.is_dir():
            git_dir = dot_git
        else:
            return None
        common = git_dir
        if (git_dir / "commondir").is_file():
            common = (git_dir / (git_dir / "commondir").read_text(encoding="utf-8").strip()).resolve()
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if _SHA.match(head):
            return head
        if not head.startswith("ref:"):
            return None
        ref = head[len("ref:") :].strip()
        for base in (git_dir, common):
            loose = base / ref
            if loose.is_file():
                sha = loose.read_text(encoding="utf-8").strip()
                return sha if _SHA.match(sha) else None
        packed = common / "packed-refs"
        if packed.is_file():
            for row in packed.read_text(encoding="utf-8").splitlines():
                sha, _, name = row.partition(" ")
                if name.strip() == ref and _SHA.match(sha):
                    return sha
    except OSError:
        return None
    return None


def _crew_file(agent_name: str) -> tuple[str, str] | None:
    """(the python crew file's path as this runtime names it, its sha256), or None when it cannot be read."""
    try:
        from crewaimeat.agent_manifest import agent_local_name, manifest_for

        m = manifest_for(agent_local_name(agent_name))
        if m is None:
            return None
        digest = hashlib.sha256(m.path.read_bytes()).hexdigest()
        try:
            shown = m.path.resolve().relative_to(Path.cwd().resolve()).as_posix()
        except ValueError:
            shown = f"crews/{m.path.name}"
        return shown, digest
    except Exception:  # noqa: BLE001 -- what cannot be read is left out of the report, never guessed
        return None


def report(agent_name: str | None, road: str) -> bool:
    """Report `road` for `agent_name` unless it already was. True when a report was sent and accepted."""
    if not agent_name or road not in ("node", "machine"):
        return False
    with _LOCK:
        is_def = agent_name in _DEFINITIONS
        revision = _DEFINITIONS.get(agent_name)
        state = (road, revision)
        if _REPORTED.get(agent_name) == state:
            return False
        _REPORTED[agent_name] = state  # before the call: a refusal is said once, not on every task
    from crewaimeat.agent_manifest import agent_local_name
    from crewaimeat.aimeat_crew import _aimeat_call

    payload = {
        "target_agent_name": agent_local_name(agent_name),
        "kind": "crew-def" if is_def else "python",
        "runtime": _runtime(),
        "llm": road,
    }
    if is_def and revision is not None:
        payload["definition_revision"] = revision
    commit = runtime_commit()
    if commit:
        payload["commit"] = commit
    if not is_def:
        crew = _crew_file(agent_name)
        if crew:
            payload["file"], payload["sha256"] = crew
    from crewaimeat import published

    if published.unchanged(agent_name, "llm_road", payload):
        return False  # the node holds exactly this already
    try:
        answer = _aimeat_call(agent_name, "aimeat_agent_runtime_report", payload, return_error=True)
    except Exception as exc:  # noqa: BLE001 -- a status report must never take the agent down
        answer = {"ok": False, "error": {"code": type(exc).__name__, "message": str(exc)}}
    if isinstance(answer, dict) and answer.get("ok") is False or answer is None:
        err = (answer or {}).get("error") or {}
        print(
            f"[llm] {agent_name}: could not report its model road '{road}' to the node "
            f"({err.get('code', 'no answer')}: {err.get('message', '')})",
            file=sys.stderr,
        )
        return False
    published.remember(agent_name, "llm_road", payload)
    print(f"[llm] {agent_name}: reported model road '{road}' to the node", file=sys.stderr)
    return True


def forget() -> None:
    """For tests: forget what this process reported. What the node accepted stays on disk in the home
    (`crewaimeat.published`); a test that wants a second report clears that with `published.forget`."""
    with _LOCK:
        _REPORTED.clear()
        _DEFINITIONS.clear()
