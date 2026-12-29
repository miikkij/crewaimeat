"""The generic JSON-agent runtime — the crew lives on the node, not on this disk.

A Python crew IS its file: change what the agent does and you edit `crews/<name>_crew.py` and restart
the fleet. For an agent defined as data that is the wrong way round, so this turns it over:

    the definition lives at `crews.registry.<agent_name>` on the node, and the fleet FOLLOWS it.

There is no per-agent definition on disk — only a five-line loader that names the agent and calls
`run_json_agent`. Everything the agent is comes from the node.

HOT RELOAD IS FREE, and that is worth saying because the machinery it replaces is not. `run_crew`
calls `build_domain` ONCE PER TASK ("build crew for task <id>"), so a build that re-reads the
definition means the next task simply uses the new one. No restart, and no push handler needed for
the RELOAD itself. The cost is one memory read per task.

WHAT THE NODE CANNOT SEE, and why this module writes a second key. The Crew tab's "published" state
shows *when the runtime last loaded the definition* — the only honest answer to "is my change live
yet". Nothing else can answer it: the node knows what it stored, not what a fleet somewhere picked
up. So after every load this reports to `crews.runtime.<agent_name>`:

    { loadedAt, revision, ok, errors: [], runtime: "crewaimeat <version>" }

An idle agent would otherwise never report a new revision — it only rebuilds when a task arrives —
so the tab would show yesterday's number and look wrong when it was merely quiet. The node's
`crew.def_updated` wake (spec doc-mtc3ztsbxn9n) exists for exactly that: not to trigger the load,
but to make the load happen NOW so the report is true.

TWO WAYS A PUBLISH CAN BE BAD, and neither may take a working agent down:

  * the read fails (a tunnel blip) — keep running on the last good definition, say so loudly
  * the stored definition is INVALID — same: keep the last good one, and report every error, both to
    stderr and to `crews.runtime.<agent>` so the tab shows WHY it is still on the old revision

An agent that goes dark because somebody saved a typo is worse than an agent running yesterday's
definition while the typo is fixed.

AN AGENT WITH NO DEFINITION YET WAITS FOR ONE (`_wait_for_definition`). It is the normal state of a
new agent: `crewaimeat new-json-agent` writes the loader, the person registers the agent, and the
first definition is published from the Crew tab. That publish needs the tab's Validate, and Validate
is answered by this runtime (`crew_invoke`), so a runtime that refused to start until a definition
existed made the first definition impossible to publish: the node answered CREW_RUNTIME_MISSING and
the fleet host restarted the loader five times. So the agent starts with no work half: it answers the
Crew tab's calls, completes Hello Integration, fails each task it gets with the reason, and runs the
definition once the node's `crew.def_updated` wake (or the next task) finds one.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from typing import Any

from crewaimeat.crew_def import CrewDocError, build_domain_from_json, validate_crew_doc
from crewaimeat.crew_registry import registry_key
from crewaimeat.memory_tools import MemoryReadFailed, MemoryReadRefused, read_owner_key_strict
from crewaimeat.runtime_features import DEFINITIONS_ONLY_ENV, definitions_only

# Where the runtime says what it actually loaded. One key, overwritten — this is a live status, not a
# history, and the history of DEFINITIONS lives in the node's own `.version.N` keys.
RUNTIME_PREFIX = "crews.runtime."


def runtime_key(agent_name: str) -> str:
    """Keyed by the agent NAME, never a GAII — see crew_registry.registry_key."""
    from crewaimeat.agent_manifest import agent_local_name

    return f"{RUNTIME_PREFIX}{agent_local_name(agent_name)}"


def _errors_of(exc: CrewDocError) -> list[str]:
    return list(getattr(exc, "errors", None) or [str(exc)])


def load_def(agent_name: str) -> tuple[dict, int | None]:
    """`(doc, revision)` from the node. Raises `CrewDocError` when there is none, it is not JSON, or
    it does not validate — the caller decides whether it has a last-good to fall back on.

    The stored value is an ENVELOPE — `crew_registry.publish_crew_def` writes
    `{version, publishedAt, agent_name, doc, publishedBy}` — and a bare document is accepted too so
    a def written by hand still loads.

    REVISION IS A NUMBER OR IT IS NOTHING (aimeat-dev, spec v6). The counter belongs to the node's
    own publish route, which numbers from `max(.version.N) + 1`; a CLI publish deliberately does NOT
    number, because a second counter is the same mistake as a second validator. So `revision` is the
    envelope's integer when it has one and None when it does not — never `version` (the envelope's
    SCHEMA version, a constant) and no longer `publishedAt` standing in for a number. An earlier
    draft reported the timestamp under this name, and the tab rendered "Live: revision 0" beside
    "Runtime loaded revision 2026-08-28T02:43:19+03:00": two different notions of the same word in
    one box. A numberless publish is a real state with its own words — the tab says "published from
    outside this tab" — and it needs the field ABSENT, not filled with something else.
    """
    key = registry_key(agent_name)
    # STRICT: a read the node REFUSED raises `MemoryReadRefused` and never reads as an empty key.
    # Measured 2026-10-02 on a hosted place: an agent with only memory:write was answered SCOPE_DENIED
    # here, and the runtime told the person "holds no crew definition ... Publish one" -- the wrong
    # defect, for a definition that was there. "No definition" is said only when the read succeeded and
    # the key is empty.
    value = read_owner_key_strict(agent_name, key, needs="memory:read")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise CrewDocError([f"{key} is not JSON: {exc}"]) from exc
    if value is None:
        raise CrewDocError(
            [
                f"{key} holds no crew definition — the key is empty. This agent is registered but "
                "not yet defined: publish a definition to that key."
            ],
            missing=True,
        )
    if not isinstance(value, dict):
        raise CrewDocError([f"{key} holds no crew definition (got {type(value).__name__}, not a document)."])
    doc = value["doc"] if isinstance(value.get("doc"), dict) else value
    raw = value.get("revision") if doc is not value else None
    # `bool` is an int in Python, and `True` as a revision would print as a plausible "1".
    revision = raw if isinstance(raw, int) and not isinstance(raw, bool) else None
    errors = validate_crew_doc(doc)
    if errors:
        raise CrewDocError(errors)
    return doc, revision


def report_runtime(agent_name: str, *, revision: Any, ok: bool, errors: list[str] | None = None) -> None:
    """Tell the node what this runtime is actually running. Best-effort and never fatal: a status
    write that fails must not take down the agent whose status it describes."""
    from crewaimeat.aimeat_crew import _aimeat_call

    # The installed version, not a constant that would drift from it. The tab reads this to tell one
    # fleet's runtime from another's when a definition loads on one and not the other.
    try:
        from importlib.metadata import version as _pkg_version

        ver = _pkg_version("crewaimeat")
    except Exception:  # noqa: BLE001 — running from a checkout without metadata is not a failure
        ver = "unknown"
    payload = {
        "loadedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ok": bool(ok),
        "errors": list(errors or []),
        "runtime": f"crewaimeat {ver}",
    }
    # OMITTED, not null. The tab reads a missing `revision` as "loaded the definition, published
    # from outside this tab" and a present one as "loaded revision N". Sending null would make it
    # choose between rendering the word "null" and treating absent and null alike — and the second
    # is a guess we would be forcing on it.
    if isinstance(revision, int) and not isinstance(revision, bool):
        payload["revision"] = revision
    try:
        _aimeat_call(
            agent_name,
            "aimeat_memory_write",
            {"key": runtime_key(agent_name), "value": payload, "visibility": "owner", "tags": ["crew-runtime"]},
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[{agent_name}] could not report runtime status: {type(exc).__name__}: {exc}", file=sys.stderr)


def _build_from(doc: dict, revision: int | None, ctx: Any) -> tuple[list, list]:
    """One run's crew. Its tool limits get the number of the document it was built from, which is what a
    run that leaves the owner's notification to the node names (crewaimeat.tool_limits)."""
    crew = build_domain_from_json(doc, ctx)
    if getattr(ctx, "tool_limits", None) is not None:
        ctx.tool_limits.revision = revision
    return crew


