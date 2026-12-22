"""Tier-1 workflow coordination: deterministic fan-out / fan-in tools for a coordinator crew.

A coordinator agent (crews/workflow_manager_crew.py) uses make_workflow_tools() to:
  - discover_crews()                : list the crews available on this machine + a one-line summary
  - delegate_subtask(target, ...)   : create a subtask for another same-owner crew (fan-out)
  - collect_results()               : wait for ALL delegated subtasks and return their outputs (fan-in)

The set of dispatched subtasks lives in a per-run closure, NOT in the LLM's head, so the coordinator
just delegates N times then collects once. Liveness uses the approach proven by collab_smoke_test.py:
poll each worker's memory until its deliverable lands. State-mutating work goes to OTHER agents'
queues (target_agent), so the coordinator never double-runs its own work.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from crewai.tools import tool

from crewaimeat import spawn_state
from crewaimeat.agent_manifest import agent_file_stem, agent_key, agent_local_name, agent_route, crew_key
from crewaimeat.aimeat_crew import _GROUNDING_RULE, _aimeat_call, _aimeat_rest, _rate_task

POLL_SECONDS = 15
DEFAULT_TIMEOUT = 1800  # default per collect_results / delegate_and_wait / wait_for_crew (30 min).
# Overridable per coordinator via make_workflow_tools(timeout=...). A commissioned
# crew must be built + onboarded + owner-approved + run before its deliverable
# lands, and deep workers (e.g. multi-search research) can run long, so the
# coordinator's wait must be generous (workflow-manager uses 60 min).
# THE WAIT IS SHORTER THAN THE RUN. A spawned worker is ended by the spawner at its run limit, and a
# killed run loses everything it did, the subtask it waited for included. Organisation node 4.-7.12.2026:
# the coordinator waited 3600 s under a 3600 s limit, so every run was killed and run again. The spawner
# tells its worker when the run ends (AIMEAT_SPAWN_RUN_DEADLINE, and the limit in
# AIMEAT_SPAWN_RUN_TIMEOUT_S); every wait here ends RUN_CLOSE_RESERVE_S before that. The crew's own
# RUN_TIMEOUT_S could not do this alone: one run may wait several times, and an agent defined on the
# node has no crew file to declare it in.
#
# The reserve is what the run still does after its last wait: the judge that rates a worker (one model
# call, up to five tries POLL_SECONDS apart), the coordinator's own last model call that writes its
# answer, and the close in code. It is NOT measured: no coordinator run on this machine has a record of
# that close. Too large, it ends a wait a few minutes early and the subtask's answer is read by no one;
# too small, the spawner kills the run and nothing at all is kept, so it errs large.
RUN_CLOSE_RESERVE_S = 300
_RUN_STARTED = time.time()  # the worker's start as near as this module knows it, for a run told only its limit
# The statuses a task ends in: the node's TERMINAL_TASK_STATUSES (aimeat/src/storage/types/
# agents-messaging.ts). An agent task is never "cancelled": the node FAILS it with the reason.
_ENDED_TASK_STATUSES = frozenset({"done", "failed", "declined"})
# A run in the spawner's lent slot (spawn_state.LENT_SLOT_ENV) was started because another run stands
# still for it, and there is no second slot to lend: work it gave to a third agent would be queued
# behind both of them until every wait ran out.
_NO_ROOM = (
    "Refused: another agent is waiting for this run, and this computer has no room for a third one beside "
    "the two. Do this part yourself with your own tools, or say in your answer which part is missing."
)
MAX_SUBTASKS = 6  # hard cap so a coordinator can't fan out a token storm
CLARIFY_TIMEOUT = 300  # ask_owner: max seconds to wait for the human to answer (5 min/question)
MAX_CLARIFICATIONS = 5  # cap clarification questions per run (covers the specs-designer's 3-5 question interview)

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_AGENT_NAME_RE = re.compile(r'^\s*AGENT_NAME\s*=\s*["\']([^"\']+)["\']', re.M)

# Coordinator-rates-worker (AIMEAT Quality-tab): one judge classifies the worker's deliverable and
# scores the right dimension -> POST /tasks/:id/rate. Grounded contexts (factual/research/code/
# summarization) get a source-grounded faithfulness score; creative gets an output-alone craft score
# (source_grounded=false, which the rate gate allows). planning/communication/other are not auto-rated.
_JUDGE_CONTEXT_RE = re.compile(r"context\s*=\s*([a-z]+)", re.I)
_JUDGE_SCORE_RE = re.compile(r"score\s*=\s*([1-5])", re.I)
_JUDGE_UNSUP_RE = re.compile(r"unsupported\s*=\s*(\d+)", re.I)
_GROUNDED_CONTEXTS = {"factual", "research", "code", "summarization"}


def _judge_deliverable(llm: Any, instruction: str, deliverable: str) -> tuple[str, int, int] | None:
    """The coordinator's grader, factored out so the calibration-runner measures the EXACT same judge.

    One LLM call classifies the deliverable's context and scores the matching dimension: faithfulness
    vs the sources it cites for factual/research/code/summarization, or output-alone craft for creative.
    Returns (context, score 1-5, unsupported) or None if the reply can't be parsed."""
    try:
        reply = str(
            llm.call(
                [
                    {
                        "role": "user",
                        "content": (
                            "You delegated this subtask to a worker agent:\n"
                            + (instruction or "")
                            + "\n\nThe worker returned this deliverable:\n"
                            + (deliverable or "")[:6000]
                            + "\n\nFirst classify the work's context as ONE of: factual, research, code, summarization, "
                            "planning, communication, creative.\n"
                            "- If factual/research/code/summarization: FACT-CHECK it against the sources IT cites; count "
                            "atomic claims presented as sourced facts but NOT supported by a cited source as 'unsupported', "
                            "and score faithfulness 1-5 (5 = fully supported, no invented specifics).\n"
                            "- If creative: judge CRAFT against the brief (fulfils the request, originality, polish, "
                            "language) and score 1-5; set unsupported=0 (creative work has no sources to check).\n"
                            "Reply with EXACTLY one line: 'context=<ctx> | score=<1-5> | unsupported=<N>'."
                        ),
                    }
                ]
            )
            or ""
        )
    except Exception:  # noqa: BLE001
        return None
    sm = _JUDGE_SCORE_RE.search(reply)
    if not sm:
        return None
    cm = _JUDGE_CONTEXT_RE.search(reply)
    um = _JUDGE_UNSUP_RE.search(reply)
    return (cm.group(1).lower() if cm else "factual", int(sm.group(1)), int(um.group(1)) if um else 0)


def _run_seconds_left() -> float | None:
    """Seconds until the spawner ends this run; None when nothing ends it (a resident thread)."""
    raw = os.environ.get("AIMEAT_SPAWN_RUN_DEADLINE")
    if raw:
        try:
            return float(raw) - time.time()
        except ValueError:
            pass
    raw = os.environ.get("AIMEAT_SPAWN_RUN_TIMEOUT_S")
    if raw:
        try:
            limit = float(raw)
        except ValueError:
            return None
        if limit > 0:
            return _RUN_STARTED + limit - time.time()
    return None