class Definition:
    """The agent's current definition, re-read per task, with the last good one kept as the floor."""

    def __init__(self, agent_name: str, doc: dict, revision: Any = None) -> None:
        self.agent_name = agent_name
        # ONE tuple, replaced whole: a publish wake refreshes in another thread than the one that builds
        # a run, and a run must never carry the number of a document it was not built from.
        self._held: tuple[dict, Any] = (doc, revision)

    @property
    def doc(self) -> dict:
        return self._held[0]

    @property
    def revision(self) -> Any:
        return self._held[1]

    def refresh(self) -> dict:
        """The definition to build from — fresh when the node answers with a valid one, last-good
        otherwise. Reports every outcome, because "still on revision 3" is only useful with a why."""
        return self._refreshed()[0]

    def _refreshed(self) -> tuple[dict, Any]:
        """`refresh`, with the revision that belongs to the document."""
        try:
            doc, revision = load_def(self.agent_name)
        except CrewDocError as exc:
            errs = _errors_of(exc)
            for e in errs:
                print(f"[{self.agent_name}] definition REJECTED: {e}", file=sys.stderr)
            print(
                f"[{self.agent_name}] staying on the last definition that validated "
                f"(revision {self.revision}) — fix {registry_key(self.agent_name)} and the next task "
                "picks it up.",
                file=sys.stderr,
            )
            report_runtime(self.agent_name, revision=self.revision, ok=False, errors=errs)
            return self._held
        except MemoryReadRefused as exc:
            # A permission the agent lost, not a tunnel blip and not a bad document: the floor holds,
            # and the tab is told WHY, because the owner is the one who can end it.
            print(
                f"[{self.agent_name}] the node REFUSED this agent the read of "
                f"{registry_key(self.agent_name)}; staying on revision {self.revision}. {exc}",
                file=sys.stderr,
            )
            report_runtime(self.agent_name, revision=self.revision, ok=False, errors=[str(exc)])
            return self._held
        except Exception as exc:  # noqa: BLE001 — transport, not content: same floor, different reason
            print(
                f"[{self.agent_name}] could not read {registry_key(self.agent_name)} "
                f"({type(exc).__name__}: {exc}); staying on revision {self.revision}.",
                file=sys.stderr,
            )
            return self._held
        held_doc, held_revision = self._held
        self._held = (doc, revision)
        if doc != held_doc:
            print(
                f"[{self.agent_name}] definition CHANGED on the node "
                f"(revision {held_revision} -> {revision}) — this task uses the new one.",
                file=sys.stderr,
            )
            # The profile can change with the definition, and a stale one would keep routing the new
            # crew to the old model — the kind of wrong that produces plausible output.
            from crewaimeat import llm as _llm
            from crewaimeat import llm_road

            _llm.set_doc_profile(self.agent_name, doc.get("llm_profile"))
            llm_road.note_definition(self.agent_name, revision)
            report_runtime(self.agent_name, revision=revision, ok=True)
        elif revision != held_revision:
            # The same document published again: the node numbers every publish, and the old number is no
            # longer the live one.
            from crewaimeat import llm_road

            llm_road.note_definition(self.agent_name, revision)
            report_runtime(self.agent_name, revision=revision, ok=True)
        return doc, revision

    def build(self, ctx: Any) -> tuple[list, list]:
        return _build_from(*self._refreshed(), ctx)


STAGED_DIR = "crew_defs"  # where the forge leaves a definition for its agent to publish on first start


def staged_path(agent_name: str):
    """`crew_defs/<name>.json` — a definition written before the agent could hold one."""
    from pathlib import Path

    from crewaimeat.forge import _project_root
    from crewaimeat.forge_json import _doc_base

    return Path(_project_root()) / STAGED_DIR / f"{_doc_base(agent_name)}.json"


def seed_from_staged(agent_name: str) -> tuple[dict, int | None] | None:
    """Publish this agent's staged definition AS ITSELF, once, and return it. None when there is none.

    WHY THE AGENT DOES THIS AND NOT THE FORGE. A definition must be published with the token of the
    agent it is for — that is what puts it in the namespace the node's Crew tab reads. But the token
    does not exist until a person approves the device flow, and `register_agent` is deliberately
    non-blocking: it surfaces the code and returns. So at the only moment the forge is running, there
    is nothing to publish with. The first party that holds the token is the agent itself, on its
    first start. It publishes, and from then on the node's copy is the source of truth.

    ONLY INTO AN EMPTY KEY. The caller passes here solely when the registry key holds nothing
    (`CrewDocError.missing`); a definition that exists and fails to validate is somebody's mistake to
    see, not something to bury under a file from disk. And an agent whose definition someone has
    since edited in the tab must never be reset to what the forge first imagined.

    NOT ON A COMPUTER THAT RUNS ONLY THE NODE'S DEFINITIONS (CREW_DEFINITIONS_ONLY): the staged file
    comes from this disk, and publishing it would make it a definition of the node.
    """
    from crewaimeat.crew_registry import publish_crew_def

    path = staged_path(agent_name)
    if not path.is_file():
        return None
    if definitions_only():
        print(f"[{agent_name}] {path.name} is not published: {DEFINITIONS_ONLY_ENV} is on", file=sys.stderr)
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[{agent_name}] staged definition at {path} is unreadable: {exc}", file=sys.stderr)
        return None
    if not isinstance(doc, dict) or doc.get("agent_name") != agent_name:
        print(
            f"[{agent_name}] staged definition at {path} is for "
            f"{(doc or {}).get('agent_name')!r}, not this agent — refusing to publish it.",
            file=sys.stderr,
        )
        return None
    ok, key, detail = publish_crew_def(doc, agent=agent_name)
    if not ok:
        print(f"[{agent_name}] could not publish its staged definition: {detail}", file=sys.stderr)
        return None
    print(
        f"[{agent_name}] FIRST START: published its staged definition to {key}. "
        f"From here the node holds it — edit it in AIMEAT under profile > agents > {agent_name} > Crew, "
        f"and {path.name} is only the record of what it started as.",
        file=sys.stderr,
    )
    return load_def(agent_name)