def _wait_budget(timeout: int) -> int:
    """How long one wait may last: the coordinator's own timeout, cut to end before the run does."""
    left = _run_seconds_left()
    if left is None:
        return int(timeout)
    return max(0, min(int(timeout), int(left - RUN_CLOSE_RESERVE_S)))


def _delegations_key(coordinator_name: str, run_id: str) -> str:
    """Where a coordinator keeps the subtasks it gave in one run: {publish key: {tid, agent, ...}}."""
    return crew_key(coordinator_name, "delegations", run_id)


def _fingerprint(value) -> str | None:
    """A short stand-in for a value, so a record of what sat under a key need not copy the value."""
    if value is None:
        return None
    import hashlib

    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def _task_status(resp) -> str | None:
    """The status in an `aimeat_task_get` answer, or None when the read gave none."""
    if not isinstance(resp, dict):
        return None
    task = resp.get("task") if isinstance(resp.get("task"), dict) else resp
    status = (task or {}).get("status")
    return status if isinstance(status, str) and status else None


def _value_of(resp):
    """The value of an `aimeat_memory_read` answer (None when the key has none)."""
    return next((d.get("value") for d in _walk(resp) if isinstance(d, dict) and "value" in d), None)


def _parse_evalctx(value):
    """A worker publishes its eval-context (model/temperature/tokens) as JSON beside its deliverable;
    the memory API may hand it back as a dict or a JSON string. Return a dict (or {})."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            v = json.loads(value)
            return v if isinstance(v, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _find_id(obj) -> str | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() in ("id", "task_id", "taskid") and isinstance(v, str) and _UUID.search(v):
                return _UUID.search(v).group(0)
        for v in obj.values():
            r = _find_id(v)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_id(v)
            if r:
                return r
    return None


def _keys_of(resp) -> list[str]:
    if not isinstance(resp, dict):
        return []
    for c in (resp, resp.get("data") or {}):
        if not isinstance(c, dict):
            continue
        for f in ("items", "keys", "memories", "entries"):
            arr = c.get(f)
            if isinstance(arr, list):
                out = [it if isinstance(it, str) else it.get("key") for it in arr if isinstance(it, (str, dict))]
                out = [k for k in out if k]
                if out:
                    return out
    return []


def _items_of(resp) -> list:
    """Extract the entry list (each with key + value) from a memory_list response."""
    if not isinstance(resp, dict):
        return []
    for c in (resp, resp.get("data") or {}):
        if isinstance(c, dict) and isinstance(c.get("items"), list):
            return [it for it in c["items"] if isinstance(it, dict)]
    return []


def _agent_names(resp) -> set:
    """Extract the set of agent names from an aimeat_agents_list response."""
    if not isinstance(resp, dict):
        return set()
    for c in (resp, resp.get("data") or {}):
        for field in ("agents", "items"):
            arr = c.get(field) if isinstance(c, dict) else None
            if isinstance(arr, list):
                return {a.get("name") for a in arr if isinstance(a, dict) and a.get("name")}
    return set()


def _walk(obj):
    """Yield every dict in a nested dict/list structure (robust to API response wrapping)."""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def _find_thread_id(resp) -> str | None:
    """Pull a thread id out of an aimeat_message_send response (any nesting / casing)."""
    for d in _walk(resp):
        for k in ("thread_id", "threadId"):
            v = d.get(k)
            if isinstance(v, str) and v:
                return v
    return None


def _read_agent_messages(agent_name: str) -> dict | None:
    """Read this agent's message history. The `aimeat` connector CLI exposes NO message_history tool
    (it answers "Unknown CLI-callable tool: aimeat_message_history"), so the owner's prompt answer is
    read from GET /v1/agents/<agent>/messages — THROUGH THE DAEMON, which holds the agent's key and
    signs each call. Reading the stored token here instead is how the offers route came to 401 in
    silence: an enrolment replaces the v1 token file without deleting it, and the dead copy keeps
    being handed out until it expires. Returns the envelope's data (e.g. {"messages":[...]}) or None.

    A None here means the answer never arrived, so a workflow prompt stays unanswered rather than
    being read as a refusal — `_aimeat_rest` has already said WHY on stderr."""
    return _aimeat_rest(agent_name, "GET", f"{agent_route(agent_name)}/messages?per_page=50", retries=2)


def _find_prompt_answer(resp, prompt_id: str):
    """Find the owner's single-select answer matching prompt_id in a message-history response.
    Returns the chosen value (or free-text 'other'), or None if not answered yet."""
    for d in _walk(resp):
        meta = d.get("metadata")
        if isinstance(meta, dict):
            pa = meta.get("prompt_answer") or meta.get("promptAnswer")
            # The node stores/returns camelCase (promptId), even though the MCP tool docs say
            # prompt_id — accept BOTH so the owner's answer is actually matched.
            if isinstance(pa, dict) and (pa.get("prompt_id") or pa.get("promptId")) == prompt_id:
                return pa.get("choice") or pa.get("other") or pa.get("value")
    return None


def _read_deliverable(agent: str, short: str):
    """Fallback: scan this agent's memory list for a deliverable key containing the task short id."""
    for k in _keys_of(_aimeat_call(agent, "aimeat_memory_list", {})):
        if k.startswith(f"{crew_key(agent)}.") and short in k and k.endswith("latest_output"):
            r = _aimeat_call(agent, "aimeat_memory_read", {"key": k})
            return r.get("value") if isinstance(r, dict) else r
    return None


def _live_done(agent: str, tid: str) -> bool:
    """True when the worker's live-status memory says the run finished (state == 'done')."""
    r = _aimeat_call(agent, "aimeat_memory_read", {"key": f"{agent_key(agent)}.tasks.{tid}.live"})
    v = r.get("value") if isinstance(r, dict) else None
    return isinstance(v, dict) and v.get("state") == "done"


def _deliverable_by_key(agent: str, instruction: str, short: str):
    """Read the deliverable by its EXACT key (computed like the scaffold's _memory_key) — robust
    against memory_list pagination. The worker derives its key from the task description, which is
    the `instruction` we sent, so we can reproduce it."""
    slug = re.sub(r"[^a-z0-9]+", "-", (instruction or "").lower()).strip("-")[:32].strip("-")
    token = f"{slug}-{short}" if slug else short
    r = _aimeat_call(agent, "aimeat_memory_read", {"key": f"{crew_key(agent)}.{token}.latest_output"})
    return r.get("value") if isinstance(r, dict) else None


def _crew_roster() -> list[dict]:
    """Local crews/ as (agent, one-line summary) — cheap discovery, no network."""
    crews = Path.cwd() / "crews"
    roster = []
    if not crews.is_dir():
        return roster
    for p in sorted(crews.glob("*_crew.py")):
        if p.name.startswith("_"):
            continue
        try:
            txt = p.read_text(encoding="utf-8")
        except OSError:
            continue
        name_m = _AGENT_NAME_RE.search(txt)
        name = name_m.group(1) if name_m else p.stem
        summary = ""
        doc_m = re.search(r'"""(.*?)"""', txt, re.S)
        if doc_m:
            for line in doc_m.group(1).strip().splitlines():
                if line.strip():
                    summary = line.strip()
                    break
        roster.append({"agent": name, "summary": summary})
    return roster