def sync_contract_tag(spec: Any, *, watched: bool, held=None, write=None) -> str:
    """Give an agent whose definition names `record_spaces` the node's `workspace-contract` tag.

    The tag is how an agent that works a workspace's records is found on the node (skill
    aimeat-workspace-contracts), and it follows from the field alone, so it is derived: nobody writes
    it into a definition. Returns what was done, for the log and the tests.

    A definition that declares `tags` has its whole set pushed by run_crew, so the tag is added to
    that set. One that declares none leaves the node's tags alone, and they may be the owner's or an
    app's (a role tag is how an app finds its agent): there the node's own set is read and the one
    tag is added to it. `held` and `write` are the node read and write, handed in by a test.

    ONLY EVER ADDED. A tag on the node may be there because its owner put it there, and a runtime
    that takes away what it did not set is the mistake `aimeat_agent_mode_set` made on every start
    until 2026-09-02. A definition that stops watching keeps the tag until a person removes it; an
    agent that watches nothing costs no node read here.
    """
    from crewaimeat.crew_def import CONTRACT_TAG

    if not watched:
        return "not watched"
    if spec.tags is not None:
        if CONTRACT_TAG not in spec.tags:
            spec.tags = [*spec.tags, CONTRACT_TAG]
        return "in the definition's tags"
    from crewaimeat.aimeat_crew import _node_tags, _set_tags_if_changed

    now = (held or _node_tags)(spec.agent_name)
    if now is None:
        print(
            f"[{spec.agent_name}] the node did not say which tags it holds; {CONTRACT_TAG} is not set",
            file=sys.stderr,
        )
        return "unknown"
    if CONTRACT_TAG in now:
        return "unchanged"
    verdict = (write or _set_tags_if_changed)(spec.agent_name, [*now, CONTRACT_TAG])
    print(f"[{spec.agent_name}] tag {CONTRACT_TAG} added: {verdict}", file=sys.stderr)
    return "added"


def run_json_agent(agent_name: str, **overrides: Any) -> None:
    """Run the agent whose crew is defined on the node. The five-line loader in `crews/` calls this.

    The definition is loaded once here — the identity half (tags, capabilities, offers, README) is
    pushed to the node at start and cannot follow a mid-flight change — and then re-read per task, so
    the WORK half is always current.
    """
    from crewaimeat.aimeat_crew import run_crew
    from crewaimeat.crew_def import crewspec_from_json

    while True:
        try:
            doc, revision = _load_or_seed(agent_name)
        except _NoDefinitionYet:
            if _wait_for_definition(agent_name, overrides):
                continue  # published while it waited: start again, now with the identity half too
            return
        break
    _run_defined(agent_name, doc, revision, overrides, run_crew, crewspec_from_json)


class _NoDefinitionYet(Exception):
    """The registry key holds nothing and nothing was staged on disk: the agent waits for one."""


def _load_or_seed(agent_name: str) -> tuple[dict, int | None]:
    """`load_def`, with the staged first definition published into an empty key. Raises
    `_NoDefinitionYet` for an empty key with nothing staged, and fails loud on everything else."""
    try:
        return load_def(agent_name)
    except MemoryReadRefused as exc:
        # REFUSED is not EMPTY. The definition may well be there; this agent may not read it. Saying
        # "publish one" here sent a person the wrong way (hosted place, 2026-10-02). The runtime
        # status key takes memory:write, which such an agent usually has, so the Crew tab shows the
        # refusal; the task the worker was woken for is failed with it by run_once.
        print(
            f"[{agent_name}] CANNOT START — the node REFUSED this agent the read of "
            f"{registry_key(agent_name)}: {exc.code}: {exc.message or '(no message)'}",
            file=sys.stderr,
        )
        print(f"[{agent_name}] {exc}", file=sys.stderr)
        report_runtime(agent_name, revision=None, ok=False, errors=[str(exc)])
        raise
    except CrewDocError as exc:
        # An EMPTY key on an agent the forge just built is not a failure yet: the definition was
        # staged on disk because nothing could publish it before this agent held its own token.
        seeded = seed_from_staged(agent_name) if exc.missing else None
        if seeded is not None:
            return seeded
        if exc.missing:
            raise _NoDefinitionYet(str(exc)) from exc
        # A definition that is THERE and does not validate is somebody's mistake to see; the node's
        # publish route validates, so this is a key written past it (by hand, or `publish --offline`).
        errs = _errors_of(exc)
        print(f"[{agent_name}] CANNOT START — {registry_key(agent_name)}:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        print(
            f"[{agent_name}] The stored definition does not validate. Publish a valid one "
            "(`crewaimeat try` validates it first) and start the fleet again.",
            file=sys.stderr,
        )
        report_runtime(agent_name, revision=None, ok=False, errors=errs)
        raise


# What a task carries when it reaches an agent that has no definition yet (lifecycle adds the frame).
NOT_YET_DEFINED = (
    "the agent is registered but not yet defined (its definition key is empty). Publish a definition "
    "on the agent's page, Crew tab; the runtime starts on it without a restart"
)


def not_yet_defined(agent_name: str) -> str:
    """`NOT_YET_DEFINED`, and why a crew file with the agent's name on this disk does not run."""
    from crewaimeat.agent_manifest import ignored_crew_file

    path = ignored_crew_file(agent_name)
    if path is None:
        return NOT_YET_DEFINED
    return (
        f"{NOT_YET_DEFINED}. The crew file {path.name} on this computer is not started, because the computer "
        f"runs only definitions from the node ({DEFINITIONS_ONLY_ENV})"
    )


class _EndWhen(threading.Event):
    """The waiting daemon's `stop_event`: set by this module when a definition arrives, and read as
    set too when the caller's own event is (the fleet host's handle on a resident agent). The daemon
    reads only `is_set()` (aimeat_crewai.daemon._StopFlag)."""

    def __init__(self, outer: Any = None) -> None:
        super().__init__()
        self._outer = outer

    def is_set(self) -> bool:
        return super().is_set() or bool(self._outer is not None and self._outer.is_set())


def drain_record_queue(agent_name: str, *, max_items: int = 50) -> list[dict]:
    """Take every event waiting on the connector's record queue for this agent (`GET
    /local/records/next`, wait 0). [] when there is none or the serve daemon does not answer.

    WHY THIS RUNTIME DRAINS IT. The connector puts the node's `crew.def_updated` on that queue for
    every agent and signals the agent's wake, but aimeat-crewai's daemon drains the queue only for an
    agent with record spaces (`records_on`). A node-defined agent without them therefore never saw a
    publish until its next task: measured 2026-12-20 on a fresh Linux computer, an agent waiting for
    its first definition logged nothing for two minutes after the publish answered revision 1.
    """
    from crewaimeat.aimeat_crew import _serve_api

    api = _serve_api()
    if api is None:
        return []
    base, session = api
    out: list[dict] = []
    for _ in range(max_items):
        try:
            r = session.get(f"{base}/local/records/next", params={"wait": 0, "agent": agent_name}, timeout=10)
            event = ((r.json() or {}).get("data") or {}).get("event") if r.status_code == 200 else None
        except Exception:  # noqa: BLE001 — the drain ends where the daemon stops answering
            break
        if not isinstance(event, dict):
            break
        out.append(event)
    return out


def _drain_hook(agent_name: str, on_record: Any, previous: Any = None, previous_every: float = 0.0) -> Any:
    """An idle hook that hands each drained record event to `on_record`, then runs the hook it
    replaces at that hook's own interval."""
    import time

    last = {"t": 0.0}

    def _hook() -> None:
        for event in drain_record_queue(agent_name):
            try:
                on_record(event)
            except Exception as exc:  # noqa: BLE001 — one bad event must not end the idle cycle
                print(f"[{agent_name}] record event not handled: {exc!r}", file=sys.stderr)
        if previous is not None and time.time() - last["t"] > previous_every:
            last["t"] = time.time()
            previous()

    return _hook