def _mem_value(d: dict | None):
    """Pull the stored value out of an aimeat memory read (tolerates {value} or {data:{value}})."""
    if not isinstance(d, dict):
        return None
    if "value" in d:
        return d["value"]
    return (d.get("data") or {}).get("value")


def _peer_rows(coordinator_name: str) -> list[dict]:
    """The owner's agents as the NODE holds them (one call) — the authority on who exists."""
    data = _aimeat_call(coordinator_name, "aimeat_agents_list", {})
    agents = (data or {}).get("agents") or (data or {}).get("data", {}).get("agents") or []
    return [a for a in agents if isinstance(a, dict) and a.get("name") and a.get("gaii")]


def _gaii_map(coordinator_name: str) -> dict:
    """{agent_name: gaii} for the owner's agents (one call), so we can read another agent's public stats."""
    return {a["name"]: a["gaii"] for a in _peer_rows(coordinator_name)}


def _can_take_delegated_work(row: dict) -> bool:
    """Only a task-runner can ACT on a delegated task, so only a task-runner is worth delegating to.

    A task is auto-activated by the node when `queued && mode == 'task-runner'`; every other mode waits
    for the OWNER to start it, and there is no tool that lets an agent start one. So a subtask sent to
    an interactive peer sits queued for as long as the coordinator is willing to wait — measured
    2026-09-02, isoalice's workflow-manager delegated step 1 to its interactive concierge and burned
    the whole 1800 s timeout on a task nobody could start. A mode we cannot read is offered anyway;
    the node is the one adding fields, and refusing on an unknown value would hide a working peer.
    """
    mode = row.get("mode")
    return mode is None or str(mode) == "task-runner"


# Exploration cadence: roughly 1 in N delegation rounds is steered to an under-sampled crew so a
# new/evolved variant earns field ratings instead of starving behind a proven incumbent (cold-start fix).
EXPLORE_EVERY = 4


def _explore_seq_path(coordinator_name: str) -> Path:
    """File holding the coordinator's explore counter, so the 1-in-N cadence survives daemon restarts
    (in-memory state would reset to 0 every restart and re-bunch exploration). Under logs/ → gitignored."""
    return Path.cwd() / "logs" / ".explore" / f"{agent_file_stem(coordinator_name)}.seq"


def _read_explore_seq(coordinator_name: str) -> int:
    try:
        return int(_explore_seq_path(coordinator_name).read_text(encoding="utf-8").strip())
    except Exception:  # noqa: BLE001 — missing/corrupt counter just restarts the cadence at 0
        return 0


def _write_explore_seq(coordinator_name: str, n: int) -> None:
    try:
        p = _explore_seq_path(coordinator_name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(n), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"[{coordinator_name}] could not persist exploration sequence: {exc!r}", file=sys.stderr)


def _reputation(coordinator_name: str, agent: str, gaii: str | None) -> tuple[str, dict | None, dict | None]:
    """Reputation for one candidate as (suffix, selection, benchmark).

    `suffix` is the compact [live … · benchmark …] tag for the roster line; `selection`/`benchmark`
    are the parsed dicts (or None) so the caller can ALSO make the explore decision without re-reading.
    Reads the candidate's OWN public keys via memory_read_public. Best-effort — any miss yields ("", None, None).
    Live = field reputation (coordinator ratings on real tasks); benchmark = cold-start lab prior."""
    if not gaii:
        return "", None, None
    try:
        sel = _mem_value(
            _aimeat_call(
                coordinator_name,
                "aimeat_memory_read_public",
                {"gaii": gaii, "key": f"{agent_key(agent)}.statistics.custom.selection"},
            )
        )
        bench = _mem_value(
            _aimeat_call(
                coordinator_name,
                "aimeat_memory_read_public",
                {"gaii": gaii, "key": f"{agent_key(agent)}.statistics.custom.benchmark"},
            )
        )
    except Exception:  # noqa: BLE001 — reputation is advisory; never break discovery
        return "", None, None
    sel = sel if isinstance(sel, dict) else None
    bench = bench if isinstance(bench, dict) else None
    parts: list[str] = []
    if sel and sel.get("normalized") is not None:
        conf = "confident" if sel.get("confident") else f"unproven, n={sel.get('n')}"
        parts.append(f"live {sel.get('context')} {sel.get('normalized')} ({conf})")
    if bench and bench.get("normalized") is not None:
        vs = bench.get("vs_baseline") or {}
        flag = (
            f" vs {vs.get('base')}=PROMOTE"
            if vs.get("promote")
            else (f" vs {vs.get('base')}" if vs.get("base") else "")
        )
        dom = bench.get("by_domain") or {}
        best = f"; best@{max(dom, key=dom.get)}" if dom and any(v is not None for v in dom.values()) else ""
        parts.append(f"benchmark {bench.get('dimension')} {bench.get('normalized')}{flag}{best}")
    suffix = ("   [" + " · ".join(parts) + "]") if parts else "   [no reputation yet]"
    return suffix, sel, bench


# A weak coordinator model sometimes copies its OWN standing directives into a delegated worker's
# instruction, despite the prompt telling it not to (observed: the owner's "append ⚠️ directive-active"
# directive leaked into a worker prompt). Each worker applies its own directives, so we strip leaked
# directive content deterministically — stronger than trusting the model to obey "do not copy".
_QUOTED_RE = re.compile(r'["“‘\']([^"”’\'\n]{5,})["”’\']')
_SENTINEL_RE = re.compile(r"\b([A-Z][A-Z0-9]*_[A-Z0-9_]{2,})\b")  # ALLCAPS_WITH_UNDERSCORE tokens


def _directive_signatures(directives: str) -> list[str]:
    """Distinctive substrings of the coordinator's OWN directives — quoted markers (e.g.
    "⚠️ directive-active") and SENTINEL_TOKENs. We drop the scaffold's generic grounding rule so
    only owner-policy markers count; generic phrases (no quotes / no sentinel) are not signatures
    and stay unstripped (harmless if copied)."""
    body = (directives or "").replace(_GROUNDING_RULE, "")
    sigs = {m.group(1).strip() for m in _QUOTED_RE.finditer(body)}
    sigs |= {m.group(1) for m in _SENTINEL_RE.finditer(body)}
    return [s for s in sigs if len(s) >= 5]