def _wait_for_definition(agent_name: str, overrides: dict) -> bool:
    """Run the agent with no work half until a definition is published. True when one arrived and the
    caller should start on it; False when the daemon ended for any other reason (the caller's stop
    event, one spawned cycle, a credential the node refused).

    WHAT RUNS WHILE IT WAITS. The same `run_crew` daemon, so the Crew tab's Validate, Try and the
    tool menu are answered (`crew_invoke.on_invoke`, polled from the daemon's start), Hello
    Integration is driven, and the onboarding smoke test task round-trips. It listens for records,
    which is where the node's `crew.def_updated` arrives on a publish, and a spawned worker notes that,
    so the spawner starts a worker for the publish. A task it gets is not worked: the build re-reads
    the definition, and with none there the task is failed in code with `NOT_YET_DEFINED`, with no
    model call. A definition the build does find is used for that task (`task_scope` on, as for every
    definition crew; the definition's `required_outcome` is checked from the next task on).

    WHY THE DAEMON ENDS AND STARTS AGAIN ON THE DEFINITION. The identity half (tags, capabilities,
    offer, README, record spaces, skills, `listen_for`) is pushed or subscribed at a daemon's start, so
    the agent's first definition takes hold only through a new start. That start happens here, in the
    same thread or worker, within one wait slice (5 s) of the wake.
    """
    from crewaimeat import aimeat_crew
    from crewaimeat.crew_invoke import on_invoke
    from crewaimeat.lifecycle import cannot_start_message, note_outcome

    print(
        f"[{agent_name}] WAITING FOR A DEFINITION — {registry_key(agent_name)} is empty. The agent answers "
        "the Crew tab (Validate, Try) meanwhile and takes no task until a definition is published there; "
        "it then starts on it, with no restart.",
        file=sys.stderr,
    )
    undefined = not_yet_defined(agent_name)
    report_runtime(agent_name, revision=None, ok=False, errors=[undefined])
    ended = _EndWhen(overrides.get("stop_event"))
    found = {"def": False}

    def _published() -> None:
        if not found["def"]:
            print(f"[{agent_name}] a definition was published; starting on it", file=sys.stderr)
        found["def"] = True
        ended.set()

    def _build(ctx: Any) -> tuple[list, list]:
        try:
            doc, revision = load_def(agent_name)
        except CrewDocError as exc:
            # MemoryReadRefused and a transport failure are not caught: the daemon fails or retries the
            # task with them, as it does for any other build.
            reason = undefined if exc.missing else "its definition was rejected: " + "; ".join(_errors_of(exc))
            tid = (getattr(ctx, "task", None) or {}).get("id")
            note_outcome(tid, cannot_start_message(reason), failed=True)
            print(f"[{agent_name}] task {tid} not run: {reason}", file=sys.stderr)
            return [], []  # no domain task: the run is closed in code, and the noted outcome fails it
        _published()
        return _build_from(doc, revision, ctx)

    def _on_record(event: Any) -> None:
        if str((event or {}).get("type") or "") != "crew.def_updated":
            return None
        try:
            load_def(agent_name)
        except Exception as exc:  # noqa: BLE001 — still nothing to start on; the next wake or task asks again
            print(f"[{agent_name}] definition wake, but nothing to start on yet: {exc}", file=sys.stderr)
            return None
        _published()
        return None

    kwargs = {k: v for k, v in overrides.items() if k != "stop_event"}
    kwargs.setdefault("agent_name", agent_name)
    spec = aimeat_crew.CrewSpec(
        build_domain=_build,
        listen_for=("tasks", "records"),
        on_record=_on_record,
        on_invoke=on_invoke,
        task_scope=True,
        stop_event=ended,
        **kwargs,
    )
    # The daemon drains the record queue only for an agent with record spaces, and a waiting agent has
    # none, so the publish wake is taken on every idle cycle here (`drain_record_queue`).
    spec.idle_hook = _drain_hook(spec.agent_name, _on_record, spec.idle_hook, spec.idle_hook_seconds)
    spec.idle_hook_seconds = 0
    aimeat_crew.run_crew(spec)
    if not found["def"] or spec.one_shot or (ended._outer is not None and ended._outer.is_set()):
        return False
    # The next start takes the agent's lock again, and this process still holds it from this one.
    aimeat_crew._release_single_instance(spec.agent_name)
    return True


def _run_defined(
    agent_name: str, doc: dict, revision: Any, overrides: dict, run_crew: Any, crewspec_from_json: Any
) -> None:
    """Run the agent on `doc`: the identity half from it now, the work half re-read per task."""
    live = Definition(agent_name, doc, revision)

    # THE DEFINITION'S OWN `llm_profile`, HONOURED. It was carried and validated from the start and
    # routed nothing: `get_llm` finds a declaration by reading `crews/<name>_crew.py` with ast, and a
    # node-backed agent's loader is five lines that name the agent. So the profile a person picked in
    # the Crew tab was ignored, silently, on every task. crew_def.py's own scope note called this "a
    # later phase"; this is it, and `Definition.refresh` re-states it whenever the definition changes.
    from crewaimeat import llm as _llm
    from crewaimeat import llm_road

    _llm.set_doc_profile(agent_name, doc.get("llm_profile"))
    llm_road.note_definition(agent_name, revision)

    # And tell the node which profiles and models this machine can actually reach, so the picker on
    # the Agents page offers what exists here rather than a free-text box. Best-effort.
    from crewaimeat.llm_choice import publish_catalog

    publish_catalog(agent_name)
    # THE IDENTITY WINS OVER THE DOCUMENT'S NAME. `doc["agent_name"]` is the bare name, and when one
    # connector home serves more than one owner a bare name is REFUSED — the daemon answers
    # UNKNOWN_AGENT and lists both GAIIs. So when the caller named this agent by its full identity,
    # that is what every node call must carry. The registry and deliverable keys strip it back to the
    # name themselves (agent_manifest.agent_local_name), so nothing is filed under a GAII.
    if "#" in str(agent_name):
        overrides.setdefault("agent_name", agent_name)
    spec = crewspec_from_json(doc, **overrides)
    spec.build_domain = live.build  # the work half follows the node; the identity half was set above

    # The Crew tab's Validate and Try buttons, answered beside the agent's own work. A person asking
    # whether their unpublished draft is valid must not queue behind whatever the agent is writing —
    # the daemon runs these in their own pool, so a minutes-long trial does not hold up a validate.
    from crewaimeat.crew_invoke import on_invoke

    spec.on_invoke = on_invoke

    # HOT RELOAD IS ALREADY FREE — this wake is about REPORTING, not loading. `build_domain` runs
    # once per task, so a publish reaches the next task whatever we do here. What it cannot reach is
    # an agent that is doing nothing: an idle agent builds nothing, so it would go on advertising the
    # revision it started with, and the Crew tab would show "published, not in force" indefinitely
    # for a definition that is perfectly in force. Publishing sends `crew.def_updated` down the
    # records queue (living spec doc-mtc3ztsbxn9n); refreshing on it makes the tab tell the truth
    # within seconds. Anything else on that queue is not ours and is left alone.
    _listen = tuple(spec.listen_for or ("tasks",))
    if "records" not in _listen:
        spec.listen_for = (*_listen, "records")
    _caller_on_record = spec.on_record

    # A DEFINITION THAT NAMES `record_spaces` IS A CONTRACT AGENT. The daemon subscribes the spaces
    # (run_crew hands them over), and a record published there arrives on the same queue as the
    # definition wake above. This handler is on that queue for every node-defined agent, so without
    # the branch below the field would subscribe the spaces and then drop every wake they send. The
    # spaces are the ones this start subscribed: a definition that changes them is followed by the
    # next start, which for a spawned agent is its next run.
    # From the definition, not the spec: the spec carries the three keys the daemon subscribes with,
    # and the definition's item may also say `backfill`.
    _watched = [dict(s) for s in (doc.get("record_spaces") or []) if isinstance(s, dict)] if spec.record_spaces else []
    sync_contract_tag(spec, watched=bool(_watched))
    _wake = None

    def _on_workspace_record(event):  # noqa: ANN001
        nonlocal _wake
        from crewaimeat.record_wake import RecordWake, RecordWakeError

        if _wake is None:
            _wake = RecordWake(spec.agent_name)
        try:
            _wake.on_event(event, _watched)
        except (RecordWakeError, MemoryReadRefused, MemoryReadFailed) as exc:
            where = f"{event.get('organism_id')}/{event.get('ws')}/{event.get('space')}"
            print(
                f"[{agent_name}] records: could NOT make tasks from {where}: {exc}. Nothing was assumed; "
                "the space is read again on the next record or the next start.",
                file=sys.stderr,
            )
            if isinstance(exc, MemoryReadRefused) or getattr(exc, "refused", False):
                # The node's verdict, not weather: the run is counted as refused (the worker exits 3),
                # so it is not re-run into the same refusal and its record says what the owner gives.
                from crewaimeat.lifecycle import note_refused

                note_refused(f"(records of {where})", str(exc))

    def _on_record(event):  # noqa: ANN001 — the daemon's event dict
        kind = str((event or {}).get("type") or "")
        if kind == "crew.def_updated":
            live.refresh()
            return None
        if kind == "workspace.record" and _watched:
            return _on_workspace_record(event)
        return _caller_on_record(event) if _caller_on_record else None

    spec.on_record = _on_record
    if not spec.record_spaces:
        # No record spaces: the daemon never drains the record queue, so the publish wake would wait
        # for the next task. Taken on every idle cycle instead, which keeps the Crew tab's "loaded
        # revision" true within one cycle of a publish.
        spec.idle_hook = _drain_hook(spec.agent_name, _on_record, spec.idle_hook, spec.idle_hook_seconds)
        spec.idle_hook_seconds = 0
    print(
        f"[{agent_name}] JSON crew from {registry_key(agent_name)} (revision {revision}): "
        f"{len(doc.get('agents') or [])} agent(s), {len(doc.get('tasks') or [])} task(s) — "
        "re-read per task, so a publish takes effect on the next one.",
        file=sys.stderr,
    )
    report_runtime(agent_name, revision=revision, ok=True)
    run_crew(spec)