def _strip_leaked_directives(instruction: str, sigs: list[str]) -> str:
    """Drop any line of `instruction` carrying one of the coordinator's directive signatures."""
    if not sigs or not instruction:
        return instruction
    kept = [ln for ln in instruction.splitlines() if not any(sig in ln for sig in sigs)]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def make_workflow_tools(
    coordinator_name: str,
    run_id: str,
    task_id: str | None = None,
    tag: str = "workflow",
    exclude: list[str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    directives: str = "",
    llm: Any = None,
    rate_workers: bool = False,
    max_subtasks: int = MAX_SUBTASKS,
) -> list:
    """Tools for the coordinator. Delegated workers publish into the SHARED TAG area
    agents.tag.<tag>.<run_id>.<worker>, which the coordinator reads with its OWN scope — so the
    <tag> must be assigned (Data Access -> Shared tags) to the coordinator AND every worker it uses.
    `exclude` agents are hidden from discovery and refused as targets. `task_id` (the coordinator's
    own task) is used to append "Delegated to X" / "Received from X" events to its timeline."""
    # `coordinator_name` may be a full identity (a GAII in a multi-owner connector home); peers are
    # named by their LOCAL name everywhere else, so block both spellings of self.
    blocked = set(exclude or []) | {coordinator_name, agent_local_name(coordinator_name)}
    state: dict = {"jobs": [], "seq": 0, "clarifications": 0}
    directive_sigs = _directive_signatures(directives)  # strip these if the model leaks them into a worker

    def _event(message: str) -> None:
        """Append a progress event to the coordinator's task so the delegation is visible on its timeline."""
        if task_id:
            _aimeat_call(
                coordinator_name,
                "aimeat_task_event",
                {"task_id": task_id, "type": "progress", "message": message},
            )

    def _own_task_ended() -> str | None:
        """The node's status for this coordinator's own task once it has ENDED, else None.

        Read from the node, never from anything kept here: the node fails a goal's coordinator task when
        the goal expires, stops or is done (aimeat-protocol 9a2d9b6b1), and a run that goes on giving
        work after that is the 22 status reports given after the goal had expired. A read that gives no
        status is not the node's word, and the work goes on."""
        if not task_id:
            return None
        status = _task_status(_aimeat_call(coordinator_name, "aimeat_task_get", {"task_id": task_id}))
        return status if status in _ENDED_TASK_STATUSES else None

    def _delegations() -> dict:
        """The subtasks given under this run's publish keys, by any run of this task (read once).

        Only a run of a NODE TASK has a record: its run id is the task's, so a second run of it is the
        same work. A run with no task (workflow-manager names it "manual") is new work every time, and
        a shared record would hand it the subtasks of an unrelated earlier run."""
        if not task_id:
            state.setdefault("delegations", {})
            return state["delegations"]
        if "delegations" not in state:
            got = _value_of(
                _aimeat_call(
                    coordinator_name, "aimeat_memory_read", {"key": _delegations_key(coordinator_name, run_id)}
                )
            )
            state["delegations"] = dict(got) if isinstance(got, dict) else {}
        return state["delegations"]

    def _save_delegations() -> None:
        if not task_id:
            return
        _aimeat_call(
            coordinator_name,
            "aimeat_memory_write",
            {"key": _delegations_key(coordinator_name, run_id), "value": state["delegations"]},
        )

    def _is_fresh(job: dict, value) -> bool:
        """A value under the job's key is its answer unless it was there before the subtask was given."""
        return value is not None and _fingerprint(value) != job.get("stale_fp")

    def _read_results(jobs: list) -> None:
        """One look at the shared tag area: every job in `jobs` whose answer has landed gets it."""
        listing = _aimeat_call(
            coordinator_name,
            "aimeat_memory_list",
            {"owner_scope": True, "prefix": f"agents.tag.{tag}.{run_id}.", "tags": [tag]},
        )
        # The listing says WHICH keys are there; the values come from a read. A listing stopped
        # carrying values in connector 3.13.0 (include=meta), which turned "the worker answered"
        # into "the worker never answered" without a single error line.
        from crewaimeat.memory_tools import owner_scope_values

        found = owner_scope_values(coordinator_name, [it.get("key") for it in _items_of(listing)])
        for job in jobs:
            fresh = found.get(job["pub_key"])
            if "result" not in job and _is_fresh(job, fresh):
                job["result"] = str(fresh)
                job["evalctx"] = _parse_evalctx(found.get(f"{job['pub_key']}.evalctx"))
                _event(f"Received result from {job['agent']}")

    def _ended_note(status: str) -> str:
        return (
            f"[the node has ended this task: {status}. Its goal expired, was stopped or is done. Give no more "
            "work for it and wait for nothing more; stop here and say what you have.]"
        )

    def _subtask_ended(job: dict) -> bool:
        """Whether the node says the job's subtask has ENDED; if so `job["ended"]` holds (status, reason).

        The node lets the agent that ordered a task read it (aimeat-protocol 21110f9b1); before that a
        failed subtask was learnt of only when the wait ran out, up to the run's whole limit. The reason
        is the outcome's message, which the node takes from the task's `failed` / `declined` event. A
        read that is refused (a node without the fix answers 403, which arrives here as None), gives no
        status or fails is not the node's word: the wait goes on as before. A `done` subtask has its
        answer read once more, since the deliverable may land a moment after the status."""
        resp = _aimeat_call(coordinator_name, "aimeat_task_get", {"task_id": job["tid"]})
        status = _task_status(resp)
        if status not in _ENDED_TASK_STATUSES:
            return False
        outcome = resp.get("outcome") if isinstance(resp, dict) else None
        reason = str((outcome or {}).get("message") or "") if isinstance(outcome, dict) else ""
        if status == "done":
            _read_results([job])
        if "result" not in job:
            job["ended"] = (status, reason)
            _event(f"Subtask for {job['agent']} ended {status} on the node" + (f": {reason[:120]}" if reason else ""))
        return True

    def _subtask_ended_text(job: dict) -> str:
        """What the coordinator's model reads for a subtask the node ended without an answer."""
        status, reason = job["ended"]
        where = f"the subtask '{job['title']}' given to {job['agent']} (task {job['tid']})"
        if status == "done":
            told = f" Its own words: {reason}" if reason else ""
            return (
                f"[{where} is done on the node, but no answer arrived under its key.{told} It is not given "
                "again: finish with what you have and say which part is missing.]"
            )
        return (
            f"[{where} ended {status} on the node: {reason or '(the node gave no reason)'}. It is not given "
            "again: finish with what you have, and say which part is missing and why.]"
        )

    @tool("discover_crews")
    def discover_crews() -> str:
        """List the crews available to delegate to, each with a one-line summary AND its reputation:
        live field score (from real-task ratings) + lab benchmark (A/B test result). Call this first to
        decide which crew should do each subtask. When two crews do the same thing (e.g. an agent and an
        evolved variant), use the reputation to choose."""
        # THE NODE SAYS WHO EXISTS; the local checkout only supplies the one-line summary. A crew file
        # in `crews/` is not an agent — it is an agent HERE, in this repo, for whoever last started a
        # fleet from it. Delegating by that list offered isoalice's workflow-manager 49 peers from the
        # crewaimeat checkout on 2026-09-02, none of which existed on its node, while the three agents
        # that DID exist for that owner were invisible: they are defined on the node and have no local
        # file at all. `aimeat_agents_list` answers for exactly one owner, which is the right roster.
        rows = state.get("peer_rows")
        if rows is None:
            rows = state["peer_rows"] = _peer_rows(coordinator_name)
        gaii_map = state["gaii_map"] = {r["name"]: r["gaii"] for r in rows}
        local = {c["agent"]: c["summary"] for c in _crew_roster()}
        waiting = sorted(r["name"] for r in rows if r["name"] not in blocked and not _can_take_delegated_work(r))
        if rows:
            roster = [
                {"agent": r["name"], "summary": local.get(r["name"]) or "(defined on the node — no local crew file)"}
                for r in sorted(rows, key=lambda r: r["name"])
                if r["name"] not in blocked and _can_take_delegated_work(r)
            ]
        else:
            # The node could not be asked (it prints the reason). Fall back to the checkout rather than
            # delegate to nobody — and SAY which list this is, so a wrong target reads as unverified
            # rather than as "that agent is broken".
            roster = [c for c in _crew_roster() if c["agent"] not in blocked]
        if not roster:
            if waiting:
                return (
                    "No delegable crews found. These exist but cannot act on a delegated task — their "
                    f"owner starts their work by hand: {', '.join(waiting)}. Do the work yourself and "
                    "say which part you could not hand off."
                )
            return "No delegable crews found."
        lines = []
        if not rows:
            lines.append("(Could not reach the node's agent list — these are the local crew files, unverified.)")
        if waiting:
            lines.append(
                f"(Exists but cannot be delegated to — their owner starts their work by hand: {', '.join(waiting)}.)"
            )
        under: list[tuple[str, int]] = []  # under-sampled-but-plausible crews → explore candidates
        for c in roster:
            suffix, sel, bench = _reputation(coordinator_name, c["agent"], gaii_map.get(c["agent"]))
            lines.append(f"- {c['agent']}: {c['summary']}{suffix}")
            n = int((sel or {}).get("n") or 0)
            confident = bool(sel and sel.get("confident"))
            # A crew worth exploring has SOME positive signal (a benchmark, i.e. it won an A/B, or live
            # traction) yet is not confident yet. A cold crew with neither is left alone (avoid feeding junk).
            if (bench is not None or n > 0) and not confident:
                under.append((c["agent"], n))
        # Hybrid explore: a deterministic counter DECIDES which round explores and which crew gets it;
        # the LLM still matches lane/intent. Every ~EXPLORE_EVERY-th discovery becomes an explore turn.
        # The counter is loaded from disk once (survives daemon restarts) then persisted after each bump.
        if "disc_seq" not in state:
            state["disc_seq"] = _read_explore_seq(coordinator_name)
        state["disc_seq"] += 1
        _write_explore_seq(coordinator_name, state["disc_seq"])
        explore_line = ""
        if under and state["disc_seq"] % EXPLORE_EVERY == 0:
            pick, pn = under[(state["disc_seq"] // EXPLORE_EVERY - 1) % len(under)]
            explore_line = (
                f"\n\n⚡ EXPLORE QUOTA ACTIVE this round: if the task matches its lane, delegate it to "
                f"**{pick}** (unproven, n={pn}) to gather field evidence — an under-sampled crew earns (or "
                f"loses) its place only by getting rated. Once it is confident it competes on pure score. "
                f"Still honor explicit task intent if it clearly points elsewhere."
            )
        return (
            "Available crews (reputation in [brackets]: 'live' = field score from real ratings, "
            "'benchmark' = lab A/B result; both normalized 0-1, higher is better):\n"
            + "\n".join(lines)
            + "\n\nHow to choose: prefer the highest CONFIDENT live score for the task's dimension. "
            "If a strong candidate has no live data yet but a benchmark marked PROMOTE, give it the "
            "subtask to gather field evidence (that is how a new/evolved crew earns its track record). "
            "Honor explicit task intent over the score when they conflict (e.g. a deliberately simple ask)."
            + explore_line
        )

    def _dispatch_one(target_agent: str, title: str, instruction: str):
        """Create one subtask for another crew. Returns (job, None) on success or (None, error).

        The worker is told to publish its deliverable into a UNIQUE shared-tag key (the scaffold
        writes it there deterministically); we read it back with our own scope. The key carries a
        per-run sequence number so delegating to the SAME crew twice (e.g. a pipeline that revisits
        a crew) never collides on one key."""
        if spawn_state.in_lent_slot():
            return None, _NO_ROOM
        if len(state["jobs"]) >= max_subtasks:
            return None, f"Refused: subtask cap ({max_subtasks}) reached. Gather what you have instead."
        if target_agent in blocked:
            return None, f"Refused: '{target_agent}' is not a delegable crew. Call discover_crews to see valid targets."
        # Refuse a peer whose tasks only its OWNER can start, rather than create one and wait out the
        # whole timeout on it. Checked here as well as in discovery because the model can name a target
        # it never saw listed.
        _row = next((r for r in (state.get("peer_rows") or []) if r.get("name") == target_agent), None)
        if _row is not None and not _can_take_delegated_work(_row):
            return None, (
                f"Refused: '{target_agent}' runs in {_row.get('mode')!r} mode — its owner starts its work by "
                "hand, so a subtask sent there would sit unstarted. Pick another crew or do this part yourself."
            )
        ended = _own_task_ended()
        if ended:
            return None, f"Refused: {_ended_note(ended)}"
        if _wait_budget(timeout) <= 0:
            return None, (
                "Refused: this run is about to be ended by its time limit, so nobody would be left to read "
                "a subtask's answer. Give no more work in this run; finish with what you have."
            )
        instruction = _strip_leaked_directives(instruction, directive_sigs)  # the worker applies its own
        state["seq"] += 1
        pub_key = f"agents.tag.{tag}.{run_id}.{target_agent}.{state['seq']}"
        # THE SAME PUBLISH KEY IS THE SAME SUBTASK. `run_id` is the coordinator's task id, so a run of the
        # same task again (killed at its limit, or re-run on a wake) rebuilds these keys in the same
        # order. Each such run used to give a NEW subtask under the old key: on the organisation node
        # (4.-7.12.2026) one status report was given 76 times. The subtasks given are kept on the node,
        # so a later run waits for the one already given, or reads the answer it left.
        known = _delegations().get(pub_key)
        if isinstance(known, dict) and known.get("tid"):
            job = {
                "agent": known.get("agent") or target_agent,
                "tid": known["tid"],
                "title": known.get("title") or title,
                "pub_key": pub_key,
                "instruction": instruction,
                "stale_fp": known.get("stale_fp"),
                "reused": True,
            }
            if known.get("cancelled"):
                job["cancelled"] = True
            state["jobs"].append(job)
            _event(f"Waiting again for {job['agent']}: {job['title']} (task {job['tid']}, given by an earlier run)")
            return job, None
        full_instruction = f'{instruction}\n\n<<AIMEAT_PUBLISH key="{pub_key}" tag="{tag}">>'
        # Retry transient create failures before surfacing one. Under connector load the node can return
        # a null/HTML (non-JSON) response for a moment; a real "agent missing" error repeats, a transient
        # blip clears on retry. Retrying here stops a coordinator from forging a REDUNDANT specialist over
        # a momentary null when the target crew actually exists and is reachable.
        # WHAT IS ALREADY UNDER THIS KEY IS NOT OUR ANSWER. `run_id` is the coordinator's TASK id on the
        # node-backed path, so a task run a SECOND time (a retry, or a worker the spawner reaped) rebuilds
        # the very same key — and the wait would return the previous attempt's deliverable the instant it
        # started, while the subtask it just queued runs on with nobody reading it. Measured 2026-09-02:
        # `delegate_and_wait` answered in 0 s from a 37-minute-old write and abandoned a live subtask.
        stale = _value_of(_aimeat_call(coordinator_name, "aimeat_memory_read", {"key": pub_key, "owner_scope": True}))

        tid, resp = None, None
        for _attempt in range(3):
            resp = _aimeat_call(
                coordinator_name,
                "aimeat_task_create",
                {"target_agent": target_agent, "title": title, "description": full_instruction, "status": "queued"},
            )
            tid = _find_id(resp)
            if tid:
                break
            if _attempt < 2:
                time.sleep(3)
        if not tid:
            return None, f"Failed to create subtask for {target_agent} after 3 attempts: {json.dumps(resp)[:200]}"
        job = {
            "agent": target_agent,
            "tid": tid,
            "title": title,
            "pub_key": pub_key,
            "instruction": instruction,
            # What sat under the key before we asked; the wait must see a CHANGE. A fingerprint, so the
            # record below need not copy a previous deliverable.
            "stale_fp": _fingerprint(stale),
        }
        state["jobs"].append(job)
        _delegations()[pub_key] = {"tid": tid, "agent": target_agent, "title": title, "stale_fp": job["stale_fp"]}
        _save_delegations()
        _event(f"Delegated to {target_agent}: {title}")
        return job, None

    def _await_job(job: dict) -> str | None:
        """Poll the shared-tag area until this job's deliverable lands. None when it arrived
        (job['result'] set); otherwise why the wait ended: "subtask" (the node ended the subtask,
        `job['ended']`), "timeout", or the ended status the node gives this coordinator's own task."""
        budget = _wait_budget(timeout)
        waited = 0
        with spawn_state.waiting_for([job["agent"]]):  # the spawner may lend it a slot (_lend_to)
            while True:
                _read_results([job])
                if "result" in job:
                    return None
                if _subtask_ended(job):
                    return None if "result" in job else "subtask"
                if waited >= budget:
                    return "timeout"
                ended = _own_task_ended()
                if ended:
                    return ended
                time.sleep(POLL_SECONDS)
                waited += POLL_SECONDS

    def _do_cancel_pending(jobs: list | None = None) -> list:
        """Write the cancel marker agents.cancel.run.<run> (owner-visible) with the not-yet-collected
        subtask ids (of `jobs`, else of the whole run), so idle workers stop instead of grinding on
        results no one awaits. The node pushes `task.cancelled` for each id to the worker's connector,
        whose daemon fails the task before it starts; work already mid-flight finishes (cooperative).
        The marker keeps the ids an earlier write put there, and the run's record of its subtasks says
        which were cancelled, so a later run of the same task does not give them again. Returns the
        cancelled ids."""
        # A subtask the node has already ended is not cancelled: its end is the worker's, and a marker
        # for it changes nothing.
        targets = [
            j
            for j in (state["jobs"] if jobs is None else jobs)
            if "result" not in j and "ended" not in j and j.get("tid")
        ]
        pending_ids = [j["tid"] for j in targets]
        if not pending_ids:
            return []
        key = f"agents.cancel.run.{run_id}"
        earlier = _value_of(_aimeat_call(coordinator_name, "aimeat_memory_read", {"key": key}))
        ids = [str(x) for x in earlier] if isinstance(earlier, list) else []
        ids += [t for t in pending_ids if t not in ids]
        _aimeat_call(coordinator_name, "aimeat_memory_write", {"key": key, "value": ids, "visibility": "owner"})
        records = _delegations()
        for j in targets:
            j["cancelled"] = True
            if isinstance(records.get(j["pub_key"]), dict):
                records[j["pub_key"]] = {**records[j["pub_key"]], "cancelled": True}
        _save_delegations()
        _event(f"Cancelled {len(pending_ids)} pending subtask(s)")
        return pending_ids

    def _judge_and_rate(job: dict) -> None:
        """Coordinator rates a worker it consumed (AIMEAT rate endpoint). One judge classifies the
        deliverable and scores the right dimension: faithfulness vs cited sources for factual-type
        contexts (source_grounded=true), or output-alone craft for creative (source_grounded=false).
        POSTs to the worker's task with the worker's eval-context as metadata. planning/communication/
        other are not auto-rated. Inter-agent (coordinator != worker), so it passes the rate gate.
        Best-effort; never raises."""
        if not (rate_workers and llm) or job.get("rated") or "result" not in job:
            return
        job["rated"] = True
        verdict = _judge_deliverable(llm, job.get("instruction") or job["title"], job["result"])
        if not verdict:
            print(
                f"[{coordinator_name}] rating skipped for {job['agent']}: judge gave no parseable verdict",
                file=sys.stderr,
            )
            return
        context, stars, unsupported = verdict
        # factual-type contexts are rated source-grounded (faithfulness vs cited sources); creative is
        # rated output-alone (craft) with source_grounded=false (the rate gate allows ungrounded creative).
        # planning/communication/other aren't auto-rated in v1.
        if context in _GROUNDED_CONTEXTS:
            source_grounded = True
        elif context == "creative":
            source_grounded = False
        else:
            print(
                f"[{coordinator_name}] rating skipped for {job['agent']}: context '{context}' not auto-rated in v1",
                file=sys.stderr,
            )
            _event(f"Rating skipped for {job['agent']}: context '{context}' not auto-rated in v1")
            return
        ectx = job.get("evalctx") or {}
        meta = {k: ectx[k] for k in ("temperature", "tokens_in", "tokens_out", "tokens_total") if k in ectx}
        body = {
            "stars": stars,
            "context": context,
            "source_grounded": source_grounded,
            "unsupported": unsupported,
            "evaluated_model": ectx.get("model") or os.getenv("OPENROUTER_MODEL"),
            "metadata": meta,
            "comment": ("source-grounded faithfulness judge" if source_grounded else "output-alone craft judge")
            + " by coordinator",
        }
        # The deliverable lands in the tag area (worker's publish callback) BEFORE the worker's task is
        # marked 'done' (its finalize callback runs after); the rate endpoint accepts only 'done' tasks,
        # so an early POST is rejected. Retry while the worker finalizes (403 self / 422 grounding are
        # definitive — never retry those).
        ok, status, detail = _rate_task(coordinator_name, job["agent"], job["tid"], body)
        attempts = 1
        while not ok and status not in (403, 422) and attempts < 5:
            time.sleep(POLL_SECONDS)
            ok, status, detail = _rate_task(coordinator_name, job["agent"], job["tid"], body)
            attempts += 1
        if ok:
            msg = f"Rated {job['agent']} {body['stars']}/5 ({context}, unsupported={body['unsupported']})"
        elif status == 403:
            msg = f"Rating rejected 403 self-rating for {job['agent']} (unexpected: coordinator≠worker)"
        elif status == 422:
            msg = f"Rating rejected 422 GROUNDING_REQUIRED for {job['agent']}"
        else:
            msg = f"Rating failed for {job['agent']} after {attempts} tries (status={status}): {detail[:80]}"
        print(f"[{coordinator_name}] {msg}", file=sys.stderr)
        _event(msg)

    @tool("delegate_subtask")
    def delegate_subtask(target_agent: str, title: str, instruction: str) -> str:
        """Fan-out: create a subtask for another same-owner crew. Call once per subtask. The crew runs
        it in parallel with the others; you gather everything later with collect_results. IMPORTANT:
        the target crew does NOT see the overall goal — `instruction` must be a complete, self-contained
        prompt with everything that crew needs."""
        job, err = _dispatch_one(target_agent, title, instruction)
        if err:
            return err
        return f"Delegated '{title}' to {target_agent} (task {job['tid']}). Subtasks so far: {len(state['jobs'])}."

    @tool("delegate_and_wait")
    def delegate_and_wait(target_agent: str, title: str, instruction: str) -> str:
        """Delegate ONE subtask and BLOCK until its result is ready, then return that result inline.

        Use this for a DEPENDENT step: when one crew needs another crew's output, delegate_and_wait the
        prerequisite, then paste its returned text into the next crew's instruction (the next crew is
        self-contained and does not see the goal). Chain these for an A -> B -> C pipeline. For
        independent pieces that can run at the same time, prefer delegate_subtask (many) +
        collect_results (once) — do not serialize work that has no dependency."""
        job, err = _dispatch_one(target_agent, title, instruction)
        if err:
            return err
        if job.get("cancelled"):
            # Given by an earlier run of this task and cancelled when that run's wait ran out. It may
            # still have finished (cancelling is cooperative); if it left no answer it is not given again.
            _read_results([job])
            if "result" in job:
                return f"Result from {job['agent']} — {job['title']}:\n{job['result']}"
            return (
                f"[the subtask for '{job['title']}' (task {job['tid']}, {job['agent']}) was cancelled when an "
                "earlier run of this task stopped waiting for it, and it left no answer. It is not given "
                "again: finish with what you have and say which part is missing.]"
            )
        why = _await_job(job)
        if why is None:
            _judge_and_rate(job)
            return f"Result from {job['agent']} — {job['title']}:\n{job['result']}"
        if why == "subtask":
            return _subtask_ended_text(job)  # ended by its worker: nothing to cancel
        _do_cancel_pending([job])
        if why != "timeout":
            return f"[no result from {job['agent']}; its subtask {job['tid']} is cancelled] {_ended_note(why)}"
        return (
            f"[no result from {job['agent']} in the time this run had to wait; its subtask {job['tid']} is "
            "cancelled and will not be given again by this task.] Proceed with what you have and say which "
            "part is missing."
        )

    @tool("rate_delegated_work")
    def rate_delegated_work(target_agent: str, verify_passed: bool, fix_rounds: int = 0, note: str = "") -> str:
        """Rate a crew you delegated to THIS run, grounded in the DETERMINISTIC verify outcome (not an
        LLM opinion). Call this ONCE, AFTER your verify_render gate has resolved, for the crew that
        delivered the build. The score is computed for you from the objective result:
          verify PASS first-try (fix_rounds=0) -> 5 ; PASS after 1 fix round -> 4 ; 2 -> 3 ; 3+ -> 2 ;
          never PASSED (verify_passed=false) -> 1.
        It POSTs to that worker's task (AIMEAT /tasks/:id/rate, context=code) so the score shows on the
        Quality tab and feeds the worker's reputation. Args: verify_passed (did the FINAL verify_render
        PASS?), fix_rounds (how many fix->reverify cycles you ran), optional short note."""
        jobs = [j for j in state["jobs"] if j.get("agent") == target_agent and j.get("tid")]
        if not jobs:
            return (
                f"Refused: no delegated job for '{target_agent}' in this run to rate. Only rate a crew "
                "you delegated to (via delegate_and_wait / delegate_subtask) this run."
            )
        job = jobs[-1]
        if job.get("rated"):
            return f"Already rated {target_agent} for this run."
        try:
            fr = max(0, int(fix_rounds))
        except Exception:  # noqa: BLE001
            fr = 0
        stars = 1 if not verify_passed else {0: 5, 1: 4, 2: 3}.get(fr, 2)
        ectx = job.get("evalctx") or {}
        meta = {k: ectx[k] for k in ("temperature", "tokens_in", "tokens_out", "tokens_total") if k in ectx}
        verdict = "VERIFY PASS" if verify_passed else "VERIFY FAIL"
        body = {
            "stars": stars,
            "context": "code",
            "source_grounded": True,
            "unsupported": 0,
            "evaluated_model": ectx.get("model") or os.getenv("OPENROUTER_MODEL"),
            "metadata": meta,
            "comment": (f"verify-grounded: {verdict} after {fr} fix round(s) — conductor deterministic render gate")
            + (f". {note}" if note else ""),
        }
        ok, status, detail = _rate_task(coordinator_name, target_agent, job["tid"], body)
        attempts = 1
        while not ok and status not in (403, 422) and attempts < 5:
            time.sleep(POLL_SECONDS)
            ok, status, detail = _rate_task(coordinator_name, target_agent, job["tid"], body)
            attempts += 1
        job["rated"] = True
        if ok:
            msg = f"Rated {target_agent} {stars}/5 (verify-grounded: {verdict}, {fr} fix round(s))"
        elif status == 403:
            msg = f"Rating rejected 403 self-rating for {target_agent} (unexpected: coordinator≠worker)"
        else:
            msg = f"Rating not recorded for {target_agent} (status={status}): {detail[:80]}"
        _event(msg)
        print(f"[{coordinator_name}] {msg}", file=sys.stderr)
        return msg

    @tool("collect_results")
    def collect_results() -> str:
        """Fan-in: wait for ALL delegated subtasks to finish and return each crew's deliverable. Call
        this ONCE, after you have delegated every subtask. Crews that do not finish within the timeout
        are reported as gaps so you can synthesize with what arrived."""
        if not state["jobs"]:
            return "No subtasks were delegated; nothing to collect."
        budget = _wait_budget(timeout)
        waited = 0
        ended = None
        with spawn_state.waiting_for([]) as now_waiting_for:  # the spawner may lend one of them a slot
            while True:
                pending = [j for j in state["jobs"] if "result" not in j and "ended" not in j]
                if not pending:
                    break
                # Read the shared tag area with the coordinator's OWN scope. owner_scope=true returns
                # all owner-visible memory across same-owner agents (tags do not gate access), so one
                # list call gathers every worker's deliverable for this run. No token borrowing.
                _read_results(pending)
                for job in pending:
                    if "result" not in job:
                        _subtask_ended(job)  # the node's word on the subtask itself
                if all("result" in j or "ended" in j for j in state["jobs"]) or waited >= budget:
                    break
                ended = _own_task_ended()
                if ended:
                    break
                now_waiting_for(j["agent"] for j in pending if "result" not in j and "ended" not in j)
                time.sleep(POLL_SECONDS)
                waited += POLL_SECONDS
        # Timed out with stragglers? Cancel them so abandoned workers stop grinding (circuit breaker).
        if any("result" not in j for j in state["jobs"]):
            _do_cancel_pending()
        # Rate each worker that delivered (coordinator -> worker, source-grounded). Best-effort.
        for job in state["jobs"]:
            _judge_and_rate(job)
        parts = [_ended_note(ended)] if ended else []
        for j in state["jobs"]:
            if "result" in j:
                body = j["result"]
            elif "ended" in j:
                body = _subtask_ended_text(j)
            else:
                body = "[no result in the time this run had to wait — subtask cancelled]"
            parts.append(f"### From {j['agent']} — {j['title']}\n{body}")
        return "\n\n".join(parts)

    @tool("cancel_pending")
    def cancel_pending() -> str:
        """Cancel every delegated subtask that has NOT finished yet, so idle/abandoned workers stop
        instead of grinding on results no one is waiting for. Use it to prune speculative branches you
        no longer need, or to stay within budget. (collect_results calls this automatically when it
        times out.) Workers honour the cancel marker before their next run; work already mid-flight
        finishes."""
        ids = _do_cancel_pending()
        if not ids:
            return "No pending subtasks to cancel."
        return f"Cancelled {len(ids)} pending subtask(s): {', '.join(ids)}."

    @tool("commission_crew")
    def commission_crew(agent_name: str, capability: str) -> str:
        """When NO existing crew can do part of the goal, ask crew-forge to BUILD a new one. Give it a
        short kebab `agent_name` and a clear `capability` description. crew-forge designs, registers,
        and launches it; the owner approves it once. AFTER commissioning, call wait_for_crew(agent_name)
        before delegating to it. Use this only for a genuine capability gap — prefer existing crews."""
        if spawn_state.in_lent_slot():
            return _NO_ROOM
        instruction = f"/build Create a task-runner crew named exactly '{agent_name}'. It should: {capability}"
        resp = _aimeat_call(
            coordinator_name,
            "aimeat_task_create",
            {
                "target_agent": "crew-forge",
                "title": f"Build {agent_name}",
                "description": instruction,
                "status": "queued",
            },
        )
        tid = _find_id(resp)
        if not tid:
            return f"Failed to commission '{agent_name}' from crew-forge: {json.dumps(resp)[:200]}"
        _event(f"Commissioned crew-forge to build '{agent_name}'")
        return (
            f"Asked crew-forge to build '{agent_name}' (task {tid}). It will be registered and launched, "
            f"then the owner approves it. Call wait_for_crew('{agent_name}') next, then delegate to it."
        )

    @tool("wait_for_crew")
    def wait_for_crew(agent_name: str) -> str:
        """Wait until a commissioned crew is registered on the node and can receive a subtask. Call
        this after commission_crew and before delegate_subtask. (The crew may still need owner approval
        before it actually runs — collect_results waits for that part.)"""
        waited = 0
        budget = _wait_budget(timeout)
        with spawn_state.waiting_for(["crew-forge"]):  # who builds it: the spawner may lend it a slot
            while waited < budget:
                if agent_name in _agent_names(_aimeat_call(coordinator_name, "aimeat_agents_list", {})):
                    _event(f"Crew '{agent_name}' is registered")
                    return (
                        f"'{agent_name}' is registered — you can delegate a subtask to it now. It runs once "
                        "the owner approves it; collect_results will wait for the result."
                    )
                time.sleep(POLL_SECONDS)
                waited += POLL_SECONDS
        return f"'{agent_name}' has not appeared yet — crew-forge may still be building it, or it awaits approval."

    @tool("ask_owner")
    def ask_owner(question: str, options: str) -> str:
        """Ask the HUMAN owner a single-select question when an instruction is genuinely ambiguous —
        do NOT guess. `options` is 2-6 likely interpretations (an 'Other' free-text choice is offered
        automatically; do not add it yourself). PREFER a JSON array — e.g. ["Text only (date, title,
        body)", "With photos"] — so an option may itself contain commas; a plain comma-separated string
        also works but then NO option may contain a comma (it would be split into pieces). Blocks until
        the owner picks one (or a timeout), then returns their choice so you can proceed. Use sparingly:
        only for real ambiguity that changes the work."""
        if state["clarifications"] >= MAX_CLARIFICATIONS:
            return "Clarification limit reached — proceed with your best assumption and state it in your result."
        # Parse options robustly: a JSON array (option text may contain commas), else a '|'-delimited
        # list, else comma-split. Plain comma-split alone shatters an option like
        # "Text only (date, title, body)" into 3 bogus options — accept the safer forms first.
        _raw = (options or "").strip()
        opts = None
        if _raw.startswith("["):
            try:
                _parsed = json.loads(_raw)
                if isinstance(_parsed, list):
                    opts = [str(o).strip() for o in _parsed if str(o).strip()]
            except Exception:  # noqa: BLE001
                opts = None
        if opts is None:
            _delim = "|" if "|" in _raw else ","
            opts = [o.strip() for o in _raw.split(_delim) if o.strip()]
        if len(opts) < 2:
            return "Refused: give at least 2 options (a JSON array, or a comma- or '|'-separated list) covering the likely interpretations."
        state["clarifications"] += 1
        pid = f"{run_id}-clarify-{state['clarifications']}"
        payload = {
            "content": f"**Clarification needed**\n\n{question}",
            "metadata": {"prompt": {"prompt_id": pid, "question": question, "options": opts, "allow_other": True}},
        }
        if task_id:
            payload["linked_task_id"] = task_id
        send = _aimeat_call(coordinator_name, "aimeat_message_send", payload)
        _event(f"Asked owner for clarification: {question[:80]}")
        thread_id = _find_thread_id(send)  # noqa: F841  (kept for clarity; correlated below by task id)
        waited = 0
        while waited < CLARIFY_TIMEOUT:
            hist = _read_agent_messages(coordinator_name)  # REST: the CLI has no message_history tool
            ans = _find_prompt_answer(hist, pid)
            if ans is not None:
                _event(f"Owner answered: {str(ans)[:80]}")
                return f"Owner chose: {ans}"
            time.sleep(POLL_SECONDS)
            waited += POLL_SECONDS
        return (
            f"No answer within {CLARIFY_TIMEOUT}s — proceed with your best assumption for "
            f"'{question[:60]}' and note the assumption in your result."
        )

    tools = [
        discover_crews,
        delegate_subtask,
        delegate_and_wait,
        rate_delegated_work,
        collect_results,
        cancel_pending,
        commission_crew,
        wait_for_crew,
        ask_owner,
    ]
    # Disable CrewAI's tool-result cache on ALL of these. They are stateful / side-effecting and
    # several are argument-identical across calls (collect_results / cancel_pending take no args), so
    # the cache would serve a stale first-call result for a later call — e.g. collect_results returning
    # the first poll's partial set instead of re-waiting for a worker delegated AFTER that call. That
    # exact bug let a freshly-commissioned crew's result be missed and the task complete prematurely.
    for _t in tools:
        try:
            _t.cache_function = lambda *_a, **_k: False
        except Exception:  # noqa: BLE001 — tool object may not expose it on some versions
            pass
    return tools