# The whole of an agent that lives on the node. Everything else — who it is, what it does, which
# tools it holds — comes from `crews.registry.<agent>`; this file exists because fleet discovery
# scans `crews/*_crew.py` and `crewaimeat doctor` reads AGENT_NAME and build_domain statically.
_LOADER_TEMPLATE = '''"""{agent_name} — a JSON agent. Its crew lives ON THE NODE, not in this repo.

There is no definition here and there is not meant to be one: this file only names the agent. The
crew is at `crews.registry.{agent_name}` and you edit it in AIMEAT under
profile > agents > {agent_name} > Crew. Publish, and the NEXT TASK uses it — no restart, because the
definition is re-read every time a task is built.

`crewaimeat try <def.json> --prompt "…"` runs a definition locally before you publish it.

Run standalone: uv run python crews/{fname}
"""

from __future__ import annotations

from crewaimeat.json_agent import Definition, load_def, run_json_agent

AGENT_NAME = "{agent_name}"

# Read by `crewaimeat doctor` (statically, via ast). It says: the declarations doctor looks for —
# TAGS, CAPABILITIES, OFFERS, LLM_PROFILE — are deliberately absent HERE because they are on the
# node. Without it doctor would report this healthy agent as having no identity, no offer and no
# routing decision, and go red in pre-commit for every JSON agent ever added.
CREW_DEF_SOURCE = "node"

_live: Definition | None = None


def build_domain(ctx):
    """Interpret the definition the node currently holds for this agent.

    `run()` is the real path; this exists so the fleet validator and any direct caller behave exactly
    as they do for a Python crew. The `Definition` is kept so repeated builds reuse the last good one
    instead of going dark when a read fails.
    """
    global _live
    if _live is None:
        doc, revision = load_def(AGENT_NAME)
        _live = Definition(AGENT_NAME, doc, revision)
    return _live.build(ctx)


def run() -> None:
    run_json_agent(AGENT_NAME)


if __name__ == "__main__":
    run()
'''


def loader_source(agent_name: str) -> str:
    """The `crews/<name>_crew.py` for a node-backed agent — five lines of naming, no definition."""
    base = agent_name.strip().replace("-", "_")
    return _LOADER_TEMPLATE.format(agent_name=agent_name.strip(), fname=f"{base}_crew.py")


def write_loader(agent_name: str, crews_dir: str | None = None) -> str:
    """Write the loader and return its path. Refuses to overwrite: a crew file that already exists
    may be a hand-written Python crew, and replacing one with a stub loses the whole agent."""
    from pathlib import Path

    name = agent_name.strip()
    if not name:
        raise ValueError("agent_name is required")
    base = name.replace("-", "_")
    root = Path(crews_dir) if crews_dir else Path(__file__).resolve().parent.parent.parent / "crews"
    path = root / f"{base}_crew.py"
    if path.exists():
        raise FileExistsError(f"{path} already exists — remove it first if you mean to replace it")
    root.mkdir(parents=True, exist_ok=True)
    path.write_text(loader_source(name), encoding="utf-8", newline="\n")
    return str(path)
