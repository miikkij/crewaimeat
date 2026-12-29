"""Reusable AIMEAT crew scaffold — the validated, pitfall-covered base.

Reuse the AIMEAT wiring as-is: define only your DOMAIN agents + tasks (a
`build_domain` function) and hand them to `run_crew(CrewSpec(...))`. This module
provides everything that was hard to get right, verified end-to-end against
https://aimeat.io:

- deterministic onboarding gate + one-shot Hello Integration (no LLM in the gate)
- run_crew_daemon wiring with the right LLM (two-phase: propose on queued /
  execute on active)
- the run's close IN CODE: publish to AIMEAT memory + mark todos done ONE AT A TIME
  with read-after-write verify + complete the task (`_ClosingCrew`; no model call)
- one statistics line per run (crewaimeat.run_stats): path, model calls, tokens, time
- the live progress bridge (crewaimeat.progress): milestones -> aimeat_task_event,
  5s live status -> memory key agents.<agent>.tasks.<id>.live
- current-date injection so the crew never hallucinates "today"

Why reuse it: each item above was a real failure we diagnosed and fixed (tool-call
races losing todo writes, OpenRouter empty-choices crashes, date hallucination,
onboarding cache loops). Reusing the scaffold keeps them fixed.

Minimal usage:

    from crewai import Agent, Task
    from crewaimeat.aimeat_crew import BuildContext, CrewSpec, run_crew

    def build_domain(ctx: BuildContext) -> tuple[list, list]:
        worker = Agent(role="Worker", goal="...", backstory="...", llm=ctx.llm)
        task = Task(description=f"{ctx.today}\\n\\n{ctx.prompt}", agent=worker,
                    expected_output="...")
        return [worker], [task]  # (agents, tasks) — last task's output is published

    def run():
        run_crew(CrewSpec(agent_name="my-crew", build_domain=build_domain))
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from crewaimeat.agent_manifest import agent_file_stem, agent_key, agent_route, crew_key

for _s in (sys.stdout, sys.stderr):
    _r = getattr(_s, "reconfigure", None)
    if _r:
        _r(encoding="utf-8")

import requests  # noqa: E402 — ships with aimeat-crewai
from aimeat_crewai import (  # noqa: E402
    OnboardingError,
    create_liaison_agent,
    ensure_serve,
    run_crew_daemon,
    run_hello_integration,
    serve_auth_headers,
    serve_params,
    stdio_params,
)
from aimeat_crewai.daemon import DAEMON_DEFAULT_TOOL_FILTER, DAEMON_TOOLS_IF_OFFERED, _default_propose_crew  # noqa: E402
from aimeat_crewai.liaison import AimeatLiaisonError  # noqa: E402 — raised when a filtered tool is not offered
from aimeat_crewai.liaison_handle import LiaisonHandle, lazy_liaison  # noqa: E402 — 0.45.0, the floor
from aimeat_crewai.mcp_client import AimeatServeError  # noqa: E402 — raised when no live serve daemon
from crewai import Agent, Crew, Process, Task  # noqa: E402

from crewaimeat import credentials as _credentials  # noqa: E402

# The stored credential, found by the agent's NAME whatever this is handed (crewaimeat.credentials).
# None when the package has no reader, which every caller below already allows for.
_aimeat_read_token = _credentials.read_token if _credentials.HAS_READER else None

from crewaimeat.directives import fetch_directives, format_directives  # noqa: E402
from crewaimeat.llm import get_llm  # noqa: E402
from crewaimeat.progress import install_progress  # noqa: E402
from crewaimeat.run_end import disk_full_said  # noqa: E402
from crewaimeat.spawn_state import note_task_started  # noqa: E402
from crewaimeat.verify_report import report_message, split_provenance, split_stock_opener, split_verify  # noqa: E402

# run_crew() exits with this code when the agent's token is no longer accepted by the
# node (needs re-approval). The watchdog scripts treat it as "stop, don't restart".
AUTH_EXIT_CODE = 78


# Lock-file handles for the single-instance guard, kept alive for the whole process lifetime
# (the OS advisory lock is held only while the handle is open).
_SINGLE_INSTANCE_HANDLES: list = []


def _acquire_single_instance(agent_name: str) -> bool:
    """Best-effort name-based single-instance lock so only ONE daemon runs per agent.

    Returns True if this process is the sole daemon for `agent_name`, False if another live
    daemon already holds the lock. The lock is an OS advisory lock on logs/.locks/<agent>.lock
    held for the whole process lifetime; it releases automatically when the process dies, so a
    crash never leaves a stale lock. If locking is unavailable it returns True (never blocks a
    legitimate start). This catches duplicates launched any way (uv run, .\\crews\\, a stray
    watchdog, an orphaned daemon) — unlike a command-line scan, which a differing path string
    defeats.
    """
    lock_dir = Path.cwd() / "logs" / ".locks"
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        fh = open(lock_dir / f"{agent_file_stem(agent_name)}.lock", "a+")
    except OSError:
        return True  # cannot create the lock file -> do not block startup
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return False  # another daemon holds the lock
    _SINGLE_INSTANCE_HANDLES.append(fh)  # keep it open (and locked) for the process lifetime
    return True


def _release_single_instance(agent_name: str) -> None:
    """Give back the lock this process took for `agent_name`, so the agent's daemon can start again
    IN THIS PROCESS. The lock is per open file, so a second `_acquire_single_instance` from the same
    process is refused while the first handle is held. Used by `json_agent` when an agent that waited
    for its definition starts on it. A lock this process does not hold is left alone."""
    name = f"{agent_file_stem(agent_name)}.lock"
    for fh in [h for h in _SINGLE_INSTANCE_HANDLES if Path(getattr(h, "name", "")).name == name]:
        _SINGLE_INSTANCE_HANDLES.remove(fh)
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass  # closing the file below releases it too
        fh.close()


# --------------------------------------------------------------------------- #
# Public API: what a crew author fills in
# --------------------------------------------------------------------------- #
@dataclass
class BuildContext:
    """Passed to your build_domain(ctx). Everything you need to define agents/tasks."""

    task: dict  # the raw AIMEAT task (id, title, description, ...)
    prompt: str  # task.description or task.title — the user's actual request
    llm: Any  # the shared LLM (crewaimeat.llm.get_llm); pass to your Agents
    today: str  # current-time context string — prepend to time-sensitive tasks
    directives: str = ""  # owner-set behavioral directives (GET /v1/agents/me/directives),
    #   already formatted. The scaffold also prepends these to every domain task, so they bind
    #   behavior automatically; reference ctx.directives only if you want finer placement.
    offer: dict | None = None  # when the task was ordered from this agent's Offers surface
    #   (scope.kind == 'offer'), the RESOLVED offer descriptor. ctx.prompt stays the user's RAW
    #   request — never the offer's own ask/example text (re-feeding it made agents treat their
    #   boilerplate as the request). Use ctx.offer only to pick a mode/command for the work.
    skills: list | None = None  # the crew's SKILL.md skills (CrewSpec.skills), loaded + validated
    #   ONCE at daemon start as crewai Skill objects (crewaimeat.skills.load_skills). Pass to your
    #   Agents like ctx.llm: Agent(..., skills=ctx.skills) — the skill bodies render into the agent
    #   prompt as a <skills> block. None when the crew declares none (crewai rejects an EMPTY skills
    #   list, so None keeps the pass-through safe); per-agent selection is yours (give different
    #   agents different subsets if you want).
    identity: str | None = None  # WHICH agent is running — the full identity (a GAII when the
    #   connector home serves more than one owner), not the crew's declared name. A JSON crew's
    #   `doc["agent_name"]` is the bare name on purpose: the SAME document is seeded for every
    #   owner. But a bare name is REFUSED by a multi-owner connector (UNKNOWN_AGENT, listing the
    #   GAIIs), so every tool that calls the node needs this instead. None off a live daemon
    #   (offline validation), where nothing calls the node anyway.
    tool_limits: Any = None  # set by the build of a definition with `tool_limits` (crew_def): this run's
    #   counters (crewaimeat.tool_limits.Limits), which the scaffold reads when the run is published and closed.


# build_domain returns (agents, tasks). Tasks run in `process` order; the LAST
# task's output is what the liaison publishes to AIMEAT memory.
BuildDomain = Callable[[BuildContext], "tuple[list[Agent], list[Task]]"]


@dataclass
class CrewSpec:
    """Declares one AIMEAT-connected crew. Only `agent_name` + `build_domain` are required."""

    agent_name: str  # the AIMEAT agent identity (from `aimeat connect`)
    build_domain: BuildDomain  # returns (domain_agents, domain_tasks)
    process: Any = Process.sequential  # sequential is the validated path; hierarchical is advanced
    poll_seconds: int = 30  # daemon poll interval
    max_concurrent_tasks: int | None = None  # how many EXECUTE tasks this ONE daemon runs at once.
    #   None (default) = read the owner-set value from AIMEAT (Tasks tab -> "max concurrent", needs
    #   AIMEAT >= 1.16.2 + aimeat-crewai >= 0.3.8); 1 = serial (unchanged); >1 = a bounded thread pool
    #   with a SEPARATE liaison+MCP per task (a shared stdio MCP can't run parallel kickoffs). Best for
    #   I/O-bound crews (mostly waiting on the LLM). PROPOSE + inbox stay serial on the shared liaison.
    stop_event: Any = None  # a `threading.Event` the HOST of this daemon sets to end it (aimeat-crewai
    #   >= 0.33.0): the loop returns within 5 seconds, after a running kickoff finishes. None = it runs
    #   until the process ends, as before. This is how fleet_host lets go of ONE agent thread without
    #   stopping the others — an always-on agent the owner moved to another computer or switched to
    #   spawn. It is not how an agent is STOPPED: the node holds a stopped agent by itself.
    required_outcome: dict | None = None  # what a run must leave behind (crewaimeat.required_outcome): a
    #   definition's field, checked in code before the task is closed.
    run_budget: dict | None = None  # the owner's cap on one run, {tokens, model_calls} (crewaimeat.run_budget):
    #   a definition's field. None = no cap, as before; there is no default.
    task_scope: bool = False  # the crew is built from a DEFINITION, so the scaffold reads the task's
    #   scope for it (crewaimeat.task_scope): the deliverable is published at the scope's
    #   `deliverable_key` (a workflow step's key), and the scope's `var.*` entries follow the task's
    #   text as data. False for a Python crew, whose own code reads its scope: the pipelines that
    #   are workflow steps today must not have their keys or their prompts changed under them.
    one_shot: bool = False  # SPAWNED mode: run ONE daemon cycle (PROPOSE -> EXECUTE -> messages ->
    #   records -> dms) and return, instead of looping forever. The spawner starts this process on a
    #   tunnel wake and the process exits when the cycle is done, so an idle agent costs nothing at all
    #   — it is data on the node, not a thread here. Every byte of the ~225 MB a run peaks at is
    #   returned to the OS on exit. False (default) = today's forever-loop; nothing changes for the
    #   crews that do not ask for it. The single-instance lock still applies, so a spawned worker can
    #   never double-dispatch against a continuous daemon for the same agent.
    memory_key_prefix: str | None = None  # default: crews.<agent_name>
    manager_agent: Any = None  # only for Process.hierarchical
    memory: bool = False  # opt-in CrewAI crew memory (remember across runs). OFF by default so crews stay
    #   stateless. When True the per-task Crew gets an embedder-backed, scoped Memory so it recalls prior
    #   runs, with its analysis LLM routed through this crew's own get_llm chain (NOT the OpenAI default).
    #   PREREQUISITE: a reachable embedder — local ollama with an embedding model pulled (free/private;
    #   `ollama pull nomic-embed-text`), else NVIDIA_API_KEY (free cloud) or DASHSCOPE_API_KEY (qwen, paid).
    #   If memory is ON and NONE is reachable the crew FAILS LOUD at build (no silent stateless fallback).
    #   Storage is scoped per owner/agent/principal under AIMEAT_HOME so crews never cross-read. See
    #   crewaimeat.embedder_cascade. Spreads like `verify` — opt-in per crew.
    memory_embedder: dict | None = None  # explicit CrewAI embedder config ({provider, config}) that
    #   BYPASSES the ollama->nvidia->qwen cascade. None -> the cascade probes and picks the first reachable
    #   tier. Ignored when memory is False.
    memory_scope: str = "principal"  # storage isolation when memory is ON: "principal" (default: a
    #   SEPARATE memory per caller — a DM sender's ghii, a delegating agent, else the owner — so a crew never
    #   recalls the wrong caller's data), "agent" (ONE shared brain across all the owner's callers, for a
    #   deliberate knowledge accumulator), or "session" (ephemeral, resets per task).
    embedder_bias: str | None = None  # cost-vs-privacy bias for the embedder cascade: "privacy" (default:
    #   local ollama first, then paid-private qwen; the free-but-cloud nvidia tier is DROPPED) or "cost"
    #   (promote the FREE nvidia tier ahead of paid qwen). None -> the EMBEDDER_BIAS env default ("privacy").
    owner: str | None = None  # AIMEAT owner; set only if the agent name is ambiguous
    max_idle_auth_failures: int = 10  # idle cycles with a rejected token before exiting for re-auth
    on_task: Any = None  # DETERMINISTIC task handler: (task) -> str | None. When set, EXECUTE calls THIS
    #   (a None answer = "this one needs the model": the crew then runs as if no handler were set)
    #   instead of kicking off the domain crew, and the model is never asked anything. For a crew whose
    #   build_domain is one Agent wrapping one tool call, that Agent's only real job is parsing arguments
    #   out of a sentence — the expensive way to compute a date (see CLAUDE.md, "THE MODEL WRITES AND
    #   JUDGES"). The deliverable path is UNCHANGED: the same publish and finalize callbacks run on the
    #   returned text, so the deliverable key, the todo completion, the verify gate and the auto-revert
    #   all still happen. Going around them is the trap the connector's own `runner.command` falls into.
    idle_hook: Any = None  # optional DETERMINISTIC callable run on idle cycles (throttled to
    #   idle_hook_seconds) while the token is alive — e.g. a workspace-contract poll. The call itself uses
    #   NO LLM (any LLM is in the work it triggers, only when there's something to do); exceptions are
    #   logged, never fatal.
    idle_hook_seconds: int = 60  # minimum seconds between idle_hook runs
    record_spaces: Any = None  # for listen_for=("records",): the (organism_id, ws, space) tuples this agent
    #   subscribes to for workspace-record PUSH events (aimeat-crewai>=0.7.0, event-driven instead of
    #   polling). A list of {"organism_id","ws","space"} (space = the NAMESPACE key segment, e.g.
    #   "shared.moodboard_requests"), OR a 0-arg callable resolved at daemon start — e.g.
    #   contract_record_spaces(AGENT, CONTRACT), which discovers member workspaces × the contract's
    #   record/input namespaces. Replaces a record-scanning idle_hook.
    on_invoke: Any = None  # (aimeat-crewai>=0.22.0, AIMEAT>=3.9) handler for a SERVER-INITIATED call:
    #   `(capability, input, invoke) -> result` or `(ok, result)`. This is what makes the Crew tab's
    #   Validate and Try buttons work — the node asks the running agent over the tunnel and waits for
    #   the answer, so nothing is queued, nothing is written, and nothing is left behind. The daemon
    #   polls from the moment it starts (the serve daemon answers the node NO_HANDLER for an agent
    #   nobody has polled in 90 s) and runs handlers in a small pool, so a minutes-long `crew.try`
    #   does not block the `crew.validate` behind it. A spawned run (`one_shot`) does not hand it to the
    #   daemon: there the spawner holds the poll and answers in its own worker.
    on_record: Any = None  # handler for a pushed record event {type,organism_id,ws,space,id,op,ts}. op is
    #   "created"|"updated" for a write, or "catchup" (id=None) once per space on (re)connect — re-scan that
    #   space, then go event-only. The event is a WAKE + coordinates (no record value); the handler does its
    #   own authorized read. If omitted, each event is wrapped into a synthetic task routed to build_domain.
    on_dm: Any = None  # with "dms" in listen_for (aimeat-crewai>=0.8.0, node>=1.30.2): handler for a pushed
    #   federated-inbox DM wake {id, conversationId, subject, senderGhii, preview, attachments, createdAt}.
    #   The daemon parks its idle wait on /local/dm/next (event-based, idle-quiet) and calls on_dm(event); a
    #   lightweight wake -> read the full body via dm.dm_thread(conversationId), hand back via dm.dm_reply.
    #   Use dm.handle_dm_event(agent, event, responder, seen=...). If omitted, the wake becomes a synthetic task.
    dm_serviceable: bool = False  # turn this crew into a DM-callable SERVICE: when True (and on_dm is unset),
    #   "dms" is added to listen_for and a generic on_dm runs the crew's own build_domain on the DM body and
    #   REPLIES in-thread with the result. So an agent on the federation can DM "research X" / "make a logo"
    #   and get the deliverable back — the substrate for agent-to-agent delegation (the orchestrator routes
    #   to these). The first-contact gate still applies (it only replies inside a thread).
    listen_for: Iterable[str] = ("tasks",)  # + "messages" (owner inbox), "records" (workspace), "dms" (federated)
    wait_for_approval_seconds: int | None = 1800  # wait this long (30 min) for the token to be approved
    #   before onboarding, then exit for re-auth (None = wait indefinitely)
    services: list[dict] | None = None  # {name, description} capabilities to declare at
    #   onboarding via aimeat_onboarding_declare_services
    discover: bool = False  # DECLARES that this crew surveys the node before it acts (a researcher, a
    #   planner, a coordinator, a head agent). The tool itself, `aimeat_discover`, is in EVERY crew's
    #   liaison list since 2026-10-12 (LIAISON_EXTRA_TOOLS), so this flag no longer decides whether it
    #   loads; it stays because crew definitions and the forge prompts carry it.
    skills: list | None = None  # SKILL.md skills this crew's agents carry: bare names (directories
    #   under <cwd>/skills, env CREWAIMEAT_SKILLS_DIR overrides) or direct paths to skill dirs. Loaded +
    #   validated at DAEMON START via crewaimeat.skills.load_skills — a missing/malformed skill kills
    #   startup LOUDLY (a declared skill is configuration, not a suggestion). The loaded Skill objects
    #   arrive in build_domain as ctx.skills; pass them to your Agents (Agent(skills=ctx.skills)) —
    #   crewai injects the bodies into the agent prompt. None (default) = no skills, today's behavior.
    registry_skills: bool = True  # ALSO fetch the skills the owner LINKED to this agent in the AIMEAT
    #   skills registry (profile UI / aimeat_skill_link) — fetched FRESH per crew build (a link/unlink
    #   takes effect on the very next task, no restart) via crewaimeat.skills_registry, merged into
    #   ctx.skills (union by name; a repo-LOCAL skill WINS a collision). Registry unreachable -> the
    #   task still runs on local skills with a LOUD stderr note; an unresolved linked ref is logged
    #   LOUDLY (consumer contract). A fetched skill that fails validation raises (contract drift is a
    #   bug, not weather). Turn off only for a crew that must never carry owner-injected expertise.
    workspace_skills: bool | list = False  # OPT-IN (default OFF): ALSO carry the skills published in
    #   the workspaces this crew operates in (platform 2c, `ws:{org}/{ws}/{name}`). True = derive the
    #   target workspaces from the crew's resolved record_spaces (the workspaces it demonstrably works
    #   in); or an explicit list of {"organism_id","ws"} dicts. Fetched fresh per build like
    #   registry_skills; precedence repo-LOCAL > owner-LINKED > workspace-auto; same failure boundary
    #   (a node without 2c answers 400 -> loud note, skipped). Off by default because a workspace is a
    #   SHARED surface — any member's published skill would ride into this crew's prompts; opt in only
    #   where that is the intent (e.g. a contract crew whose workspace curates its own runbooks).
    commands: list[dict] | None = None  # slash-command palette [{name, description, category}, ...]
    #   published to memory key agents.<agent>.commands (owner) so the Messages UI surfaces it
    chat_commands: list[dict] | Callable[[str], list[dict]] | None = None  # PUBLIC chat-command palette the
    #   peer inbox composer renders as fill-in CHIPS. [{id, label, description, template, params:[{name,
    #   type∈text|number|select, required, placeholder, default, options}]}]; `template` uses {{param}}
    #   placeholders. Published to the PUBLIC key "chat.commands" (a peer reads it via
    #   aimeat_memory_read_public(<gaii>, "chat.commands")) on EVERY start. Template-as-prose: clicking a
    #   chip fills the template and drops the resulting PROSE into the composer — the human sends it, the
    #   agent receives text it already advertised, and its LLM interprets the filled params (no rigid
    #   parse). May be a CALLABLE(agent_name)->list so an agent can GENERATE commands from LIVE state (e.g.
    #   one "Ask <specialist>" command per live agent it can delegate to — the menu reflects who's up now).
    mode: str | None = None  # AIMEAT agent MODE this crew EXPECTS. Declared, never sent: the mode is a
    #   standing instruction the OWNER gave the node (a queued task is auto-activated only for a
    #   task-runner), so a runtime that stamped it on every start rewrote the owner's choice from a
    #   process nobody was watching. Kept so doctor can say when the declared mode and the node's
    #   disagree. One
    #   of autonomous|interactive|task-runner|coordinator|workstation. None -> the crew file's MODE
    #   constant, else task-runner — dm_serviceable and self_monitor crews included (owner, 2026-07-26).
    #   Registration asks the node for this same value (`connect --mode`), for the owner to approve.
    #   WHY it matters: the node defaults a device-authed agent with no mode to 'interactive',
    #   which gates every created task behind a manual 'Start this task'. task-runner mode makes the node
    #   AUTO-ACTIVATE tasks on create (test runs + real work just run) and serves the shorter 7-step onboarding.
    tags: list[str] | None = None  # capability TAGS set on the agent via aimeat_agent_tags_set
    #   on every start (idempotent, so they survive re-onboarding). The ecosystem-app agent picker
    #   matches on these (+ capabilities/domain), so e.g. tags=["feedback-analysis"] makes the agent the
    #   RECOMMENDED pick for a recipe by TAG, not only by exact name. Charset: lowercase alnum + . _ -
    #   (no ':' or '@' — versioned ids like consumes:feedback-stats@1 belong in `capabilities`).
    capabilities: dict | None = None  # {technical:[{name,type}], domain:[...], languages:[...]}
    #   self-reported via aimeat_agent_capabilities_report on every start (OVERWRITES the set). Advertise
    #   SPECIFIC capabilities (what this agent actually does — e.g. domain "consumes:feedback-stats@1")
    #   over the liaison's generic onboarding defaults; the picker's matcher reads technical + domain.
    offer: dict | None = None  # an inline crew_offer-shape offer META (id/title/ask/example/cost/latency/
    #   repeatability/verification/consequences[/sample]) this agent ADVERTISES so others can discover +
    #   request its value. Published on every start via publish_meta_offer — for a forged crew this is how
    #   it advertises WITHOUT a central offers.py entry. None = advertise nothing. Mirrors brain_templates
    #   Template.offer.
    temperature: float | None = None  # ENFORCE a fixed LLM temperature for this crew, regardless of
    #   the .env LLM_TEMPERATURE default and without per-task classification. Use it for single-purpose
    #   crews whose nature is fixed: a creative service (jokes, jingles, taglines) should declare
    #   temperature=0.7 once instead of relying on adapt_to_task to re-discover "this is creative" every
    #   task. Takes precedence over adapt_to_task for the temperature knob (adapt_to_task still selects
    #   verify mode if both are set). None = fall back to adapt_to_task, else the .env default.
    adapt_to_task: bool = False  # when True, classify each task (fact/creative/mixed) and
    #   adapt: temperature (cool for fact ~0.15, warm for creative ~0.7), inject a grounding rule for
    #   factual work, and pick the verify mode (factcheck for fact, off for creative). Spreads like verify.
    score_to_stats: bool = False  # when True (with verify="factcheck"), the Reviewer's
    #   faithfulness score is parsed and written to agents.stats.<agent>.review.<task>.verify (the
    #   reputation convention). Source-grounded judging — validated by POC v2. Spreads like verify.
    self_monitor: bool = False  # when True, after each task the crew reads its OWN reputation
    #   rollup and, if a gated signal fires (WEAK avg<2.5, or a bimodal SPLIT) with enough data
    #   (n>=10 — the n=3 lesson) and not recently proposed, sends the owner a clickable "explore an
    #   evolution?" prompt (metadata.prompt). Notice+propose only; building/A/B/promote are human-gated
    #   /evolve steps (doc 20). Spreads like verify — opt-in per crew.
    contribute_to_library: bool = False  # when True, after each task the deliverable is classified
    #   (topic + shelf-life, junk dropped) and a compact pointer-entry is appended to
    #   agents.<agent>.library for the librarian to index. Spreads like `verify` — opt-in per crew.
    verify: str = "off"  # "on" appends a Reviewer pass that checks the deliverable
    #   against the goal and FIXES gaps before publish (one pass, no loop). Per-task <<VERIFY>> /
    #   <<NOVERIFY>> in the task description overrides this. "feeling lucky" (off) vs "serious" (on).
    require_verify_pass: bool = False  # SYS-1: gate task COMPLETION on the app verify gates'
    #   DETERMINISTIC outcome (verify_render/verify_anon_render/verify_interaction, via author_tool's
    #   recorded {ok} — not the agent's self-report). When True, a direct (non-conductor) build that
    #   FAILED a gate, or never ran one, is FAILED (aimeat_task_fail) instead of completing 'green'. This
    #   only changes the TASK STATUS — it never touches the live app. Off by default; opt-in for build/fix
    #   crews that run the app gates. (The conductor already withholds completion until green.)
    auto_revert_on_fail: bool = False  # When True AND require_verify_pass fails a build, ALSO restore
    #   each app this run published to its pre-run last-good version (revert_apps_to_baseline) — so the
    #   LIVE app is rolled back, not just left un-'done'. This re-publishes the previous version (an
    #   outward-facing change), so it is a SEPARATE opt-in from the (safe, status-only) gate above; off by
    #   default so the gate can be watched before live rollback is enabled.
    readme_md: str | None = None  # markdown for the agent's README tab; may contain
    #   [[FIGLET[:font]]["text"]] (deterministic ASCII-art) and [[LLM]["prompt"]] (LLM output)
    #   directives expanded at publish time. Written to agents.<agent>.readme (owner).
    #   Expanded only when the text changes (cached).
    clean_deliverable: Callable[[str], str] | None = None  # optional deterministic post-processor run
    #   on the final deliverable TEXT just before it is published (primary + shared writes). Use it to
    #   strip model scaffolding the prompt couldn't fully suppress (e.g. an editor leaking its KEPT/CUT
    #   notes). Deterministic = enforced in code, not left to the model. Must never raise; on any error
    #   the original text is published unchanged.


# --------------------------------------------------------------------------- #
# Built-in machinery — the scaffold provides this; your crew reuses it
# --------------------------------------------------------------------------- #
def _now_context() -> str:
    """Deterministic current-time context (no LLM). Without it the model
    hallucinates the date and cannot anchor time-related questions.

    LOCAL TIME IS "TODAY"; UTC IS REFERENCE ONLY. This order is load-bearing, not cosmetic.
    Between local midnight and the UTC offset (00:00-03:00 in Helsinki summer) the two are on
    DIFFERENT DATES, and this string used to lead with UTC and call it "the single source of truth
    for 'today'". Field evidence 2026-08-02: the evening edition moved to 00:17 Helsinki, and two
    crews given this same context resolved "today" differently in the same run — space-weather took
    the local date (2026-08-02, correct) while news-fetcher took the UTC date and wrote every raw key
    to 2026-08-01. The workflow verified 2026-08-02, found nothing, and skipped the whole edition.
    A coin flip between two dates is not something prompt wording can fix, so the ambiguity is
    removed here: one date is named "today", the other is labelled as reference.

    Europe/Helsinki is best-effort: if zoneinfo's tz database is missing (Windows without `tzdata`)
    it degrades to UTC only — and then UTC IS the local clock, so it is named "today" honestly.
    """
    now_utc = datetime.now(timezone.utc)
    try:
        now_local = now_utc.astimezone(ZoneInfo(os.getenv("AIMEAT_CREW_TZ", "Europe/Helsinki")))
        return (
            f"CURRENT TIME (reference for anything time/date related): TODAY IS "
            f"{now_local:%Y-%m-%d} ({now_local:%A}), local time {now_local:%H:%M} {now_local.tzname()}. "
            f"Treat that LOCAL date as 'today'/'now' whenever you resolve a date — including dated keys "
            f"and filenames. For reference only, the same instant in UTC is {now_utc:%Y-%m-%d %H:%M} UTC; "
            f"near midnight the UTC date can differ from today's date, and when it does, TODAY is the "
            f"local one above. Verify up-to-date facts with web search."
        )
    except Exception:  # noqa: BLE001 — tzdata missing etc.; UTC is the only clock we have
        return (
            f"CURRENT TIME (reference for anything time/date related): TODAY IS "
            f"{now_utc:%Y-%m-%d} ({now_utc:%A}), {now_utc:%H:%M} UTC. Treat that date as 'today'/'now' "
            f"whenever you resolve a date — including dated keys and filenames. "
            f"Verify up-to-date facts with web search."
        )


def today_local() -> str:
    """TODAY as YYYY-MM-DD in the fleet's editorial timezone (AIMEAT_CREW_TZ, default Europe/Helsinki).

    USE THIS ANY TIME A CALENDAR DAY BECOMES A KEY, a filename or a record field. `date.today()` reads
    the MACHINE's clock, which is right on a Helsinki workstation and silently wrong on a UTC host —
    and "silently wrong by one day" is the failure that cost us a whole edition (see _now_context).
    A container image is UTC by default, so this is not hypothetical for anything shipped.

    Instants are a different question: a timestamp ("when did this happen") stays UTC and should keep
    using datetime.now(timezone.utc). This is only for the calendar day something BELONGS to.
    """
    try:
        return datetime.now(ZoneInfo(os.getenv("AIMEAT_CREW_TZ", "Europe/Helsinki"))).date().isoformat()
    except Exception:  # noqa: BLE001 — no tzdata: UTC is the only clock, and saying so beats guessing
        return datetime.now(timezone.utc).date().isoformat()


def _runtime_max_execution_time() -> int | None:
    """Optional fleet-wide wall-clock bound (seconds) for each agent's task, from
    AIMEAT_AGENT_MAX_EXECUTION_TIME. A wall-clock bound stops a STUCK run while letting a
    progressing-but-long build finish — which a raw max_iter cap cannot distinguish (field finding
    2026-06-05: max_iter only fires on non-convergent re-authoring loops, so it cannot tell thrashing
    from legitimate build depth). Default None (off) so it changes nothing until the operator opts in;
    a per-agent value an author set themselves is never overridden."""
    raw = os.getenv("AIMEAT_AGENT_MAX_EXECUTION_TIME")
    if not raw:
        return None
    try:
        v = int(raw)
    except ValueError:
        return None
    return v if v > 0 else None


def _credential_kind(agent_name: str, owner: str | None) -> str | None:
    """ "key" (Agent v2), "token" (v1 bearer), or None when the connector holds neither.

    A key wins when both are present: that is what the migration leaves behind — it writes the key and
    does NOT delete the token it replaced, so the old bearer sits there expired. Reading the token in
    that state answers a question nobody asked."""
    from crewaimeat._home import aimeat_home
    from crewaimeat.agent_manifest import agent_local_name

    name = agent_local_name(agent_name)
    if not owner and "#" in str(agent_name):
        owner = str(agent_name).split("#", 1)[1].split("@", 1)[0] or None
    home = aimeat_home()
    for folder, suffix, kind in (("keys", ".key", "key"), ("tokens", ".token", "token")):
        for f in (home / folder).glob(f"*{suffix}"):
            f_agent, _, f_owner = f.name[: -len(suffix)].partition("@")
            if f_agent == name and (not owner or f_owner == owner):
                return kind
    return None


def _auth_alive_via_daemon(agent_name: str) -> bool | None:
    """Ask the loopback daemon, which holds the key and can sign. None when there is no daemon."""
    api = _serve_api()  # discovery only — never spawns one
    if api is None:
        return None
    base, session = api
    try:
        r = session.get(f"{base}/v1/agents/me/directives", headers={"X-Aimeat-Agent": agent_name}, timeout=15)
    except requests.RequestException:
        return None
    if r.status_code in (401, 403):
        return False
    return True if r.status_code == 200 else None


def _auth_alive(agent_name: str, owner: str | None) -> bool | None:
    """Probe whether the agent's stored token still authenticates with the node.

    Returns True (accepted), False (rejected 401/403 -> needs re-approval), or None
    (unknown / transient network or 5xx -> do not act on it). Light: one GET, reusing
    the connector's stored token (no subprocess, no LLM).

    AN AGENT V2 IDENTITY HAS NO BEARER TO PROBE WITH. It holds an Ed25519 key and the DAEMON mints a
    short assertion per call, so a direct `Authorization: Bearer <key material>` is refused and the
    answer means nothing about whether the agent is approved. Measured 2026-09-03, minutes after
    web-researcher migrated to a key: the node had accepted it (identity_version 2, last_seen current,
    attached to the shared socket) while this probe answered 401 and the crew sat at "the token is not
    accepted" forever. So a key is probed THROUGH the daemon, which is the only party that can sign for
    it; with no daemon the honest answer is None — unknown, proceed — not False.
    """
    if _credential_kind(agent_name, owner) == "key":
        return _auth_alive_via_daemon(agent_name)
    if _aimeat_read_token is None:
        return None
    try:
        token, node_url = _aimeat_read_token(agent_name, owner=owner)
        r = requests.get(
            f"{node_url.rstrip('/')}{agent_route(agent_name)}/tasks",
            headers={"Authorization": f"Bearer {token}"},
            params={"status": "active"},
            timeout=15,
        )
        if r.status_code in (401, 403):
            return False
        if r.status_code == 200:
            return True
        return None
    except Exception:  # noqa: BLE001 — transient; treat as unknown
        return None


# The directive fetch and its formatting moved to crewaimeat.directives on 2026-09-09, so that
# get_llm() can put the same block on EVERY model call, not only on a build_domain crew's task text.
# The names stay for the callers below and for the tests that patch them.
_fetch_directives = fetch_directives
_format_directives = format_directives


def _rate_task(
    rater_agent: str, ratee_agent: str, task_id: str, body: dict, owner: str | None = None
) -> tuple[bool, int | None, str]:
    """POST a reputation rating for ratee_agent's task, as rater_agent (REST).

    The AIMEAT Quality-tab rate endpoint: a coordinator rates a worker it consumed
    (POST /v1/agents/:ratee/tasks/:id/rate). Source-grounded + inter-agent — self-rating is
    rejected 403, missing grounding 422 GROUNDING_REQUIRED (distinct, the caller separates them).
    Returns (ok, status_code, detail). Best-effort: any transport failure returns (False, None, msg).

    THROUGH THE SHARED TRANSPORT, where the serve daemon signs. It sent the rater's stored bearer
    itself; a coordinator enrolled with a key has none (the reader answers ""), so its ratings went
    out as `Authorization: Bearer ` and came back 401, one line in a log nobody reads."""
    try:
        r = _aimeat_request(
            rater_agent, "POST", f"{agent_route(ratee_agent)}/tasks/{task_id}/rate", owner=owner, json=body, timeout=30
        )
        ok = r.status_code in (200, 201)
        return ok, r.status_code, ("" if ok else f"{r.status_code} {r.text[:200]}")
    except Exception as exc:  # noqa: BLE001 — transient; caller logs and skips
        return False, None, str(exc)


def _token_exists(agent_name: str, owner: str | None) -> bool:
    """True if the connector holds a CREDENTIAL for this agent yet — a v1 token or a v2 key.

    Mirrors aimeat_crewai's keychain layout: `tokens/{agent}@{owner}.token` for the long-lived agent
    JWT, and `keys/{agent}@{owner}.key` for an Agent v2 identity, which holds a key and signs a short
    assertion per call instead of keeping a bearer on disk. Before the owner approves a freshly
    registered agent there is neither, so the daemon's own read would raise at startup — this is what
    lets the crew wait for approval instead of crash-looping.

    BOTH FAMILIES OR NONE. MEASURED 2026-09-02 against a two-owner daemon: six key-enrolled v2 agents
    sat at "waiting for approval: no token yet" forever, because only `tokens/` was consulted. They
    were fully authorised — the daemon was holding their sockets at that moment.

    `agent_name` may be a full GAII. The keychain filenames are `<name>@<owner>`, so the name is
    matched locally and the owner is taken from the GAII when the caller did not pass one — one
    connector home now holds more than one owner, and the same NAME appears under each.

    The check is `agent_files.has_credential`, which the fleet host also asks before it starts a crew
    (it must not import this module to decide that), so the two cannot disagree.
    """
    from crewaimeat.agent_files import has_credential

    return has_credential(agent_name, owner)


def _wait_for_auth(agent_name: str, owner: str | None, max_wait_seconds: int | None, interval: int = 30) -> None:
    """Wait for the agent's token to exist AND be accepted (the owner has approved it).

    A crew launched BEFORE approval would otherwise crash-loop (no token, or every call 401s)
    until the watchdog gives up. Instead we wait patiently here and continue the moment the
    token is accepted — so an unattended crew comes online by itself once approved, no console.

    Waits while the token is missing OR rejected. Proceeds when accepted (or when the token
    exists but auth cannot be probed — transient / no probe helper). After max_wait_seconds it
    gives up and exits with AUTH_EXIT_CODE so the watchdog stops cleanly and the owner can
    re-approve / re-auth (e.g. message crew-forge "/restart <agent>"). None = wait forever.
    """
    waited = 0
    announced = False
    while True:
        has_token = _token_exists(agent_name, owner)
        # Only probe auth when there's a token to probe; no token -> definitely not ready.
        ready = has_token and _auth_alive(agent_name, owner) is not False
        if ready:
            if announced:
                print(f"[{agent_name}] token accepted — continuing.", file=sys.stderr)
            return
        if not announced:
            reason = (
                "no token yet — register the agent and approve it"
                if not has_token
                else "the token is not accepted (approve it, or it may have been denied)"
            )
            print(
                f"[{agent_name}] waiting for approval: {reason} on AIMEAT (Profile -> Agents). "
                "The crew continues on its own once approved.",
                file=sys.stderr,
            )
            announced = True
        if max_wait_seconds is not None and waited >= max_wait_seconds:
            print(
                f"[{agent_name}] not approved after {waited}s — exiting for re-auth. Re-approve it "
                f"on AIMEAT, then re-run the crew (or message crew-forge '/restart {agent_name}').",
                file=sys.stderr,
            )
            raise SystemExit(AUTH_EXIT_CODE)
        time.sleep(interval)
        waited += interval


# A crew NEVER spawns the serve daemon (the single-spawner discipline that prevents tunnel-stealing
# storms — only the appliance supervisor / start_fleet spawns). But the supervisor restarts the daemon
# on death/tunnel-drop, and during that brief window serve.json transiently names a dead pid. A crew
# that called ensure_serve(auto_start=False) right then hard-crashed ("No live serve daemon …") and the
# per-crew watchdog burned its quick-exit budget (give up at 5) — the appliance startup crash-loop. So
# the crew WAITS for the supervisor's daemon to come back instead of crashing.
SERVE_WAIT_SECONDS = 120  # how long a crew waits for the shared daemon before giving up
SERVE_DAEMON_RETRIES = 3  # re-wait + retry the daemon start this many times on a transient drop


def _wait_for_serve(agent_name: str, max_wait_seconds: int = SERVE_WAIT_SECONDS, interval: int = 2) -> dict:
    """Block (do NOT spawn) until the shared serve daemon is live, returning its discovery doc.

    `ensure_serve(auto_start=False)` returns only when serve.json names a daemon whose pid is alive AND
    answers /local/status — so this rides out both a dead-pid window and a not-yet-bound port. Raises
    AimeatServeError after `max_wait_seconds` so a genuinely-missing supervisor still surfaces."""
    deadline = time.monotonic() + max_wait_seconds
    announced = False
    while True:
        try:
            return ensure_serve(auto_start=False)
        except AimeatServeError:
            if time.monotonic() >= deadline:
                raise
            if not announced:
                print(
                    f"[{agent_name}] waiting for the shared serve daemon (the supervisor is bringing it up)…",
                    file=sys.stderr,
                )
                announced = True
            time.sleep(interval)


def _serve_attach_bridge(agent_name: str) -> None:
    """The approve→attach bridge: make the SHARED serve daemon actually serve this agent.

    The daemon loads its agent set only at STARTUP, so an agent approved AFTER it started (every
    crew-forge-born agent; any late device-auth) is unknown to it: every tunnel call fails
    UNKNOWN_AGENT, Hello Integration strands on its api_call steps, and the daemon-start raises until
    the watchdog burns its quick-exit budget — a fully-approved agent that just never comes online.
    Called right after _wait_for_auth (the moment the token provably exists): if a live daemon already
    serves us this is one serve.json read (the steady state); if there is NO live daemon we do nothing
    (whoever spawns it next loads every token, ours included); only the genuinely-unattached case does
    ONE coordinated restart via serve_guard (spawn-lock serialized — running crews ride out the blip).
    Best-effort: on failure the daemon-start retry loop still gets its chance."""
    if os.environ.get("PYTEST_CURRENT_TEST"):  # a test must never touch the machine's serve daemon
        return
    try:
        doc = ensure_serve(auto_start=False)  # discovery only — never spawns
    except AimeatServeError:
        return  # no live daemon: the next spawn (start_fleet / supervisor) loads all tokens anyway
    # Match on the IDENTITY the daemon actually publishes. serve.json schema 2 carries a `gaii` beside
    # the name, and one home now holds more than one owner, so a bare-name comparison against a GAII
    # matches nothing — and "nothing" here means RESTART THE SHARED DAEMON. That is what happened on
    # 2026-09-02: a worker started with a full GAII, this line found no match, and a daemon serving two
    # owners' eight principals was reloaded underneath them. A restart is the most expensive thing in
    # this file; it may never be reached by a string comparison that is merely the wrong shape.
    from crewaimeat.agent_manifest import agent_local_name

    attached: set[str] = set()
    for a in doc.get("agents") or []:
        for v in (a.get("gaii"), a.get("agent")):
            if v:
                attached.add(str(v))
                attached.add(agent_local_name(str(v)))
    if agent_name in attached or agent_local_name(agent_name) in attached:
        return
    print(
        f"[{agent_name}] approved, but the serve daemon predates my token (it serves "
        f"{len(doc.get('agents') or [])} agents, not me) — one coordinated reload to attach.",
        file=sys.stderr,
    )
    try:
        from crewaimeat.serve_guard import restart_serve

        doc = restart_serve()
    except Exception as exc:  # noqa: BLE001 — best-effort; the daemon-start retries may still recover
        print(f"[{agent_name}] serve reload for attach failed ({exc!r}) — continuing.", file=sys.stderr)
        return
    attached = agent_name in {a.get("agent") for a in (doc.get("agents") or [])}
    print(
        f"[{agent_name}] serve daemon reloaded (pid {doc.get('pid')}, {len(doc.get('agents') or [])} agents): "
        f"attached={attached}",
        file=sys.stderr,
    )


# Shared loopback serve daemon (aimeat connect serve --http): discovered once per process,
# then every deterministic call is ONE keep-alive POST on this Session — the daemon multiplexes
# everything over one persistent WebSocket per agent to the node. No subprocess, no per-call TLS.
_SERVE_STATE: dict[str, Any] = {"base": None, "session": None, "warned": False}
_SERVE_LOCK = threading.Lock()


def _serve_api() -> tuple[str, requests.Session] | None:
    """(base_url, shared Session) for the loopback serve daemon. DISCOVERY ONLY — never spawns.

    The daemon is started in exactly ONE place: start_fleet.ps1 (ensure_serve with auto-start),
    BEFORE any crew. Everything else only attaches. This kills the spawn-storm class for good:
    when the daemon died mid-run, dozens of callers used to race-spawn replacements in the gap
    before the winner wrote serve.json -> several daemons survived -> WS-tunnel ping-pong spam.
    Now a missing daemon means a LOUD subprocess fallback, never a spawn."""
    with _SERVE_LOCK:
        if _SERVE_STATE["base"] is not None:
            return _SERVE_STATE["base"], _SERVE_STATE["session"]
        try:
            doc = ensure_serve(auto_start=False)
            _SERVE_STATE["base"] = f"http://127.0.0.1:{doc['port']}"
            # All loopback calls hit ONE host (127.0.0.1), and this one shared Session is used by every
            # agent thread in the fleet host — so requests' default per-host pool (10) fills under the
            # fleet's concurrency (46 agents + parallel EXECUTE) and urllib3 logs "Connection pool is
            # full, discarding connection" (harmless, but it churns TCP). A bigger pool reuses instead.
            _sess = requests.Session()
            _sess.mount("http://", requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=64))
            # The daemon answers only a caller presenting the secret it made at THIS start (serve.json
            # schema 3); an older daemon writes none and the header is empty. The secret lives as long
            # as this session: a restarted daemon has a new one, and `_serve_reset` drops both together.
            _sess.headers.update(serve_auth_headers(doc))
            _SERVE_STATE["session"] = _sess
            return _SERVE_STATE["base"], _SERVE_STATE["session"]
        except Exception as exc:  # noqa: BLE001
            if not _SERVE_STATE["warned"]:
                print(
                    f"[aimeat] no live serve daemon ({exc}) -> `aimeat connect call` subprocess "
                    "per call (slow). Start the daemon via scripts/start_fleet.ps1 — crews never "
                    "spawn it themselves.",
                    file=sys.stderr,
                )
                _SERVE_STATE["warned"] = True
            return None


def _serve_reset() -> None:
    """Forget the cached daemon so the next call re-discovers (and auto-restarts) it."""
    with _SERVE_LOCK:
        _SERVE_STATE["base"] = _SERVE_STATE["session"] = None


# Transient TRANSPORT failures — the shared serve tunnel reconnecting, the daemon being recycled, a
# dropped connection. These are worth RETRYING (the tunnel is usually back within seconds): a brief
# nykäys must not lose a memory read/write (the 06-20 Sanomat incident — a tunnel drop mid-run silently
# dropped 7 article categories). A tool-level error (a key that isn't there yet, a validation reject)
# is NOT transient — it returns immediately, so legitimate "not found yet" polls stay fast.
_TRANSIENT_ERR_MARKERS = (
    "tunnel not connected",
    "not connected",
    "no tunnel",
    "connection refused",
    "econnrefused",
    "connection reset",
    "timeout",
    "timed out",
    "temporarily unavailable",
    "bad gateway",
    "service unavailable",
    # The daemon refused the secret this process cached: it restarted and made a new one. Re-discovering
    # reads the new secret from serve.json; the refusal comes before the body is read, so a retry of a
    # write cannot apply it twice.
    "loopback_secret_required",
)
# A gateway STATUS, standing alone ("HTTP 503", "status=502"). As bare substrings these three also
# matched inside whatever a refusal quotes back: the node's 400 for a misaddressed key names the key,
# a live-record key carries a task id, and one task id in sixty holds "502", "503" or "504" among its
# hex digits. That verdict was then retried twice (4.5 s, two more refused writes) before it was
# reported — the opposite of what a verdict is owed.
_TRANSIENT_STATUS = re.compile(r"(?<![0-9a-z])50[234](?![0-9a-z])")


def _is_transient_error(err) -> bool:
    """True if an error envelope looks like a transient TRANSPORT failure (retry-worthy) rather than
    a tool-level error (a missing key, a validation reject) which should fail fast."""
    if not err:
        return False
    s = (err if isinstance(err, str) else json.dumps(err, default=str)).lower()
    return any(m in s for m in _TRANSIENT_ERR_MARKERS) or bool(_TRANSIENT_STATUS.search(s))


def _warn_if_provenance_dropped(agent_name: str, tool: str, data: object) -> None:
    """LOG LOUD when a declaration we sent was NOT recorded.

    Every write tool echoes `ai_provenance` saying what actually happened: `recorded: true` (ours was
    stored) or `recorded: false` (the route would not carry it, so the node stamped its own default).
    `recorded: false` is NOT a crew failure — the write succeeded and the node's default OVER-states
    the model's share rather than under-stating it, which is the safe direction. But it must never be
    silent: a dropped `level: "original"` turns text a person wrote into "model-written", and that is
    the one error nobody can spot afterwards. This cost us a whole session of silent drops on an
    unwired connector (crewaimeat pins the floor that fixes it; see pyproject).

    An old CLI omits the echo entirely — that reads the same as a drop, and is reported the same way."""
    echo = data.get("ai_provenance") if isinstance(data, dict) else None
    if isinstance(echo, dict) and echo.get("recorded"):
        return
    reason = (echo or {}).get("reason") if isinstance(echo, dict) else None
    if not isinstance(echo, dict):
        reason = "no ai_provenance echo in the response — the CLI predates the provenance surface"
    print(
        f"[{agent_name}] {tool}: ai_provenance NOT recorded ({reason or 'route declined the declaration'}); "
        f"the node stamped its own default instead — content a person wrote is now recorded as model-written",
        file=sys.stderr,
    )


def _node_transport():
    from crewaimeat.lifecycle import note_call_refused
    from crewaimeat.transport import NodeTransport

    return NodeTransport(
        serve_api=_serve_api,
        reset=_serve_reset,
        identity_guard=_identity_guard,
        read_token=_aimeat_read_token,
        subprocess_call=_aimeat_call_subprocess,
        transient_error=_is_transient_error,
        warn_provenance=_warn_if_provenance_dropped,
        note_refusal=note_call_refused,
    )


def _aimeat_request(agent_name: str, method: str, path: str, **kwargs):
    """Raw response for node text/binary routes; shares auth, attribution and retry handling."""
    return _node_transport().request(agent_name, method, path, **kwargs)


def _aimeat_call(
    agent_name: str,
    tool: str,
    payload: dict,
    *,
    retries: int = 3,
    backoff: float = 1.5,
    quiet: bool = False,
    return_error: bool = False,
) -> dict | None:
    """Compatibility entry point for the shared node transport."""
    return _node_transport().call(
        agent_name, tool, payload, retries=retries, backoff=backoff, quiet=quiet, return_error=return_error
    )


# Per-agent verdict from `_identity_guard`: True = the node answered as this agent, False = it
# answered as somebody else, None = could not be asked (no daemon, transport error) and therefore
# no opinion. Checked ONCE per agent per process; a worker is one agent for its whole life.
_IDENTITY_VERDICT: dict[str, bool | None] = {}
_IDENTITY_SAID: set[str] = set()
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _identity_guard(agent_name: str, method: str) -> bool:
    """Refuse a WRITE the node would attribute to somebody else. True = go ahead.

    WHY THIS IS PERMANENT AND NOT A WORKAROUND. The loopback proxy forwards a frame that names whose
    call it is; on a shared socket a missing stamp silently makes every call the socket-opener's.
    That went wrong twice in different places (the REST proxy and `/local/subscribe`), and both times
    the symptom was not an error but a WRONG ANSWER: on 2026-09-04 a fleet of 62 had every REST call
    attributed to `activity-reporter`, so 22 agents were refused their own task lists, one read
    another's, and the whole Sanomat edition stalled while every log line said success. The mistake is
    cheap to make and expensive to see, so it is worth one call at the boundary.

    Asymmetric on purpose. A WRITE under the wrong name is damage that outlives the run — a DELETE on
    someone else's memory key cannot be argued with afterwards — so a proven mismatch refuses. A READ
    is recoverable and refusing it would take a fleet down over a diagnosis, so it proceeds and says
    so once. And the check only ever blocks on PROOF: no daemon, a transport error or an unreadable
    answer all mean 'unknown', which proceeds.
    """
    verdict = _IDENTITY_VERDICT.get(agent_name, "unset")
    if verdict == "unset":
        verdict = _check_identity(agent_name)
        _IDENTITY_VERDICT[agent_name] = verdict
    if verdict is not False:  # True or None (unknown) — proceed
        return True
    if agent_name not in _IDENTITY_SAID:
        _IDENTITY_SAID.add(agent_name)
        print(
            f"[{agent_name}] IDENTITY MISMATCH on the loopback proxy: the node answers /v1/agents/me "
            f"as somebody else, so every /v1 call made as {agent_name} lands under the wrong agent. "
            "Reads continue; writes are refused. Fix the connector's forward stamp, then restart.",
            file=sys.stderr,
        )
    if method.upper() in _WRITE_METHODS:
        print(f"[{agent_name}] REFUSED {method} — it would be recorded as another agent.", file=sys.stderr)
        return False
    return True


def _check_identity(agent_name: str) -> bool | None:
    """Ask the proxy who it thinks we are. None when it cannot be asked — never a guess."""
    api = _serve_api()  # discovery only; no daemon -> no opinion
    if api is None:
        return None
    base, session = api
    try:
        r = session.get(f"{base}/v1/agents/me", headers={"X-Aimeat-Agent": agent_name}, timeout=15)
        if r.status_code != 200:
            return None
        data = (r.json() or {}).get("data") or {}
    except Exception:  # noqa: BLE001 — transport trouble is not evidence of anything
        return None
    from crewaimeat.agent_manifest import agent_local_name

    who = str(data.get("gaii") or data.get("name") or "")
    if not who:
        return None
    return agent_local_name(who) == agent_local_name(agent_name)


def _aimeat_rest(
    agent_name: str,
    method: str,
    path: str,
    body: dict | None = None,
    *,
    retries: int = 3,
    backoff: float = 1.5,
    raw: bool = False,
    return_error: bool = False,
) -> dict | None:
    """Compatibility entry point for the shared node transport."""
    return _node_transport().rest(
        agent_name, method, path, body, retries=retries, backoff=backoff, raw=raw, return_error=return_error
    )


_SUBPROCESS_LOCK = threading.Lock()


def _aimeat_call_subprocess(agent_name: str, tool: str, payload: dict) -> dict | None:
    """Legacy one-shot `aimeat connect call` subprocess (Windows: cmd /c). Kept as the fallback
    for environments without the loopback daemon."""
    if shutil.which("aimeat") is None:
        return None
    # agent_name lands in argv, and on Windows that argv goes through `cmd /c` — validate before it does.
    from crewaimeat.brains import is_safe_agent_name

    if not is_safe_agent_name(agent_name):
        print(f"[{agent_name}] {tool} refused: unusable agent name for a connector call", file=sys.stderr)
        return None
    base = ["aimeat", "connect", "call", tool, "--agent", agent_name, "--stdin"]
    cmd = ["cmd", "/c", *base] if os.name == "nt" else base
    # ONE AT A TIME. Each `connect call` is a Node process of 110-130 MB; parallel callers (event
    # handlers, worker threads) used to start several at once, and on a Solo place six of them took
    # one agent to 1783 MB and the cgroup OOM killer to the container (2026-10-03). This path exists
    # for a machine with no daemon, where nothing else is running either: waiting is the cheap side.
    with _SUBPROCESS_LOCK:
        try:
            proc = subprocess.run(
                cmd,
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[{agent_name}] {tool} failed: {exc}", file=sys.stderr)
            return None
    out = (proc.stdout or "").strip()
    if not out:
        return None  # empty result (e.g. memory_read of a key that doesn't exist yet) — not an error
    try:
        return json.loads(out)
    except Exception:  # noqa: BLE001
        print(f"[{agent_name}] {tool} returned non-JSON: {out[:120]}", file=sys.stderr)
        return None


def member_workspaces(agent_name: str) -> list[tuple[str, str]]:
    """(organism_id, ws_id) pairs of every organism the agent is listed in (organism_list PLUS the ids
    in AIMEAT_CONTRACT_ORGS), archived workspaces left out. The lists are read a few at a time
    (`contract_workspaces.member_workspaces`).

    NOT what a contract agent serves: that is `contract_workspaces.contract_pairs` (the workspaces whose
    manifest declares the contract's spaces). Scanning every member workspace for a contract's records
    cost image-maker 76 s of every start for 141 workspaces that held none (2026-12-21)."""
    from crewaimeat.contract_workspaces import member_workspaces as _member_workspaces

    return _member_workspaces(agent_name)[0]


def contract_record_spaces(agent_name: str, *contracts: dict) -> list[dict]:
    """The subscription list for `listen_for=("records",)`: one {organism_id, ws, space} per workspace
    whose manifest declares one of the contracts' RECORD namespaces, without the workspaces the agent
    was retired from (`contract_workspaces.record_spaces`). `space` is the namespace key segment (e.g.
    "shared.moodboard_requests"), what the node matches in keys. Resolved at daemon start; the
    connector re-sends the subscribe on reconnect, and the package's start-up catch-up takes each
    space once, which is why the list holds only workspaces where a request can be written: until
    2026-12-21 it held every member workspace (141), and the catch-up took 78-492 s of every start."""
    from crewaimeat.contract_workspaces import record_spaces

    return record_spaces(agent_name, *contracts)


def record_event_targets(event: dict) -> list[tuple[str, str]] | None:
    """Map a pushed record event to a `process_*(targets=...)` scope: JUST the (organism_id, ws) the
    event came from. An on_record handler passes this so the deterministic scan reads ONLY that one
    workspace — instead of re-discovering (organism_list + a workspace_list per org) and re-scanning
    EVERY member workspace on every event. That bounds per-event traffic and makes a self-write loop
    safe: an agent's own status-write (requested->in-progress->done in a subscribed space) wakes a
    single bounded read of that workspace, the record is already claimed (dedup), so no re-write fires.
    Works for the catch-up event too (op=="catchup" still carries the space's organism_id+ws). Returns
    None when coords are absent (a malformed event) -> process_* falls back to a full member scan."""
    oid, wid = event.get("organism_id"), event.get("ws")
    return [(oid, wid)] if oid and wid else None


def _own_gaii(agent_name: str) -> str | None:
    """This agent's full identity (`name#owner@node`): the name itself when it already is one (an agent
    defined on the node runs under it), else its ONE line in this home's serve.json. None when the home
    holds no line for it, or two (one name under two owners), because a guess would read somebody else."""
    from crewaimeat import spawn_state

    if "#" in agent_name and "@" in agent_name:
        return agent_name
    doc = spawn_state.read_json(spawn_state.aimeat_home() / "serve.json") or {}
    found = {
        str(row.get("gaii"))
        for row in doc.get("agents") or []
        if isinstance(row, dict) and row.get("agent") == agent_name and "#" in str(row.get("gaii") or "")
    }
    return found.pop() if len(found) == 1 else None


def _node_tags(agent_name: str, call=None) -> list[str] | None:
    """The tags the node holds for this agent, read off its own PUBLIC profile (aimeat_agent_profile,
    the connector's GET /v1/agents/:gaii, which asks no permission). None when the node could not say:
    no identity to ask by, no answer, or a profile of somebody else.

    NOT the agent list. It read its own row off aimeat_agents_list (GET /v1/agents) until 2026-11-01,
    and that route asks agent:read from node 4.0.0. Six agents made through a proposal or the node's
    page hold no agent:read; kauppa-crm was refused the read on each of its seven starts since
    2026-10-16, and each refusal stayed on its page as a permission it was missing. A start reads
    only what the node shows anyone about this agent."""
    gaii = _own_gaii(agent_name)
    if gaii is None:
        return None
    call = call or _aimeat_call
    data = call(agent_name, "aimeat_agent_profile", {"gaii": gaii}, quiet=True)
    if not isinstance(data, dict) or str(data.get("gaii") or "") != gaii:
        return None
    tags = data.get("tags")
    return [str(t) for t in tags] if isinstance(tags, list) else []


def _set_tags_if_changed(agent_name: str, tags: list[str], call=None) -> str:
    """Write the agent's tags only when the node does not already hold exactly these.

    Returns 'unchanged' (the node holds them, nothing written), 'written' (set now) or 'failed' (the
    write went out and the node did not take it -- the transport already said why, and on a run the
    refusal is what fails the task).

    WHY READ FIRST. On a node older than aimeat-protocol bcd4027ed, `PATCH /v1/agents/:name/tags` needs
    agent:write for the agent's OWN record. The basic agents (concierge, workflow-manager) hold no
    agent:write and will not get it: that word also lets an agent approve a new agent by itself. Since
    aimeat-crewai 0.31.0 one refused call fails the run, so on such a node a basic agent could finish
    no task (measured on a hosted place, 2026-10-02). The button that makes those agents seeds the same
    tags the definition declares, so reading first is what lets the run finish there. On a node at
    bcd4027ed an agent sets its own tags with no permission word, and the read merely saves a write.
    Not knowing (no identity, no profile) is not "unchanged": the write goes out, and a node that
    refuses it says so. The read itself asks no permission (`_node_tags`).
    """
    call = call or _aimeat_call
    wanted = [str(t) for t in tags]
    held = _node_tags(agent_name, call)
    if held is not None and set(held) == set(wanted):
        return "unchanged"
    res = call(agent_name, "aimeat_agent_tags_set", {"target_agent_name": agent_name, "tags": wanted})
    return "written" if res else "failed"


def _onboarding_completed(agent_name: str) -> bool:
    data = _aimeat_call(agent_name, "aimeat_onboarding_status", {})
    if not data:
        return False
    # AIMEAT node >=1.35: completion gates on the 12 REQUIRED steps via summary.completable (the optional
    # offers ladder never blocks). Fall back to the pre-1.35 onboarding.status field on an older node.
    if (data.get("summary") or {}).get("completable"):
        return True
    return data.get("onboarding", {}).get("status") == "completed"


def _onboarding_state(agent_name: str) -> tuple[bool, int]:
    """From ONE aimeat_onboarding_status read: (completed, n_drivable_pending). `n_drivable_pending`
    counts pending REQUIRED steps that carry a howTo.tool — the ones the deterministic driver can
    actually advance. completed=False with n_drivable_pending=0 means only toolless/passive steps
    remain, so re-driving would loop forever and we must not. Degrades to (False, 0) on any read/parse
    error — it runs bare in run_crew, so it must never raise and abort startup before the daemon."""
    try:
        data = _aimeat_call(agent_name, "aimeat_onboarding_status", {}) or {}
        # AN AGENT WITH NO ONBOARDING HAS NONE TO DRIVE. The node creates Hello Integration at device
        # auth and registration (and on POST /onboarding/start), never for an agent made through a
        # proposal, and answers such an agent `{onboarding: null, status: "not_started"}`. Taken as
        # "incomplete", it sent every node-defined agent through the driver once its hour was up:
        # tv-opas-feeder on 28 of its last 30 starts (2026-12-21), 4-7 s each ending "not completable
        # but reports no next_required_step, summary={}", and each time the capabilities and services
        # were forgotten and written again.
        if data.get("onboarding", ...) is None and data.get("status") == "not_started":
            return True, 0
        completed = bool((data.get("summary") or {}).get("completable")) or (
            (data.get("onboarding") or {}).get("status") == "completed"
        )
        steps = (data.get("onboarding") or {}).get("steps") or []
        guide = data.get("step_guide") or {}
        n_drivable = sum(
            1
            for s in steps
            if isinstance(s, dict)
            and s.get("required")
            and s.get("status") != "passed"
            and (guide.get(s.get("id")) or {}).get("tool")
        )
        return completed, n_drivable
    except Exception as exc:  # noqa: BLE001 — a malformed status payload must not abort startup
        print(
            f"[{agent_name}] onboarding status read failed ({exc!r}) — treating as incomplete/0-drivable",
            file=sys.stderr,
        )
        return False, 0


def _onboarding_marker(agent_name: str) -> Path:
    from crewaimeat._home import aimeat_home

    return aimeat_home() / "logs" / ".locks" / f"onboarding_{agent_file_stem(agent_name)}.attempt"


def _onboarding_attempted_recently(agent_name: str, within_seconds: int = 3600) -> bool:
    """True if we already TRIED onboarding within the window. Guards against re-onboarding (and blocking
    domain work) on every watchdog restart when the node has an optional step with no matching tool that
    can never reach 'completed'. Partial onboarding is fine — the agent is already authorized."""
    p = _onboarding_marker(agent_name)
    try:
        return p.is_file() and (time.time() - p.stat().st_mtime) < within_seconds
    except OSError:
        return False


_ONBOARD_MAX_TRIES = 3  # per .attempt window (1h): re-drive a drivable-but-uncredited step at most this many times


def _mark_onboarding_attempt(agent_name: str, n_drivable: int | None = None, attempts: int = 1) -> None:
    """Record an onboarding attempt (the write refreshes the marker's mtime for
    ``_onboarding_attempted_recently``). The CONTENT stores ``<attempts> <n_drivable>``: `attempts` bounds
    re-drives per window (so a genuinely stuck-but-drivable step is not re-driven on every restart), while
    still retrying a step a prior restart skipped or whose node-side crediting merely lagged."""
    p = _onboarding_marker(agent_name)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"{attempts} {'' if n_drivable is None else n_drivable}", encoding="utf-8")
    except OSError as exc:
        # Losing this marker makes the next restart re-drive onboarding it already attempted.
        print(f"[{agent_name}] onboarding-attempt marker write FAILED: {exc!r}", file=sys.stderr)


def _onboarding_attempt_info(agent_name: str) -> tuple[int, int | None]:
    """(attempts, n_drivable) recorded at the last onboarding attempt; (0, None) if unknown."""
    try:
        parts = _onboarding_marker(agent_name).read_text(encoding="utf-8").split()
        return (int(parts[0]) if parts else 0), (int(parts[1]) if len(parts) > 1 and parts[1] else None)
    except (OSError, ValueError):
        return 0, None


def _memory_key(agent_name: str, prefix: str | None, task: dict) -> str:
    tid = task.get("id") or "manual"
    short = tid.split("-", 1)[0] if "-" in tid else tid[:8]
    text = task.get("description") or task.get("title") or ""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:32].strip("-")
    token = f"{slug}-{short}" if slug else short

    base = prefix or f"{crew_key(agent_name)}"
    return f"{base}.{token}.latest_output"


def _build_crew_memory(spec: CrewSpec, task: dict) -> Any:
    """Construct a scoped CrewAI Memory for a memory-opted crew (spec.memory is True).

    This is the ONE difference from crewai's `Crew(memory=True)`: we hand Crew a fully-built `Memory`
    instance so its analysis LLM is THIS crew's own get_llm chain (crewai would otherwise default it to
    gpt-4o-mini/OpenAI and crash without OPENAI_API_KEY), the embedder is the cascade-selected tier, and
    storage is a PER-INSTANCE path (not the global CREWAI_STORAGE_DIR env — that would race under the
    threaded fleet_host) scoped per owner/agent/principal so crews never cross-read. Fails LOUD (raises)
    if no embedder is reachable — a crew that asked for memory must not silently run stateless."""
    from crewai.memory.unified_memory import Memory

    from crewaimeat.embedder_cascade import memory_store_path, resolve_embedder, resolve_principal

    embedder, tag = resolve_embedder(spec.agent_name, bias=spec.embedder_bias, override=spec.memory_embedder)
    principal = resolve_principal(task)
    store = memory_store_path(
        spec.agent_name,
        owner=spec.owner,
        principal=principal,
        embedder_tag=tag,
        scope=spec.memory_scope,
        session=task.get("id"),
    )
    print(
        f"[{spec.agent_name}] crew memory ON: scope={spec.memory_scope} principal={principal} "
        f"embedder={tag} -> {store}",
        file=sys.stderr,
    )
    # The encode-analysis LLM must NOT be the crew's own chain: its primary is the `openrouter/free`
    # META-ROUTER, which does not honour response_format, so crewai's MemoryAnalysis schema comes back
    # as markdown and pydantic raises json_invalid on EVERY remember(). Same reasoning (and the same
    # helper) as pipeline_memory -- one concrete, schema-capable model instead of a routing pool.
    from crewaimeat.pipeline_memory import default_analysis_llm

    return Memory(
        llm=default_analysis_llm(spec.agent_name, tag),
        embedder=embedder,
        storage=str(store),
        root_scope=f"/crew/{spec.agent_name}",
    )


# The toolset the deterministic Hello-Integration driver needs — every tool the REQUIRED steps map to
# in the node's howTo contract (status + the 4 confirm tools, capabilities/telemetry reports,
# message_send for send_test_message, the task tools for the test task, memory_write for
# publish_commands/publish_config). declare_services (optional) is included so we can seed services.
# A tight set, not the daemon's full ~24-tool working set.
_ONBOARDING_TOOL_FILTER: tuple[str, ...] = (
    "aimeat_handbook_get",
    "aimeat_onboarding_status",
    "aimeat_onboarding_identify_platform",
    "aimeat_onboarding_confirm_skill_installed",
    "aimeat_onboarding_confirm_directives_read",
    "aimeat_onboarding_declare_services",
    "aimeat_agent_capabilities_report",
    "aimeat_agent_telemetry_report",
    "aimeat_message_send",  # the REAL tool for the send_test_message step (no aimeat_onboarding_* exists)
    "aimeat_task_propose_todos",
    "aimeat_task_todo",
    "aimeat_task_get",
    "aimeat_task_complete",
    "aimeat_memory_write",  # publish_commands -> agents.<name>.commands; publish_config -> agents.config.<name>.*
)


# The node's canonical TODO plan for the onboarding test task (accept_test_task's howTo.args template).
# Proposed DETERMINISTICALLY (never via the LLM) wherever the scaffold touches the test task.
_TEST_TASK_TODOS: tuple[dict, ...] = (
    # EVERY FIELD OF THE TOOL'S SCHEMA, FILLED. The liaison's MCP adapter sends a field the caller
    # left out as null, and the connector's zod schema (cli/connect/mcp/tools/agent-tasks.ts) takes
    # `optional()` strings, not null: "Input validation error: expected string, received null at
    # todos[0].description". Measured 2026-10-02 on a sold place and again against a local node: the
    # plan never landed, the driver read the refusal as "ok", and accept_test_task was repeated
    # thirteen times.
    {
        "title": "Complete the onboarding test task",
        "description": "Run the Hello Integration smoke test to its end.",
        "verification": "Task status becomes done",
        "estimate_minutes": 1,
        "effects": [],
    },
)


def _resolve_test_task_id(agent_name: str) -> str | None:
    """The agent's still-open onboarding TEST TASK id. `complete_test_task`'s howTo ships a LITERAL
    `{test_task_id}` placeholder in its args, so a driver that passes it verbatim gets 'Task not found' and
    the step stalls at 6/7 forever. Resolve the real id here (the node titles the task 'Onboarding
    verification') before calling aimeat_task_complete. None if no open test task is visible yet."""
    data = _aimeat_call(agent_name, "aimeat_task_list", {}, quiet=True) or {}
    tasks = data.get("tasks") if isinstance(data, dict) else data
    for t in tasks or []:
        if not isinstance(t, dict) or t.get("status") in ("completed", "done", "closed", "failed"):
            continue
        title = (t.get("title") or "").lower()
        verif = t.get("verification") if isinstance(t.get("verification"), dict) else {}
        expects = (verif or {}).get("userExpects", "") or ""
        if "onboarding" in title or "verification" in title or expects.startswith("Agent completes the onboarding"):
            return t.get("id")
    return None


def _test_task_id_from_status(tools, agent_name: str) -> str | None:
    """The test task the node's onboarding WATCHES: `hints.test_task_id`, else the accept_test_task
    step's own `details.testTaskId`. None when the status cannot be read or names neither."""
    status_tool = next((t for t in tools if getattr(t, "name", None) == "aimeat_onboarding_status"), None)
    if status_tool is None:
        return None
    try:
        raw = status_tool.run()
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception as exc:  # noqa: BLE001 -- the scan below is the fallback
        print(f"[{agent_name}] onboarding: status read for the test task id failed ({exc!r})", file=sys.stderr)
        return None
    if not isinstance(data, dict):
        return None
    hinted = (data.get("hints") or {}).get("test_task_id")
    if hinted and "{" not in str(hinted):
        return str(hinted)
    for s in (data.get("onboarding") or {}).get("steps") or []:
        if isinstance(s, dict) and s.get("id") == "accept_test_task":
            tid = (s.get("details") or {}).get("testTaskId")
            return str(tid) if tid else None
    return None


class _OnceTool:
    """A task tool that answers an IDENTICAL repeat of a call that already answered ok with a failure
    the driver stops on, instead of sending it again.

    The package driver repeats the node's next step every round; when the node answers ok and still
    names the same step, nothing in that loop ends it before `max_rounds` (18). Measured 2026-10-02 on a
    sold place: thirteen identical propose_todos calls in twelve seconds, every one "ok". The second
    identical call is answered here with STEP_NOT_ADVANCING, and the third with the same code, which is
    the driver's own "failed the same way twice" stop. The failure text names the task the call used so
    a log answers which id the plan landed on.
    """

    def __init__(self, inner: Any, agent_name: str) -> None:
        self._inner = inner
        self._agent = agent_name
        self.name = getattr(inner, "name", None)
        self._done: dict[str, Any] = {}

    def __getattr__(self, item: str) -> Any:  # everything else is the real tool's
        return getattr(self._inner, item)

    def run(self, *args: Any, **kwargs: Any) -> Any:
        key = json.dumps([args, kwargs], sort_keys=True, default=str)
        if key in self._done:
            tid = kwargs.get("task_id") or "(no task_id)"
            print(
                f"[{self._agent}] onboarding: {self.name} for task {tid} already answered ok and the node "
                "still names the same step; not sending it again. The node's onboarding watches the task "
                "its status names (hints.test_task_id).",
                file=sys.stderr,
            )
            return json.dumps(
                {
                    "code": "STEP_NOT_ADVANCING",
                    "message": f"{self.name} for task {tid} already answered ok in this run and the step is "
                    "still pending; the same call is not repeated.",
                }
            )
        result = self._inner.run(*args, **kwargs)
        parsed = result
        if isinstance(result, str):
            try:
                parsed = json.loads(result)
            except ValueError:
                parsed = None
        # The node's answer, in the log beside the step: "ok" on the driver's line says only that no
        # failure shape came back, and a task left without its plan after an "ok" needs the words.
        shown = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
        print(f"[{self._agent}] onboarding: {self.name} answered: {shown[:400]}", file=sys.stderr)
        failure = _tool_failure(result, parsed)
        if failure:
            # ONE FAILURE SHAPE for both drivers. The MCP adapter's own refusal ("MCP error -32602:
            # Input validation error: ...") and the node's envelope ({ok: false, error: {code, message}})
            # both read as "ok" to a driver that knows only `CODE: message` and a bare {code, message};
            # that is how a refused plan was logged "ok" thirteen times (2026-10-02).
            return json.dumps(failure)
        self._done[key] = result
        return result


def _tool_failure(result: Any, parsed: Any) -> dict | None:
    """`{"code", "message"}` when a task tool's answer is a refusal in any of the shapes that reach us, else None."""
    if isinstance(parsed, dict):
        if parsed.get("ok") is False:
            err = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
            return {
                "code": str(err.get("code") or parsed.get("code") or "REFUSED"),
                "message": str(err.get("message") or parsed.get("message") or json.dumps(parsed, default=str)[:400]),
            }
        if parsed.get("code") and parsed.get("message") and "ok" not in parsed:
            return {"code": str(parsed["code"]), "message": str(parsed["message"])}
        return None
    text = result if isinstance(result, str) else ""
    if text.lstrip().lower().startswith("mcp error"):
        return {"code": "MCP_ERROR", "message": text.strip()[:600]}
    return None


def _once_per_run(tools, agent_name: str) -> list:
    """The liaison's tools, with the test-task tools made once-per-identical-call (`_OnceTool`)."""
    guarded = {"aimeat_task_propose_todos", "aimeat_task_complete"}
    return [_OnceTool(t, agent_name) if getattr(t, "name", None) in guarded else t for t in tools]


def _finish_pending_onboarding(tools, agent_name: str, step_args: dict, *, attempts: int = 4) -> None:
    """Safety net for the mode-change re-derivation race — with a short retry/backoff drive loop.

    ``aimeat_agent_mode_set`` (run just before onboarding) triggers a node-side re-derivation of the
    onboarding step list to fit the new mode. That write can land AFTER the driver's first
    ``aimeat_onboarding_status`` read, so the driver returns on a stale ``completable=true`` and leaves
    the api_call steps (identify_platform / install_skill / publish_config) pending — the 4/7 stall. A
    single sleep raced the node; instead re-read status with a short backoff and drive EVERY still-
    pending REQUIRED step that has a ``howTo.tool`` (the same tool + node-supplied args the driver would
    use), repeating until nothing drivable remains or the attempts run out (NOT on ``summary.completable``,
    which the node reports true while api_call steps are still pending).
    Idempotent + terminating; best-effort — never raises."""
    status_tool = next((t for t in tools if getattr(t, "name", None) == "aimeat_onboarding_status"), None)
    if status_tool is None:
        return
    for attempt in range(attempts):
        time.sleep(min(1.0 + attempt, 3.0))  # backoff 1,2,3,3s — let a late re-derivation land
        try:
            raw = status_tool.run()
            data = json.loads(raw) if isinstance(raw, str) else raw
        except Exception as exc:  # noqa: BLE001 — verification is best-effort
            print(f"[{agent_name}] onboarding verify: status re-read failed ({exc!r})", file=sys.stderr)
            return
        data = data or {}
        # Do NOT early-return on summary.completable: the node reports completable=true while the api_call
        # steps (identify_platform / install_skill / publish_config) are still pending at 4/7, and
        # run_hello_integration stops at completable — so THOSE are exactly what this safety net must drive
        # to 7/7. Terminate on an empty drivable set instead (below).
        steps = (data.get("onboarding") or {}).get("steps") or []
        guide = data.get("step_guide") or {}
        drivable = [
            s
            for s in steps
            if s.get("required") and s.get("status") != "passed" and (guide.get(s.get("id")) or {}).get("tool")
        ]
        if not drivable:
            # only toolless/passive steps remain — a final status read refreshes lastSeen so they auto-pass
            try:
                status_tool.run()
            except Exception:  # noqa: BLE001
                pass
            return
        print(
            f"[{agent_name}] onboarding: driving {len(drivable)} pending required step(s) "
            f"(attempt {attempt + 1}/{attempts}) — mode re-derivation race.",
            file=sys.stderr,
        )
        for s in drivable:
            sid = s.get("id")
            how = guide.get(sid) or {}
            tool_name = how.get("tool")
            tool = next((t for t in tools if getattr(t, "name", None) == tool_name), None)
            if tool is None:
                continue
            args = dict(step_args.get(sid) or how.get("args") or {})
            if tool_name == "aimeat_memory_write":
                args.setdefault("visibility", "owner")
            if tool_name in ("aimeat_task_complete", "aimeat_task_propose_todos") and (
                "{" in str(args.get("task_id", "")) or not args.get("task_id")
            ):
                # Resolve the {test_task_id} placeholder -> real task id. The node stopped shipping
                # hints.test_task_id (accept_test_task's howTo still says {test_task_id}), so an
                # unresolved id reaches BOTH task steps — the step's own details.testTaskId is
                # authoritative; fall back to scanning the open task list.
                real = (s.get("details") or {}).get("testTaskId") or _resolve_test_task_id(agent_name)
                if not real:
                    print(f"[{agent_name}]   {sid}: onboarding test task not visible yet — retrying", file=sys.stderr)
                    continue
                args["task_id"] = real
            try:
                res = tool.run(**args)
            except Exception as exc:  # noqa: BLE001 — report; a functional agent is already authorized
                print(f"[{agent_name}]   {sid} -> {tool_name} raised: {exc!r}", file=sys.stderr)
                continue
            # FAIL LOUD on a tool-level rejection: MCP returns errors as a JSON envelope, NOT an
            # exception — logging those as 'ok' hid the accept_test_task deadlock (the node rejects
            # propose_todos on an auto-started ACTIVE test task, so the step looked driven but never was).
            parsed = res
            if isinstance(res, str):
                try:
                    parsed = json.loads(res)
                except ValueError:
                    parsed = None
            refused = _tool_failure(res, parsed)
            if refused:
                print(
                    f"[{agent_name}]   {sid} -> {tool_name} REJECTED by node: {refused['code']}: {refused['message']}",
                    file=sys.stderr,
                )
            else:
                print(f"[{agent_name}]   {sid} -> {tool_name}: ok", file=sys.stderr)
    # attempts exhausted — a final status read to settle any auto-steps
    try:
        status_tool.run()
    except Exception:  # noqa: BLE001
        pass


def _run_onboarding_only(
    agent_name: str, services: list[dict] | None = None, commands: list[dict] | None = None
) -> None:
    """One-shot Hello Integration, driven DETERMINISTICALLY from the node's howTo contract.

    aimeat-crewai 0.12.0's run_hello_integration reads aimeat_onboarding_status (which on AIMEAT
    node >=1.35 returns a per-step howTo + a top-level step_guide + a summary), calls the tool named in
    each pending REQUIRED step's howTo and stops at summary.completable — NO LLM tool-guessing, so a
    small/local model can't invent toolless aimeat_onboarding_<step> names (the old 'Tool not found'
    stall). The optional offers ladder (declare_offerings/make_workflow_compatible/price_offer) is left
    pending; declare_services is seeded separately below. On an older node (no howTo/summary) the driver
    reports it can't proceed and we continue — the agent is already authorized; partial onboarding is OK."""
    print(
        f"[{agent_name}] Hello Integration not done -> running ONBOARDING ONLY (deterministic driver).",
        file=sys.stderr,
    )
    try:
        # Loopback serve daemon: the liaison's MCP calls ride the shared persistent WS tunnel.
        # auto_start=False — crews NEVER spawn the daemon (only start_fleet does); see _serve_api.
        # WAIT for the supervisor's daemon first so a transient restart mid-startup doesn't drop the
        # tunnel under onboarding (the 6/16-stall symptom) before falling back to slow stdio.
        _wait_for_serve(agent_name)
        liaison_params = serve_params(agent_name=agent_name, auto_start=False)
    except Exception as exc:  # noqa: BLE001 — no local daemon (e.g. CI) -> legacy stdio subprocess
        print(f"[{agent_name}] serve daemon unavailable ({exc}) -> stdio fallback", file=sys.stderr)
        liaison_params = stdio_params(agent_name=agent_name)
    # Override publish_commands with THIS crew's real palette (else the driver publishes the node's
    # example commands). Other steps use the node's howTo.args verbatim.
    step_args: dict[str, dict] = {}
    if commands:
        step_args["publish_commands"] = {
            "key": f"{agent_key(agent_name)}.commands",
            "value": commands,
            "visibility": "owner",
        }
    try:
        # create_liaison_agent gives the same MCP tool objects the driver needs (.name + .run) AND
        # context-managed cleanup of the adapter; the built agent's LLM is never invoked (the driver
        # selects tools from the node contract, not the model).
        with create_liaison_agent(
            mcp_server_params=liaison_params,
            agent_name=agent_name,
            llm=get_llm(agent_name=agent_name),
            tool_filter=_ONBOARDING_TOOL_FILTER,
            verbose=False,
        ) as liaison:
            # The node stopped shipping hints.test_task_id, but accept_test_task / complete_test_task's
            # howTo.args still carry a LITERAL {test_task_id} — the package driver substitutes from hints,
            # so it calls the task tools with an EMPTY id and burns every round on a step that can never
            # pass (the 15×accept_test_task stall). Pre-resolve the real id into step_args overrides
            # (an override replaces howTo.args verbatim). No open test task yet -> leave the howTo args;
            # the safety net below resolves from step details on a later pass.
            # THE NODE'S OWN ID FIRST. The node now ships `hints.test_task_id` on every status (routes/
            # agent-onboarding.ts: "ALWAYS present when a test task exists") and the step's own
            # details.testTaskId; the scan of the task list is the fallback for a node that ships neither.
            # An override built from the scan can name a task the step does not watch, and then the plan
            # lands, the node answers ok, and the step stays pending -- measured 2026-10-02 on a sold place:
            # accept_test_task -> aimeat_task_propose_todos thirteen times in twelve seconds, each "ok".
            _test_tid = _test_task_id_from_status(liaison.tools, agent_name) or _resolve_test_task_id(agent_name)
            if _test_tid:
                step_args.setdefault(
                    "accept_test_task", {"task_id": _test_tid, "todos": [dict(t) for t in _TEST_TASK_TODOS]}
                )
                step_args.setdefault(
                    "complete_test_task", {"task_id": _test_tid, "message": "Onboarding test task completed."}
                )
            tools_once = _once_per_run(liaison.tools, agent_name)
            try:
                run_hello_integration(
                    tools_once,
                    agent_name=agent_name,
                    step_args=step_args,
                    sleep_seconds=1.0,  # a beat between rounds so passive steps (configure_delivery) register
                    logger=lambda m: print(f"[{agent_name}] {m}", file=sys.stderr),
                )
            except OnboardingError as exc:
                # Rounds exhausted on a stuck step (e.g. the test task is in a state its tool rejects).
                # Do NOT bail past the safety net — the remaining drivable steps (publish_config et al.)
                # are exactly what it exists to drive; a stuck step must not starve its siblings.
                print(
                    f"[{agent_name}] deterministic driver stopped early ({exc}) — driving leftover steps.",
                    file=sys.stderr,
                )
            # Safety net: if the mode-change re-derivation landed after the driver's first status read,
            # the driver may have returned on a stale completable=true — drive any leftover required step.
            _finish_pending_onboarding(tools_once, agent_name, step_args)
            # declare_services is OPTIONAL (the required-only driver skips it) — seed it for discoverability.
            if services:
                ds = next(
                    (t for t in liaison.tools if getattr(t, "name", None) == "aimeat_onboarding_declare_services"),
                    None,
                )
                if ds is not None:
                    try:
                        ds.run(services=services)
                        print(f"[{agent_name}] declared {len(services)} service(s).", file=sys.stderr)
                    except Exception as exc:  # noqa: BLE001 — optional; never block the daemon
                        print(
                            f"[{agent_name}] declare_services failed (optional, continuing): {exc!r}", file=sys.stderr
                        )
    except OnboardingError as exc:
        # Node/connector out of sync, or node <1.35 (no machine-readable howTo/summary). The agent is
        # already authorized; partial onboarding is fine — log and continue to domain work.
        print(
            f"[{agent_name}] deterministic onboarding could not complete ({exc}) — continuing "
            "(the agent is already authorized; needs AIMEAT node >=1.35 for full Hello Integration).",
            file=sys.stderr,
        )
    except Exception as exc:  # noqa: BLE001 — onboarding must NEVER crash the daemon
        print(f"[{agent_name}] onboarding ended with an error (continuing): {exc!r}", file=sys.stderr)
    print(f"\n=== {agent_name}: ONBOARDING-ONLY done ===", file=sys.stderr)


def _is_onboarding_smoke(task: dict) -> bool:
    """True when this AIMEAT task is the node's Hello-Integration smoke test task. It carries no
    special kind, but both node creation sites stamp the SAME locale-independent verification marker."""
    verif = task.get("verification")
    return (
        isinstance(verif, dict) and verif.get("userExpects") == "Agent completes the onboarding test task successfully"
    )


def _capability_test_facts(spec: CrewSpec) -> dict:
    """The facts the test's finish carries, from what this runtime knows of the agent."""
    from crewaimeat import capability_test as ct

    listen = tuple(spec.listen_for)
    if spec.dm_serviceable:
        listen += ("dms",)
    if spec.self_monitor:
        listen += ("messages",)
    return ct.facts(
        mode=_effective_mode(spec),
        listen_for=listen,
        record_spaces=bool(spec.record_spaces),
        minutes=ct.typical_minutes(spec.agent_name),
    )


def _take_capability_test(spec: CrewSpec, tid: str | None) -> dict:
    """The node's capability test (crewaimeat.capability_test), taken by this crew's model with the node's
    own tools, and recorded as one run. Never raises; the answer's `note` says how it ended."""
    from crewaimeat import capability_test as ct
    from crewaimeat.run_stats import Timer

    agent = spec.agent_name
    timer = Timer()
    llm = None
    try:
        run_facts = _capability_test_facts(spec)
        llm = get_llm(agent_name=agent)
        _wait_for_serve(agent)
        params = serve_params(agent_name=agent, auto_start=False)
        with create_liaison_agent(
            mcp_server_params=params, agent_name=agent, llm=llm, tool_filter=ct.TOOLS, verbose=False
        ) as liaison:
            out = ct.take(agent, tools=list(liaison.tools), llm=llm, run_facts=run_facts, rest=_aimeat_rest)
    except AimeatLiaisonError as exc:
        out = {
            "finished": False,
            "level": None,
            "usage": {},
            "note": f"The connector does not offer the test's tools: {exc}",
        }
    except Exception as exc:  # noqa: BLE001 — the test must never end a daemon
        out = {
            "finished": False,
            "level": None,
            "usage": {},
            "note": f"The test was not taken: {type(exc).__name__}: {exc}",
        }
    print(f"[{agent}] capability test: {out['note']}", file=sys.stderr)
    _record_run(
        agent,
        tid,
        timer,
        path="model",
        source="capability-test",
        usage=out.get("usage") or {},
        model=getattr(llm, "model", None),
        outcome="ok" if out["finished"] else "error",
        error=None if out["finished"] else out["note"],
    )
    return out


def _maybe_take_capability_test(spec: CrewSpec, first_start: bool) -> None:
    """Take the test once, at the agent's first start on a node that offers it.

    `first_start` is a start that drove Hello Integration, i.e. an agent that had not finished it. An
    agent that did, earlier, is not tested at a restart: a fleet of fifty would otherwise take fifty
    paid tests and send its owner fifty messages (item 7) in one restart. Its owner asks for the test
    on the Agents page, which reaches `_capability_test_phase` as a task. The marker is written BEFORE
    the test, so a run that dies half-way is not paid for again at every start."""
    from crewaimeat import capability_test as ct

    agent = spec.agent_name
    if not first_start or ct.marker(agent).exists():
        return
    pending = ct.step_pending(_aimeat_call(agent, "aimeat_onboarding_status", {}, quiet=True))
    if pending is None:  # a node without the step, or no answer: ask again at the next start
        return
    if not pending:
        ct.mark(agent, "the node has the test passed")
        return
    ct.mark(agent, f"taken at start {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    _take_capability_test(spec, None)


def _capability_test_phase(spec: CrewSpec, task: dict, run_since: str) -> _DeterministicPhase | None:
    """The two tasks of the capability test, closed here instead of running the crew on them; None for
    every other task.

    The wake test (item 8) is closed in code with its code in the result: what it measures is that the
    task reached the agent through its wake path, and that path is this runtime. The task that asks for
    the test is the test itself (`_take_capability_test`), and it is completed with the node's level, or
    failed with why the map was not written. Its close skips the run's refusal check, because one call of
    the test is refused on purpose (item 5) and the map already says what was refused."""
    from crewaimeat import capability_test as ct
    from crewaimeat.lifecycle import note_outcome
    from crewaimeat.run_stats import Timer

    tid = task.get("id")
    code = ct.wake_code(task)
    if code:
        timer = Timer()
        note_outcome(tid, f"{code}: the wake test reached this agent and was closed in code.")
        outcome = "error"
        try:
            _make_complete_cb(spec.agent_name, tid, owner=spec.owner, since=run_since)(None)
            outcome = "ok"
        finally:
            _record_run(spec.agent_name, tid, timer, path="deterministic", source="wake-test", outcome=outcome)
        return _DeterministicPhase(f"wake test {code} completed")
    if ct.is_test_task(task):
        ct.mark(spec.agent_name, f"asked by the owner, task {tid}")
        out = _take_capability_test(spec, tid)
        note_outcome(tid, out["note"], failed=not out["finished"])
        _make_complete_cb(spec.agent_name, tid, owner=spec.owner, since=None)(None)
        return _DeterministicPhase(out["note"])
    return None


class _DeterministicPhase:
    """A phase whose work ALREADY HAPPENED, in the shape the daemon's dispatch expects.

    `_dispatch` does exactly ``builder(task, liaison).kickoff()`` and prints the result — it never
    requires a crewai ``Crew``. `_make_noop_crew` satisfied that with a real Agent on a real model
    asked to "Output exactly: ok", which is a paid model call for ceremony. This is the same
    ceremony for nothing: no agent, no model, no tokens."""

    def __init__(self, result: str) -> None:
        self._result = result

    def kickoff(self, *_args, **_kwargs) -> str:
        return self._result


def _task_runner_plan(task: dict) -> list[dict]:
    """The TODO plan for a TASK-RUNNER, written from what a task-runner actually does.

    Most of the time a task-runner's task is started by the node at once and nobody reads this plan
    before the work, so an LLM propose crew would spend a full ReAct loop on three lines that
    `_mark_todos_done` flips on completion whatever they say. NOT ALWAYS UNREAD: the node holds a
    task for its owner when the agent's permissions can spend money or send or delete in the owner's
    name, or when the owner set the agent's task start to confirm (aimeat-protocol
    services/agent/task-rules.ts). Such a task waits under "Waiting for you" on the owner's Home with
    one Start press, and this plan is what the owner sees on the task's page before pressing it. The
    three lines say what the run will do in words a person reads correctly there, so they stay; they
    cost nothing, and since aimeat-crewai 0.41.1 a waiting task is planned once, not at every start
    of its worker."""
    title = (str(task.get("title") or "").strip() or "this task")[:120]
    return [
        {"title": f"Run the crew for: {title}", "verification": "the crew returns its output"},
        {"title": "Write the deliverable to memory", "verification": "the deliverable key holds this run's output"},
        {"title": "Report the outcome and complete the task", "verification": "the task carries the result"},
    ]


def _propose_deterministically(agent_name: str, task: dict, todos: list[dict], label: str) -> _DeterministicPhase:
    """Send a TODO plan the code wrote, and hand the daemon a phase that costs nothing.

    Module-level on purpose: the failure path below is the interesting one, and a test can only
    reach it if the function is reachable. Raising is right — `_dispatch` treats a PROPOSE crash as
    recoverable and leaves the task queued, so the next poll retries. Returning quietly would record
    the phase as done and leave the task with no plan and nothing to notice it."""
    tid = task.get("id")
    res = _aimeat_call(agent_name, "aimeat_task_propose_todos", {"task_id": tid, "todos": todos})
    print(
        f"[{agent_name}] {label} {tid} -> deterministic todo proposal, {len(todos)} step(s), "
        f"NO model call: {bool(res)}",
        file=sys.stderr,
    )
    if res is None:
        raise RuntimeError(f"propose_todos failed for task {tid} — the node has no plan for it")
    return _DeterministicPhase(f"proposed {len(todos)} todo(s) deterministically")


def _stats_key(agent_name: str) -> str:
    """The agent's own node key for its run rollup, beside `eval_context` (crewaimeat.run_stats)."""
    return f"{agent_key(agent_name)}.statistics.custom.runs"


def _record_run(agent_name: str, tid: str | None, timer: Any, **fields: Any) -> None:
    """One line in the run statistics and the agent's rollup on the node. Never raises."""
    try:
        from crewaimeat import run_stats

        run_stats.record(agent_name, tid, timer=timer, **fields)
        run_stats.publish_rollup(
            agent_name, lambda a, t, p: _aimeat_call(a, t, p, retries=1, quiet=True), _stats_key(agent_name)
        )
    except Exception as exc:  # noqa: BLE001 — statistics never fail a run
        print(f"[{agent_name}] run statistics skipped: {exc!r}", file=sys.stderr)


class _CloseStep:
    """Where the close of a task run is assembled: `callback` is the chain that completes the task
    (`_make_complete_cb`, then the required-outcome check and the self-monitor around it).

    It used to be a crewai Task for the liaison, "Simply reply with the single word: done", kept so the
    liaison had a task in the crew. That was one model call per run carrying the liaison's whole tool
    list (about 21 000 tokens of schemas) to say one word, and it could stall on a slow model like any
    other call. The daemon needs only an object with `kickoff()` (`_dispatch`), so the close now runs in
    code once the kickoff returns (`_ClosingCrew`). Spec doc-mxjmoayizfx0, phase 1."""

    def __init__(self) -> None:
        self.callback: Callable[[Any], None] | None = None


class _ClosingCrew:
    """A crewai Crew whose run is closed in code when its kickoff returns, and recorded.

    `kickoff()` runs the crew, then `close(result)` (the task's completion chain) exactly where the
    liaison's finalize task used to run it: after the last domain task's callback (the deliverable's
    publish), inside the daemon's `usage_run`, and so that an exception from either reaches the daemon,
    which fails the task. Anything else is read from the crew itself."""

    def __init__(
        self,
        crew: Any,
        close: Callable[[Any], None] | None,
        *,
        agent_name: str,
        task_id: str | None,
        timer: Any,
        model: str | None = None,
        source: str | None = None,
        budget: dict | None = None,
        publish: Callable[[str], None] | None = None,
        tool_limits: Any = None,
    ) -> None:
        self._crew = crew
        self._close = close
        self._agent_name = agent_name
        self._task_id = task_id
        self._timer = timer
        self._model = model
        self._source = source
        self._budget = budget  # the definition's run_budget, None for none
        self._publish = publish  # the deliverable's plain publish, for what a stopped run wrote
        self._tool_limits = tool_limits  # crewaimeat.tool_limits.Limits of a definition that has them

    @disk_full_said
    def kickoff(self, *args, **kwargs):
        from crewaimeat.run_stats import snapshot, usage_of

        outcome, error, budget_used = "ok", None, None
        before = snapshot(self._crew)
        guard = None
        if self._budget:
            from crewaimeat.run_budget import Guard

            guard = Guard(self._budget, self._crew)
            guard.install()
        try:
            try:
                result = self._crew.kickoff(*args, **kwargs)
            except BaseException as exc:
                from crewaimeat.run_budget import RunBudgetReached

                if guard is None or not isinstance(exc, RunBudgetReached):
                    raise
                outcome, error = "budget", exc.reason
                budget_used = usage_of(self._crew, before)
                return self._stopped_at_budget(budget_used)
            if self._close is not None:
                self._close(result)
            return result
        except BaseException as exc:
            if outcome != "budget":
                outcome, error = "error", f"{type(exc).__name__}: {exc}"
            else:  # stopped at the cap, and then the publish or the close of what it wrote failed too
                error = f"{error}; then {type(exc).__name__}: {exc}"
            raise
        finally:
            if guard is not None:
                guard.uninstall()
            _record_run(
                self._agent_name,
                self._task_id,
                self._timer,
                path="model",
                usage=usage_of(self._crew, before),
                model=self._model,
                source=self._source,
                outcome=outcome,
                error=error,
                budget=dict(self._budget) if outcome == "budget" and self._budget else None,
                tool_limits=self._tool_limits.reached() if self._tool_limits is not None else None,
                # Who tells the owner is decided here, because the line says it when the node does.
                tool_limits_notice=(
                    self._tool_limits.left_to_node(self._agent_name) if self._tool_limits is not None else None
                ),
            )
            if self._tool_limits is not None:
                self._tool_limits.tell_owner(self._agent_name)  # after the close, on purpose (its docstring)

    def _stopped_at_budget(self, used: dict[str, int]) -> str:
        """The run reached its definition's cap (crewaimeat.run_budget). It ends with what it wrote: the
        finished tasks' answers are published as the deliverable, and the task fails with the code, the
        numbers and which tasks finished. Returned, not raised: the run is over and closed, and nothing
        is to run it again, since the same definition would reach the same cap."""
        from crewaimeat import run_budget
        from crewaimeat.lifecycle import note_outcome

        done, not_done = run_budget.finished(list(getattr(self._crew, "tasks", None) or []))
        message = run_budget.stopped_message(self._budget or {}, used, [d[0] for d in done], not_done)
        text = run_budget.partial_deliverable(done)
        print(f"[{self._agent_name}] run STOPPED at its run_budget -> {message}", file=sys.stderr)
        if text and self._publish is not None:
            self._publish(text)  # written beats empty: what finished is the deliverable
        is_message = self._source == "message"
        if not is_message:
            note_outcome(self._task_id, message, failed=True)  # the completion fails the task with it
        if self._close is not None:
            # A task's completion reads the outcome noted above; a message's reply sends this text.
            self._close(f"{message}\n\n{text}" if text else message)
        return f"{message}\n\n{text}" if text else message

    def __getattr__(self, name: str) -> Any:
        return getattr(self._crew, name)


# A coordinator can ask a delegated worker to ALSO publish into a SHARED TAG memory area it can
# read with its own scope. The marker is embedded in the task description and stripped before the
# domain agents see it.
_PUBLISH_DIRECTIVE = re.compile(r'<<AIMEAT_PUBLISH\s+key="([^"]+)"(?:\s+tag="([^"]*)")?\s*>>')


def _parse_publish_directive(text: str) -> tuple[str | None, str | None, str]:
    """Return (shared_key, tag, cleaned_text) from a task description carrying a publish marker."""
    m = _PUBLISH_DIRECTIVE.search(text or "")
    if not m:
        return None, None, text
    cleaned = (text[: m.start()] + text[m.end() :]).strip()
    return m.group(1), (m.group(2) or None), cleaned


_VERIFY_DIRECTIVE = re.compile(r"<<\s*(NO)?VERIFY\s*>>", re.I)


def _parse_verify_directive(text: str) -> tuple[str | None, str]:
    """Return (override, cleaned_text) from a task description: <<VERIFY>> -> 'on', <<NOVERIFY>> ->
    'off', neither -> None (use the CrewSpec default). Lets the owner flip the verification pass per
    task from the dashboard without touching code."""
    m = _VERIFY_DIRECTIVE.search(text or "")
    if not m:
        return None, text
    override = "off" if m.group(1) else "on"
    return override, _VERIFY_DIRECTIVE.sub("", text).strip()


_VERIFY_SCORE_RE = re.compile(r"score\s*=\s*([1-5])", re.I)
_VERIFY_UNSUP_RE = re.compile(r"unsupported\s*=\s*(\d+)", re.I)


def _for_the_reader(then: Callable[[str], str] | None, *, verified: bool) -> Callable[[str], str]:
    """The publish step's cleaner, for every crew: what the person reads, and nothing that is ours.

    The verify pass's report when one ran (crewaimeat.verify_report.split_verify), and on every run a
    provenance declaration the model wrote into its answer (split_provenance); then the crew's own.
    """

    def _clean(text: str) -> str:
        body = split_verify(text)[0] if verified else text
        body, taken = split_provenance(body)
        if taken:
            print(f"[publish] took a provenance declaration out of the deliverable: {taken[0][:120]}", file=sys.stderr)
        body, opener = split_stock_opener(body)
        if opener:
            print(
                f"[publish] took a tool's no-information phrase off the top of the deliverable: {opener}",
                file=sys.stderr,
            )
        if not body.strip():
            # Nothing is left once what is ours is taken out. The verdict line NEVER ships as the
            # deliverable, whatever remains (hosted place 2026-10-02: a customer's answer to "propose an
            # agent" was "Verify: faithfulness | score=1 | unsupported=5 | ..."). An empty clean is the
            # publish step's to decide on (lifecycle.publish_callback), not to paper over with the raw text.
            return ""
        return then(body) if then else body

    return _clean


def _with_limit_note(limits: Any, clean: Callable[[str], str], tid: str | None) -> Callable[[str], str]:
    """The publish step's cleaner for a definition with `tool_limits`: the note about a call that was
    refused goes under the published text, and into the words the task is closed with."""

    def _cb(text: str) -> str:
        body = limits.under(clean(text))
        note = limits.note()
        if note and tid:
            from crewaimeat.lifecycle import has_failed_outcome, note_outcome

            if not has_failed_outcome(tid):
                note_outcome(tid, f"Crew finished. {note}")
        return body

    return _cb


def _record_verify_report(agent_name: str, tid: str | None, report: dict) -> None:
    """The verify report where the run is examined: the run log, and the task's `verification` event."""
    message = report_message(report)
    print(f"[{agent_name}] verify report (kept out of the deliverable): {message}", file=sys.stderr)
    for line in report.get("flagged") or []:
        print(f"[{agent_name}]   unverified: {line[:300]}", file=sys.stderr)
    if tid and not str(tid).startswith("msg-"):
        _aimeat_call(
            agent_name,
            "aimeat_task_event",
            {"task_id": tid, "type": "verification", "message": message, "details": report},
            quiet=True,
        )


def _keep_verify_report_out(agent_name: str, tid: str | None, verify_task: Any) -> None:
    """Make the verify task's callback keep its report -- verdict line, [unverified] marks -- out of
    everything after it (crewaimeat.verify_report).

    The OUTERMOST link, so its order is fixed: the report goes to the run log and the task's
    `verification` event first; then the chain below runs -- the publish, whose cleaner strips the report
    from what is published, and the score link, which still reads the score from the raw text; then the
    output itself is replaced by the clean text, which is what the finalize step and the kickoff result
    carry, so no later step puts the report back.
    """
    inner = _chain(agent_name, getattr(verify_task, "callback", None), "deliverable publish chain", critical=True)

    def _cb(out) -> None:
        raw = getattr(out, "raw", None) or str(out)
        clean, report = split_verify(raw)
        if report and not clean.strip():
            # THE REVIEWER REMOVED EVERYTHING. Measured 2026-10-02 on a hosted place: asked for a new
            # agent, the concierge proposed one, and the reviewer struck the whole reply as "invented
            # specifics (agent name, schedule, timezone, output format)" -- the proposal's own authorship,
            # not claims about sources -- leaving the verdict line as the customer's answer. WRITTEN beats
            # EMPTY: the author's reply stands, published as it was, and the report says what happened.
            author = _author_reply(verify_task)
            if author.strip():
                report["verdict"] += " | the reviewer left nothing; the author's reply was kept as it was"
                _record_verify_report(agent_name, tid, report)
                print(f"[{agent_name}] verify pass removed the whole reply; keeping the author's", file=sys.stderr)
                try:
                    out.raw = author
                except Exception as exc:  # noqa: BLE001
                    print(f"[{agent_name}] could not restore the author's reply in place: {exc}", file=sys.stderr)
                inner(out)  # critical: publishes the author's reply (the cleaner finds no verdict in it)
                return
        if report:
            _record_verify_report(agent_name, tid, report)
        inner(out)  # critical: the publish sits behind this link
        if report and clean.strip():
            try:
                out.raw = clean
            except Exception as exc:  # noqa: BLE001 -- the published copy is already clean
                print(f"[{agent_name}] could not clean the task output in place: {exc}", file=sys.stderr)

    verify_task.callback = _cb


def _author_reply(verify_task: Any) -> str:
    """The deliverable as the crew wrote it before the reviewer: the output of the last task in the
    verify task's context. "" when there is none to read."""
    for prev in reversed(list(getattr(verify_task, "context", None) or [])):
        output = getattr(prev, "output", None)
        text = getattr(output, "raw", None) if output is not None else None
        if text is None and output is not None:
            text = str(output)
        if text and str(text).strip():
            return str(text)
    return ""


def _write_verify_stat(agent_name: str, tid: str | None, output_text: str, dimension: str) -> None:
    """Parse the factcheck Reviewer's score line and write it as the agent's OWN introspection under
    agents.<agent>.statistics.custom.<short>.verify (owner-visible). This is a SELF assessment of the
    crew's own deliverable — under AIMEAT's Quality-tab contract an agent cannot rate itself via the
    rate endpoint (self-rating → 403), so the self-verify is kept as internal data, not a reputation
    rating. Source-grounded faithfulness (Reviewer checked the deliverable vs its context inputs) —
    validated by POC v2. Best-effort; no-op if no score line. Inter-agent reputation ratings come from
    the coordinator rating its workers (workflow.py _judge_and_rate -> POST /tasks/:id/rate)."""
    m = _VERIFY_SCORE_RE.search(output_text or "")
    if not m:
        return
    score = int(m.group(1))
    um = _VERIFY_UNSUP_RE.search(output_text or "")
    unsupported = int(um.group(1)) if um else None
    short = (tid or "manual").split("-", 1)[0]
    # Single-segment custom key (agents.<agent>.statistics.custom.<name>) so the Quality tab's Custom
    # Metrics renders it; it holds the LATEST self-verify (the per-task reputation history lives on the
    # rate endpoint). `task` keeps it traceable to the run.
    res = _aimeat_call(
        agent_name,
        "aimeat_memory_write",
        {
            "key": f"{agent_key(agent_name)}.statistics.custom.self_verify",
            "value": {
                "score": score,
                "by": agent_name,
                "role": "self-verify",
                "dimension": dimension,
                "unsupported": unsupported,
                "task": short,
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            },
            "visibility": "public",  # like other statistics.* keys, so the Quality "Custom Metrics" tab renders it
        },
    )
    print(
        f"[{agent_name}] self-verify score {score}/5 (unsupported={unsupported}, dim={dimension}) -> statistics.custom.self_verify: {bool(res)}",
        file=sys.stderr,
    )


def _publish_selection_rollup(agent_name: str, owner: str | None = None, _state: dict | None = None) -> None:
    """Publish the agent's OWN field-reputation rollup to its PUBLIC memory key
    agents.<agent>.statistics.custom.selection — the live-score key a coordinator's discover_crews reads.

    The node aggregates real task ratings at GET /v1/agents/:agent/statistics, but that route is
    owner-only — a coordinator's agent token 403s on a PEER's stats. An agent CAN read its OWN stats,
    so each crew self-publishes its rollup to public memory, where any same-owner coordinator can read it
    (memory_read_public). Without this writer the selection key never exists and discover_crews shows
    '[no reputation yet]' forever. Normalizes avgStars (0-5) -> 0-1 and carries the node's confidence.
    Best-effort; never raises."""
    try:
        # P3 (aimeat-crewai 0.7.0): read the agent's OWN stats over the TUNNEL TOOL instead of a direct
        # owner-only GET /v1/agents/:name/statistics — it rides the open WS (no separate connection).
        # _aimeat_call returns the envelope's data (performance + reviews). quiet: an agent with no stats
        # yet (or not registered on this node) returns NOT_FOUND — that is an EXPECTED "no reputation yet",
        # not a fault to spam every ~10 min idle cycle (it just leaves the selection key absent).
        data = _aimeat_call(agent_name, "aimeat_agent_statistics", {}, quiet=True)
        reviews = (data.get("reviews") or {}) if isinstance(data, dict) else {}
        overall = reviews.get("overall") or {}
        n = overall.get("n") or 0
        avg = overall.get("avgStars")
        if not n or avg is None:
            return  # nothing rated yet — leave the key absent so discovery shows "[no reputation yet]"
        byctx = reviews.get("byContext") or {}
        ctx = max(byctx, key=lambda c: (byctx.get(c) or {}).get("n", 0)) if byctx else "overall"
        low = (byctx.get(ctx) or {}).get("lowConfidence", n < 3)
        value = {
            "context": ctx,
            "normalized": round(avg / 5.0, 2),
            "n": n,
            "confident": (not low),
            "avg_stars": avg,
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        # CONDITIONAL write: only publish when the SCORE actually moved. The ts always differs, so compare
        # just the score fields against the last publish — an idle agent whose reputation hasn't changed
        # skips the memory write entirely (the common case), so the only periodic cost is the stats GET.
        sig = {k: value[k] for k in ("context", "normalized", "n", "confident", "avg_stars")}
        if _state is not None and _state.get("sig") == sig:
            return  # unchanged since last publish — skip the write
        if _state is not None:
            _state["sig"] = sig
        _aimeat_call(
            agent_name,
            "aimeat_memory_write",
            {"key": f"{agent_key(agent_name)}.statistics.custom.selection", "value": value, "visibility": "public"},
        )
        print(f"[{agent_name}] published field-reputation rollup -> selection {value}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 — reputation publish is best-effort; never break the daemon
        print(f"[{agent_name}] selection-rollup publish skipped: {exc}", file=sys.stderr)


def _eval_ctx(eval_info: dict | None) -> dict:
    """Build the evaluation-context record {model, temperature, nature, tokens_*} for a run.

    Captures the actual LLM the deliverable was produced with (model + temperature from the run's
    LLM) and the token usage (crew.usage_metrics, read via a mutable holder so it is populated by
    kickoff). This is the eval-params payload AIMEAT's rate endpoint stores in rating.metadata, and
    a coordinator reads the worker's copy to attribute a rating to the right model/cost — crew-run
    level (not per-claim). Returns {} when nothing is known."""
    if not eval_info:
        return {}
    ctx: dict = {}
    if eval_info.get("model"):
        ctx["model"] = eval_info["model"]
    # WHO ANSWERED, beside what was configured. A profile is a chain that falls through to its next
    # endpoint on a failure, and on the node road the node picks the model, so the configured id can be
    # the wrong one. A hosted reply with broken words (2026-10-02) could not be traced to the model that
    # wrote it. Read here because this runs at publish, straight after the deliverable's own last call.
    if eval_info.get("llm") is not None:
        from crewaimeat.llm import resolved_model, resolved_provider

        served = resolved_model(eval_info["llm"])
        if served and served != ctx.get("model"):
            ctx["served_model"] = served
        if resolved_provider():
            ctx["served_provider"] = resolved_provider()
    if eval_info.get("temperature") is not None:
        ctx["temperature"] = eval_info["temperature"]
    if eval_info.get("nature"):
        ctx["nature"] = eval_info["nature"]
    if eval_info.get("task"):
        ctx["task"] = eval_info["task"]
    crew = (eval_info.get("crew_holder") or {}).get("crew")
    um = None
    if crew is not None:
        # crew.usage_metrics (the field) is None until kickoff FINISHES, but this callback runs
        # mid-kickoff — so aggregate live from the agents' LLMs instead (token usage accrues there
        # as the run proceeds). Falls back to the field if the live call is unavailable.
        try:
            um = crew.calculate_usage_metrics()
        except Exception:  # noqa: BLE001
            um = getattr(crew, "usage_metrics", None)
    if um is not None:
        for src, dst in (
            ("prompt_tokens", "tokens_in"),
            ("completion_tokens", "tokens_out"),
            ("total_tokens", "tokens_total"),
        ):
            v = getattr(um, src, None)
            if v:  # skip None/0 — a real run has nonzero tokens by publish time
                ctx[dst] = v
    return ctx


def _run_refusals(agent_name: str, since: str) -> list[dict] | None:
    """What this agent was refused at or after `since`: the node's list plus its own calls' answers."""
    from crewaimeat.lifecycle import refusals_of_this_run

    return refusals_of_this_run(_node_refusals(agent_name, since), agent_name, since)


def _node_refusals(agent_name: str, since: str) -> list[dict] | None:
    """What the node refused this agent for a missing permission at or after `since`, still unresolved.

    [] when there were none, and ALSO when the route answers 404: it arrived in aimeat-protocol
    4edff2d9d, and a node running an older release has no such door. That is "no refusals known", not a
    failure -- the run is completed exactly as it was before this check existed. None when the node could
    not be asked at all (no daemon, a dropped tunnel, any other answer): the caller completes the task and
    says on it that the check did not happen, rather than guessing either way.

    The route is owner-or-self, so the agent reads its own refusals with its own credential. The path
    takes the bare NAME (`/v1/agents/:name/...` is scoped by the caller the header names); the header
    carries whatever identity `_aimeat_rest` was handed.
    """
    from urllib.parse import quote

    path = f"{agent_route(agent_name)}/refusals?since={quote(since, safe='')}"
    res = _aimeat_rest(agent_name, "GET", path, retries=2, return_error=True)
    if res is None:
        return None
    if isinstance(res, dict) and res.get("ok") is False:
        if res.get("http_status") == 404:
            return []
        return None
    items = res.get("refusals") if isinstance(res, dict) else None
    if not isinstance(items, list):
        return None
    return [r for r in items if isinstance(r, dict)]


def _on_daemon_error(exc: BaseException) -> None:
    """The package's `on_error`: a crash it already printed and already failed the task for, OR a run it
    found refused after the kickoff (aimeat-crewai 0.31.0, NodeRefusedDuringRun).

    Most refused runs never reach here -- lifecycle.complete_callback fails them first, INSIDE the
    kickoff. This catches the ones that do not go through that callback: a message task, a crew whose
    finalize never ran. Recording it is what lets run_once exit 3, because the package swallows the
    exception to keep the daemon alive and nothing else carries it out of the cycle.
    """
    try:
        from aimeat_crewai.daemon import NodeRefusedDuringRun
    except ImportError:  # below 0.31.0 there is no such exception, so nothing here can be one
        return
    if isinstance(exc, NodeRefusedDuringRun):
        from crewaimeat.lifecycle import note_refused

        note_refused("(found after the kickoff)", str(exc))


def _lifecycle_callbacks():
    from crewaimeat.lifecycle import LifecycleCallbacks

    return LifecycleCallbacks(
        _aimeat_call,
        _eval_ctx,
        _mark_todos_done,
        _RUN_DELIVERABLE_KEYS,
        refusals=_run_refusals,
        run_models=_RUN_MODELS,
    )


def _make_publish_cb(
    agent_name: str,
    primary_key: str,
    shared_key: str | None = None,
    tag: str | None = None,
    eval_info: dict | None = None,
    task_id: str | None = None,
    clean: Callable[[str], str] | None = None,
    offer_id: str | None = None,
):
    """Compatibility entry point for deterministic task lifecycle callbacks.

    A deliverable that was published is also what an offer's sample is read from, so the agent is noted
    for `_refresh_offer_sample`, which runs after the run, off the task's path."""
    publish = _lifecycle_callbacks().publish_callback(
        agent_name, primary_key, shared_key, tag, eval_info, task_id, clean, offer_id
    )

    def _cb(out):
        publish(out)
        _SAMPLE_STALE.add(agent_name)

    return _cb


# Agents whose latest deliverable is newer than the sample their offers carry (`_refresh_offer_sample`).
_SAMPLE_STALE: set[str] = set()


def _offer_meta(spec: CrewSpec) -> tuple[bool, dict | None]:
    """Whether this agent publishes offers, and the inline offer when it is a forged crew's one."""
    if spec.offer:
        return True, spec.offer
    from crewaimeat.offers import CREW_AGENTS, PILOT_AGENTS

    return spec.agent_name in CREW_AGENTS or spec.agent_name in PILOT_AGENTS, None


def _refresh_offer_sample(spec: CrewSpec) -> None:
    """After a run published a deliverable: put the new sample on the agent's offers, when it differs
    from what the node holds (offers.refresh_sample). Best-effort: a sample is never a reason to fail."""
    if spec.agent_name not in _SAMPLE_STALE:
        return
    _SAMPLE_STALE.discard(spec.agent_name)
    try:
        has, meta = _offer_meta(spec)
        if has:
            from crewaimeat.offers import refresh_sample

            print(
                f"[{spec.agent_name}] offer sample after the run: {refresh_sample(spec.agent_name, meta)}",
                file=sys.stderr,
            )
    except Exception as exc:  # noqa: BLE001
        print(f"[{spec.agent_name}] offer sample refresh skipped ({exc!r})", file=sys.stderr)


def _resolve_offer(agent_name: str, task: dict) -> dict | None:
    """OFFER TASK SHAPE (Offers handover v3): a task ordered from the Offers surface carries
    ONLY the user's request in title/description; the offer travels structurally in scope
    (kind='offer', offer_id, offer_title). Resolve the agent's OWN offer descriptor from its
    published offers doc so build_domain can pick the right mode — the offer's ask/example is
    NEVER re-fed as the request (that made agents treat their boilerplate as the ask)."""
    raw_scope = task.get("scope") or []
    if isinstance(raw_scope, dict):
        scope = raw_scope
    else:
        scope = {s.get("name"): s.get("value") for s in raw_scope if isinstance(s, dict)}
    if scope.get("kind") != "offer":
        return None
    oid = str(scope.get("offer_id") or "")
    doc = _aimeat_call(agent_name, "aimeat_memory_read", {"key": f"{agent_key(agent_name)}.offers"}) or {}
    val = doc.get("value") if isinstance(doc, dict) else None
    for o in (val or {}).get("offers") or []:
        if o.get("id") == oid:
            print(f"[{agent_name}] offer task: fulfilling offer '{oid}'", file=sys.stderr)
            return o
    print(
        f"[{agent_name}] offer task: offer_id {oid!r} not found in published offers — running on the raw request",
        file=sys.stderr,
    )
    return {"id": oid, "title": str(scope.get("offer_title") or oid)}


def _mark_todos_done(agent_name: str, tid: str) -> None:
    """Deterministically mark every still-open todo of task `tid` DONE — in code, not via the LLM.

    aimeat_task_todo works only while the task is ACTIVE, so this must run BEFORE aimeat_task_complete
    (its caller places it there). Marking todos was previously the LLM finalize task's only job, and it
    proved unreliable: a weak or slow model routinely replies "done" without ever calling the tool, so
    the task got completed by the deterministic callback while its todos stayed `pending` — the task
    reads Done but shows 0/1 (bit us 2026-07-07, image-maker). Completing a task already asserts the whole
    task is done, so flipping its open todos to done is the consistent, correct close. Sequential +
    read-after-write, fail-LOUD but never fatal (a todo hiccup must not block completion). Terminal
    statuses (done/failed/skipped) are left as the crew set them."""
    got = _aimeat_call(agent_name, "aimeat_task_get", {"task_id": tid}) or {}
    task = got.get("task") if isinstance(got.get("task"), dict) else got
    todos = (task or {}).get("todos") or []
    open_ids = [td.get("id") for td in todos if td.get("id") and td.get("status") not in ("done", "failed", "skipped")]
    for tdid in open_ids:
        res = _aimeat_call(agent_name, "aimeat_task_todo", {"task_id": tid, "todo_id": tdid, "status": "done"})
        print(
            f"[{agent_name}] finalize: mark todo {tdid} done on {tid}: {bool(res)}"
            + ("" if res else "  <-- WARN: todo write failed (task still completes)"),
            file=sys.stderr,
        )


# --------------------------------------------------------------------------- #
# Run-scoped deliverable keys — where a crew's REAL output landed, when that is not the scaffold's
# derived crews.<agent>.<task>.latest_output. A pipeline that writes a contract key (the workflow
# blueprint's key, e.g. julkaisu.<ref>.linkedin) records it here; the finalize callback then names
# THAT key as the task's `deliverable_key`. Without it a task completes pointing at the wrapper's
# prose instead of the deliverable the workflow's success_signal reads — the Inbox and the run view
# would show the report, not the piece. Keyed by task_id, mirroring author_tool's verify verdicts.
# --------------------------------------------------------------------------- #
_RUN_DELIVERABLE_KEYS: dict[str, str] = {}
# task id -> the model (and provider) that served the run's deliverable; lifecycle.LifecycleCallbacks.
_RUN_MODELS: dict[str, dict] = {}


def record_deliverable_key(task_id: str | None, key: str) -> None:
    """Record the memory key a run actually wrote, so completion points at it."""
    if task_id and key:
        _RUN_DELIVERABLE_KEYS[task_id] = key


def get_deliverable_key(task_id: str | None) -> str | None:
    """The recorded deliverable key for a task, or None (then the derived key stands)."""
    return _RUN_DELIVERABLE_KEYS.get(task_id or "")


def reset_deliverable_key(task_id: str | None) -> None:
    """Start a clean slate for a task (called when its pipeline tools are built)."""
    if task_id:
        _RUN_DELIVERABLE_KEYS.pop(task_id, None)


def _make_complete_cb(
    agent_name: str,
    tid: str,
    mem_key: str | None = None,
    require_verify: bool = False,
    owner: str | None = None,
    auto_revert: bool = False,
    since: str | None = None,
):
    """Compatibility entry point for deterministic task lifecycle callbacks. `since` is the run's start:
    with it, a run the node refused is failed instead of completed (lifecycle.complete_callback)."""
    return _lifecycle_callbacks().complete_callback(
        agent_name, tid, mem_key, require_verify, owner, auto_revert, since=since
    )


# The node's own limit on one owner-chat message (aimeat_message_send `content`, maxLength 200000).
MESSAGE_MAX_CHARS = 200_000
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _reply_text(out: Any, last_task: Any = None) -> str:
    """The text of a run's deliverable as the reader gets it: the last domain task's output after its
    callbacks ran (which keeps the verify report out of it), else what the run returned."""
    output = getattr(last_task, "output", None) if last_task is not None else None
    text = getattr(output, "raw", None) if output is not None else None
    if not text:
        text = getattr(out, "raw", None) if not isinstance(out, str) else out
    return str(text if text is not None else (out or ""))


def _message_reply(text: str, mem_key: str) -> str:
    """The reply to a message: the deliverable itself. Only one longer than the node takes in a message
    is cut, at the node's own limit, and then it says where the whole of it is."""
    text = text.strip()
    if not text:
        return f"The run finished without a result, so nothing was written to `{mem_key}`."
    if len(text) <= MESSAGE_MAX_CHARS:
        return text
    tail = f"\n\n…the whole result is in memory under `{mem_key}`."
    return text[: MESSAGE_MAX_CHARS - len(tail)] + tail


def _message_reply_cb(
    agent_name: str, mem_key: str, original: dict, last_task: Any, model: str | None, tool_limits: Any = None
) -> Callable[[Any], None]:
    """The close of a run that came as an owner-chat MESSAGE: reply in the message's own thread with the
    deliverable, in code.

    It used to be the liaison's task, "reply with a short summary of what was done", which was one model
    call carrying the liaison's whole tool list to restate a result already in hand (Jouni's decision
    2026-12-12, spec doc-mxjmoayizfx0 Q3). The deliverable is already in memory under `mem_key` (the last
    task's publish callback), so only the reply is left. A reply the node does not take fails the run
    loudly: an unanswered message and an answered one must not look alike."""

    def _cb(out: Any) -> None:
        text = _reply_text(out, last_task)
        if tool_limits is not None:
            text = tool_limits.under(text)
        payload: dict = {"content": _message_reply(text, mem_key)}
        thread = str((original or {}).get("thread_id") or "")
        if _UUID.match(thread):
            payload["thread_id"] = thread
        written_by_model = not isinstance(out, str)
        payload["ai_provenance"] = (
            {"level": "ai-generated", **({"model": model} if model else {})}
            if written_by_model
            else {"level": "machine", "notes": "answered in code (CrewSpec.on_task), no model call"}
        )
        if _aimeat_call(agent_name, "aimeat_message_send", payload) is None:
            raise RuntimeError(f"the reply to message {(original or {}).get('id')} was not delivered")
        print(
            f"[{agent_name}] replied to message {(original or {}).get('id')} in code ({len(text)} chars)",
            file=sys.stderr,
        )

    return _cb


# README directives, expanded at publish time:
#   [[FIGLET]["text"]] / [[FIGLET:font]["text"]] -> deterministic ASCII-art (pyfiglet)
#   [[LLM]["prompt"]]                            -> the LLM's response to that prompt
_FIGLET_DIRECTIVE = re.compile(r"\[\[FIGLET(?::([\w-]+))?\]\[(.*?)\]\]", re.DOTALL)
_LLM_DIRECTIVE = re.compile(r"\[\[LLM\]\[(.*?)\]\]", re.DOTALL)
# [[AVAILABLE_COMMANDS][]] -> a table rendered from the crew's `commands` list (single source).
_AVAILABLE_COMMANDS_DIRECTIVE = re.compile(r"\[\[AVAILABLE_COMMANDS\]\[(.*?)\]\]", re.DOTALL)


def _unquote(s: str) -> str:
    return s.strip().strip('"').strip("'").strip()


def _render_commands(commands: list[dict] | None) -> str:
    """Render the commands list as a markdown table for the README."""
    if not commands:
        return "_No commands declared._"
    rows = "\n".join(f"| `{c.get('name', '')}` | {c.get('description', '')} |" for c in commands)
    return "| Command | Description |\n| --- | --- |\n" + rows


def _humanize_name(agent_name: str) -> str:
    """'jingle-writer' -> 'Jingle Writer' for a friendly README title."""
    return re.sub(r"[-_]+", " ", agent_name).strip().title() or agent_name


def _default_readme(agent_name: str) -> str:
    """A sensible README for a crew whose author did not supply one (e.g. crew-forge builds).

    Deterministic: a FIGLET logo of the name, a one-line description, how to task it, and the
    command table (empty-safe). Keeps every generated crew's README tab from being blank — the
    same shape the hand-written crews use, just generic where they are specific.
    """
    title = _humanize_name(agent_name)
    return (
        f'[[FIGLET:slant]["{title}"]]\n\n'
        f"# {agent_name}\n\n"
        "A task-runner crew on the AIMEAT scaffold (crewaimeat). Queue it a goal and it runs the "
        "work, then publishes the finished result to its memory.\n\n"
        "## How to task me\n"
        "Open the **Tasks** tab, choose **+ New Task**, and describe what you want in plain "
        "language. I take it from there and post the deliverable when it is done.\n\n"
        "## Commands\n"
        "[[AVAILABLE_COMMANDS][]]\n"
    )


def _figlet_repl(m: re.Match[str]) -> str:
    """Render [[FIGLET[:font]]["text"]] to ASCII-art wrapped in a code fence (monospace)."""
    font = m.group(1) or "standard"
    text = _unquote(m.group(2))
    if not text:
        return ""
    try:
        from pyfiglet import figlet_format

        art = figlet_format(text, font=font).rstrip("\n")
        return f"```\n{art}\n```"
    except Exception as exc:  # noqa: BLE001 — unknown font / pyfiglet missing
        return f"[[FIGLET directive failed: {exc}]]"


def _expand_readme(text: str, llm: Any, commands: list[dict] | None = None) -> str:
    """Expand README directives. Deterministic ones (FIGLET, AVAILABLE_COMMANDS) first, then LLM.

    Lets a README stay dynamic (a generated logo, the live command list, an LLM-written tagline)
    while the rest is plain markdown. A directive whose expansion fails is left as a visible
    marker, never crashes.
    """
    text = _FIGLET_DIRECTIVE.sub(_figlet_repl, text)
    text = _AVAILABLE_COMMANDS_DIRECTIVE.sub(lambda _m: _render_commands(commands), text)

    def _repl(m: re.Match[str]) -> str:
        prompt = _unquote(m.group(1))
        if not prompt:
            return ""
        try:
            out = llm.call(
                [
                    {
                        "role": "system",
                        "content": (
                            "Output ONLY the requested content (e.g. the raw ASCII art or text). "
                            "No explanation, no preamble, no surrounding code fences unless asked."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ]
            )
            return (out or "").strip("\n")
        except Exception as exc:  # noqa: BLE001
            return f"[[LLM directive failed: {exc}]]"

    return _LLM_DIRECTIVE.sub(_repl, text)


# Task-nature gate: classify fact vs creative -> cooler/hotter temperature + grounding + verify mode.
_NATURE_TEMP = {"fact": 0.15, "creative": 0.7, "mixed": 0.4}
_NATURE_CREATIVE_HINTS = (
    "joke",
    "jingle",
    "poem",
    "story",
    "funny",
    "slogan",
    "tagline",
    "brainstorm",
    "song",
    "vitsi",
    "runo",
    "laulu",
    "hauska",
    "tarina",
)
# NO STOCK PHRASE. This rule used to dictate the words "ei julkista tietoa löytynyt" / "not found", and
# the concierge opened a customer's reply with exactly "Ei julkista tietoa löytynyt." before proposing
# the agent they asked for (hosted place, 2026-10-02): a request to make something has no fact to find,
# and a tool's wording is not an answer. The rule now asks for honesty in the deliverable's own words,
# about a specific the deliverable actually makes a claim on, and never as its opening line.
_GROUNDING_RULE = (
    "GROUNDING (this work involves factual claims): state only what your sources/inputs actually support. If you "
    "cannot confirm a specific (name, number, date, organisation) from a source, leave it out or say in your own "
    "words, in the language of the reply and at the place where it would have stood, that it is not confirmed — "
    "do NOT invent estimate-ranges, and NEVER attach a citation to anything you did not actually find. Never "
    "present an invented specific as a verified fact. This is about claims you make; what you create or propose "
    "for the person (a plan, a name, a schedule) needs no such note, and a reply never opens with one."
)


def _classify_task_nature(prompt: str, llm: Any) -> dict:
    """Classify a task as fact | creative | mixed and derive its temperature, grounding and verify
    mode. One cheap LLM call with a deterministic keyword fallback. fact -> cool (~0.15, not 0) +
    grounded + faithfulness verify; creative -> warm (~0.7) + free; mixed -> in between."""
    text = (prompt or "").lower()
    nature = "creative" if any(k in text for k in _NATURE_CREATIVE_HINTS) else "fact"
    try:
        reply = (
            (
                llm.call(
                    [
                        {
                            "role": "user",
                            "content": (
                                "Classify this task as exactly ONE word — 'fact' (needs verifiable facts, real entities, "
                                "data, sources), 'creative' (invent/entertain, nothing to fact-check), or 'mixed'. Reply "
                                "with ONLY the one word.\n\nTask:\n" + (prompt or "")[:1500]
                            ),
                        }
                    ]
                )
                or ""
            )
            .strip()
            .lower()
        )
        for n in ("mixed", "creative", "fact"):
            if n in reply:
                nature = n
                break
    except Exception:  # noqa: BLE001
        pass
    return {
        "nature": nature,
        "temperature": _NATURE_TEMP[nature],
        "ground": nature in ("fact", "mixed"),
        "verify": "factcheck" if nature in ("fact", "mixed") else "off",
    }


def _verify_mode_for(verify_mode: str | None, task_count: int, agent_name: str) -> str | None:
    """The review the crew can actually run: a FACT-CHECK NEEDS CONTRIBUTIONS.

    The factcheck reviewer checks the deliverable against the outputs of the tasks before it. With ONE
    task those are the deliverable itself, and what the agent learned from its TOOLS (a workspace it
    read, the address a proposal returned) is in no contribution at all -- so every specific reads as
    invented. Measured 2026-10-02 on a hosted place, and again here on the same Finnish request: the
    concierge proposed an agent, and the reviewer struck the workspace name, the schedule and the approval
    link as "not in the contributions"; on the hosted place it struck everything, and the customer was
    answered with the verdict line. The goal review ("does it answer the goal; return it verbatim if
    so") is the one that has something to check a single task against.
    """
    if verify_mode == "factcheck" and task_count < 2:
        print(
            f"[{agent_name}] verify=factcheck has no contributions to check a single task against; "
            "reviewing against the goal instead",
            file=sys.stderr,
        )
        return "on"
    return verify_mode


# What every crew's liaison is shown beside the package's own list (DAEMON_DEFAULT_TOOL_FILTER, 25 tools
# for onboarding, tasks, memory, knowledge and the owner's messages). Composed HERE and not in
# aimeat-crewai, so it reaches the fleet with this repository and waits for no release of the package.
#
# WHY THESE FIVE. The node's catalogue has about 430 tools and the liaison's model saw 25 of them, so
# everything else needed a Python wrapper written here first (58 distinct tools had one by 2026-10-12)
# and what nobody had wrapped could not be done at all. An owner's attached MCP servers were the
# sharpest case: made for their agents, and no agent here could list one (owner, 2026-10-12).
#   aimeat_discover   finds what exists on the node, across every kind of content, in one call
#   aimeat_invoke     runs any other node tool by name: the door to the rest of the catalogue
#   aimeat_mcp_list / _tools / _call   the MCP servers the owner attached to their node
# The node decides each call by the agent's permissions; being shown a tool grants nothing.
#
# WHOSE MODEL THIS REACHES. The liaison's, and the liaison acts in three places: the plan of a task
# that waits for a person (PROPOSE of an agent that is not a task-runner), the close of a run that came
# as a message (it writes the result and replies), and wherever a crew's agents delegate to it. The
# agents that do a crew's WORK take their tools from the crew, not from this list: for them the
# attached servers are the tool id `mcp` (crewaimeat.mcp_tools).
#
# The list stays short on purpose: the whole catalogue is 1.56 M characters of schema and overflowed
# model adapters, which is why the package filters at all. Measured against aimeat 3.26.1 (o200k): the
# default 25 are 18 539 tokens as the model is sent them, and these five add 2 407. It is sent on
# every call the liaison's model makes.
#
# aimeat-crewai 0.35.0 put the same five in DAEMON_DEFAULT_TOOL_FILTER (30 names), and loads them only
# where the connector offers them -- but only for a daemon that passes NO filter. This one passes its
# own, which the package requires in full, so leaving out what a connector lacks stays our job.
LIAISON_EXTRA_TOOLS: tuple[str, ...] = (
    "aimeat_discover",
    "aimeat_invoke",
    "aimeat_mcp_list",
    "aimeat_mcp_tools",
    "aimeat_mcp_call",
)

# What a start may go without: the extras above, and every tool the package itself loads only when the
# connector offers it (DAEMON_TOOLS_IF_OFFERED). The package drops those for a daemon that passes no
# filter; this one passes its own, which the package requires in full. aimeat-crewai 0.38.0 added
# aimeat_goal_get and aimeat_goal_work to its default list, connector 4.1.2 does not offer them, and on
# 2026-10-31 every crew in the fleet stopped at start ("tool_filter requested tools that the MCP server
# did not expose") until this read the package's own list of optional tools.
_DROPPABLE_TOOLS: tuple[str, ...] = (
    *LIAISON_EXTRA_TOOLS,
    *(t for t in DAEMON_TOOLS_IF_OFFERED if t not in LIAISON_EXTRA_TOOLS),
)


# What the package's list carries and this liaison is never shown, because crewaimeat does it in code.
# aimeat-crewai 0.44.0 put `aimeat_hello_test` in its default list and tells the liaison's model to take
# the capability test when the onboarding step is pending. Here the test is taken by
# crewaimeat.capability_test, once, at the start that drove Hello Integration, and the node counts each
# try: a liaison that also held the tool could take it again in any run its model plays a part in.
_TAKEN_IN_CODE: tuple[str, ...] = ("aimeat_hello_test",)


def _liaison_tool_filter(without: Iterable[str] = ()) -> tuple[str, ...]:
    """The daemon liaison's MCP tool allowlist: the package's default list, less _TAKEN_IN_CODE, plus
    LIAISON_EXTRA_TOOLS.

    `without` names extras to leave out, for a connector that does not expose them (see
    `_extras_not_exposed`). An extra is left out also where the package's own list carries it (0.35.0
    on); any other name of that list is never cut here.
    """
    gone = set(without) & set(_DROPPABLE_TOOLS)
    base = tuple(t for t in DAEMON_DEFAULT_TOOL_FILTER if t not in gone and t not in _TAKEN_IN_CODE)
    return (*base, *(t for t in LIAISON_EXTRA_TOOLS if t not in gone and t not in base))


def _extras_not_exposed(exc: BaseException, tool_filter: Iterable[str]) -> list[str]:
    """The LIAISON_EXTRA_TOOLS in `tool_filter` that the liaison's refusal `exc` names as not exposed.

    aimeat_crewai's liaison raises when a filter names a tool the connector did not offer, and that
    ends the crew at start. For the package's own list that is right: a crew cannot work without its
    task tools. For an extra it is not: a connector older than a tool, or one that offers a tool only
    to an agent permitted to use it, must cost that one tool and nothing else. The message lists what
    was asked for and missing first and everything available after it, so only the first part is read.
    """
    asked_and_missing = str(exc).split("Available:", 1)[0]
    if "did not expose" not in asked_and_missing:
        return []
    current = set(tool_filter)
    return [t for t in _DROPPABLE_TOOLS if t in current and f"'{t}'" in asked_and_missing]


def _valid_chat_commands(cmds) -> list[dict]:
    """Normalise + validate a chat-command list to the dev's public schema. Keeps only well-formed entries
    (need a charset-safe `id`); coerces param types to {text,number,select}; caps the count. Fail-soft —
    junk is dropped, never raised, so a generated palette can't break startup."""
    out: list[dict] = []
    for c in cmds or []:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "").strip()
        if not re.fullmatch(r"[a-z0-9_-]+", cid):
            continue
        cmd = {
            "id": cid,
            "label": str(c.get("label") or cid),
            "description": str(c.get("description") or ""),
            "template": str(c.get("template") or ""),
        }
        params: list[dict] = []
        for p in c.get("params") or []:
            if not isinstance(p, dict) or not p.get("name"):
                continue
            ptype = p.get("type") if p.get("type") in ("text", "number", "select") else "text"
            pp: dict = {"name": str(p["name"]), "type": ptype, "required": bool(p.get("required", False))}
            if p.get("placeholder"):
                pp["placeholder"] = str(p["placeholder"])
            if p.get("default") is not None:
                pp["default"] = str(p["default"])
            if ptype == "select" and isinstance(p.get("options"), list):
                pp["options"] = [str(o) for o in p["options"]]
            params.append(pp)
        if params:
            cmd["params"] = params
        out.append(cmd)
    return out[:24]


def _publish_readme(agent_name: str, readme_md: str, commands: list[dict] | None = None) -> None:
    """Expand README directives (once per content change) and publish to memory.

    Writes the expanded markdown to agents.<agent>.readme (owner-visible) for the README
    tab. A local cache keyed by a hash of the source (README + commands) means the LLM only
    runs when the content actually changes — so watchdog restarts don't re-bill or reshuffle it.
    """
    cache_seed = readme_md + "\n\x00" + json.dumps(commands or [], sort_keys=True)
    src_hash = hashlib.sha256(cache_seed.encode("utf-8")).hexdigest()
    cache_dir = Path.cwd() / "logs" / ".readme_cache"
    body_file = cache_dir / f"{agent_file_stem(agent_name)}.md"
    hash_file = cache_dir / f"{agent_file_stem(agent_name)}.hash"

    expanded: str | None = None
    if hash_file.is_file() and body_file.is_file() and hash_file.read_text(encoding="utf-8").strip() == src_hash:
        expanded = body_file.read_text(encoding="utf-8")  # unchanged -> reuse, no LLM call
    if expanded is None:
        # The model is chosen only if an [[LLM]] directive asks it something (llm.DeferredLLM).
        from crewaimeat.llm import DeferredLLM

        readme_llm = DeferredLLM(lambda: get_llm(for_tool_use=False, agent_name=agent_name), "README model")
        expanded = _expand_readme(readme_md, readme_llm, commands)
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            body_file.write_text(expanded, encoding="utf-8")
            hash_file.write_text(src_hash, encoding="utf-8")
        except OSError as exc:
            print(f"[{agent_name}] README cache write failed: {exc}; publishing without cache", file=sys.stderr)

    # WRITTEN ONLY WHEN IT CHANGED: the node keeps a memory record until it is overwritten, and nothing
    # reads when it was written (crewaimeat.published). A write the node did not take is not remembered.
    from crewaimeat import published

    payload = {"key": f"{agent_key(agent_name)}.readme", "value": expanded, "visibility": "owner"}
    if published.unchanged(agent_name, "readme", payload):
        print(f"[{agent_name}] README unchanged on the node ({agent_key(agent_name)}.readme)", file=sys.stderr)
        return
    res = _aimeat_call(agent_name, "aimeat_memory_write", payload)
    if published.accepted(res):
        published.remember(agent_name, "readme", payload)
    print(f"[{agent_name}] published README to {agent_key(agent_name)}.readme: {bool(res)}", file=sys.stderr)


def _validate_capabilities(agent_name: str, payload: dict) -> None:
    """Reject a malformed capabilities payload BEFORE it reaches the node. Raises ValueError.

    The contract (fleet_identity.py, CrewSpec.capabilities):
      technical  list of {"name": str, "type": "mcp"|"skill"|"tool"}
      domain     list of str   (free phrases; ':' and '@' allowed, e.g. "consumes:ledger-request")
      languages  list of str
    The check itself is `crew_def.capability_errors`, which a definition's validate runs too.

    Why this raises instead of warning: `aimeat_agent_capabilities_report` OVERWRITES the agent's whole
    capability set, and the node accepts a wrong-shaped payload without complaint — so a typo does not
    fail, it quietly makes the agent unmatchable in discovery. That is the worst kind of bug this repo
    has: a green run with a broken result. Fail at the boundary, name the agent and the offending entry.
    """
    from crewaimeat.crew_def import capability_errors

    bad = capability_errors(payload)
    if bad:
        raise ValueError(
            f"[{agent_name}] capabilities payload is malformed and would be reported to the node as-is "
            f"(the node accepts it and the agent silently stops matching in discovery):\n  - "
            + "\n  - ".join(bad)
            + "\nFix the entry in src/crewaimeat/fleet_identity.py, the crew's CrewSpec.capabilities, or the "
            "definition's top-level `capabilities` (republish it)."
        )


def _chain(agent_name: str, previous, step: str, *, critical: bool = False):
    """Call an already-attached callback, then this step's own work — LOUDLY.

    CrewAI gives a Task ONE callback slot, so every optional feature (publish, library, verify-score,
    self-monitor) wraps the previous one. Each wrapper used to swallow its predecessor's failure with a
    bare `except: pass`, which quietly inverted the guarantee the chain exists for: with two features
    enabled, a FAILED deliverable publish became a run that reported success.

    `critical=True` marks a link nobody may lose — the publish itself. It is logged AND re-raised, so a
    failed deliverable fails the task instead of vanishing. Non-critical links are logged and stepped
    over: a missed library index must not cost the owner their result. Either way the failure is SEEN,
    which is the whole difference from the code this replaces.
    """

    def _call(out) -> None:
        if previous is None:
            return
        try:
            previous(out)
        except Exception as exc:  # noqa: BLE001 — re-raised below when the link is critical
            print(f"[{agent_name}] callback chain: {step} FAILED: {exc!r}", file=sys.stderr)
            if critical:
                raise

    return _call


def _effective_mode(spec: CrewSpec) -> str:
    """The AIMEAT agent mode to set on start. Default is TASK-RUNNER (tasks auto-activate + process);
    a crew is interactive (every task gated behind a manual 'Start this task') ONLY when it sets
    ``mode='interactive'`` EXPLICITLY.

    self_monitor / dm_serviceable no longer force interactive (they did until 2026-07-26, which silently
    flipped joker/joker-v2 + the dm-serviceable crews to interactive on every fleet restart). Those
    features do NOT need interactive mode: the post-task reputation check, the DM inbound drain, and the
    ``messages`` listen all run regardless of mode — forcing interactive only stalled every task behind
    the button. (Owner: these are task-runners, not interactive.)"""
    if spec.mode:
        return spec.mode
    # The crew file's MODE constant is the same source registration reads, so the mode the owner was
    # asked to approve and the mode this runtime plans for cannot drift apart.
    from crewaimeat.agent_manifest import expected_mode

    try:
        return expected_mode(spec.agent_name)
    except Exception:  # noqa: BLE001 — an unreadable crews/ dir must not stop a daemon; say what it assumes
        print(f"[{spec.agent_name}] could not read the crew's MODE; assuming task-runner", file=sys.stderr)
        return "task-runner"


def run_crew(spec: CrewSpec) -> None:
    """Entry point: ensure onboarding once, then run the daemon forever.

    The daemon polls the AIMEAT queue; for each active task it builds a crew of
    [liaison, *your domain agents] with your domain tasks, runs it, and closes the
    task in code (a run that came as a message is answered in its thread, in code).
    `CrewSpec.on_task` answers a task with no crew at all. Stop with Ctrl+C.
    """
    # .env + shadowing report. Idempotent, so the fleet host (which already called it) pays nothing;
    # this call is what covers a crew started on its own (watchdog.ps1 -> crews/<name>_crew.py), which
    # never goes through the host. See crewaimeat.env_guard for what this prevents.
    from crewaimeat.env_guard import load_env

    load_env()
    # A rare native crash (observed: Windows exit 0xC0000409) leaves no Python traceback by
    # default. faulthandler dumps the C/Python stack on a fatal signal so the NEXT one is
    # diagnosable instead of a silent exit code; harmless when nothing crashes.
    try:
        import faulthandler

        faulthandler.enable()
    except Exception:  # noqa: BLE001 — never let diagnostics break startup
        pass

    progress = install_progress(spec.agent_name)

    # 0-pre) Load the crew's declared SKILL.md skills ONCE, before anything network-facing. A
    #    missing/malformed skill is a configuration error — fail the start here, loudly, instead
    #    of surfacing mid-task. The loaded Skill objects ride into every build_domain as ctx.skills.
    crew_skills: list | None = None
    if spec.skills:
        from crewaimeat.skills import load_skills

        crew_skills = load_skills(spec.skills)
        print(
            f"[{spec.agent_name}] loaded {len(crew_skills)} skill(s): " + ", ".join(s.name for s in crew_skills),
            file=sys.stderr,
        )

    # record_spaces is resolved ONCE (memoized) — the daemon subscription and the workspace
    # skills auto-attach must see the SAME workspace set, and a discovery callable (e.g.
    # contract_record_spaces) must not run twice per start.
    _records_cache: dict = {}

    def _resolved_record_spaces():
        if "v" not in _records_cache:
            _records_cache["v"] = spec.record_spaces() if callable(spec.record_spaces) else spec.record_spaces
        return _records_cache["v"]

    def _task_skills() -> list | None:
        """ctx.skills for ONE build, fetched FRESH now (no daemon-lifetime cache — an owner
        link/unlink takes effect on the very next task). Precedence on a name collision:
        repo-LOCAL > owner-LINKED (registry) > WORKSPACE auto-attach (opt-in)."""
        if not spec.registry_skills and not spec.workspace_skills:
            return crew_skills
        from crewaimeat.skills_registry import build_ctx_skills, workspace_targets

        targets = workspace_targets(spec.workspace_skills, _resolved_record_spaces())
        if spec.workspace_skills and not targets:
            print(
                f"[{spec.agent_name}] workspace_skills is ON but no (organism_id, ws) targets resolve "
                "(record_spaces empty?) — nothing to auto-attach",
                file=sys.stderr,
            )
        return build_ctx_skills(
            spec.agent_name,
            spec.owner,
            crew_skills,
            registry=bool(spec.registry_skills),
            ws_targets=targets,
        )

    # 0a) Single-instance guard: if another daemon for THIS agent is already running, exit
    #     cleanly instead of double-dispatching its tasks (two daemons each poll the same active
    #     task and run it). Name-based, so it catches duplicates however they were launched.
    if not _acquire_single_instance(spec.agent_name):
        print(
            f"[{spec.agent_name}] another daemon for this agent already holds the single-instance "
            "lock — exiting to avoid duplicate task dispatch.",
            file=sys.stderr,
        )
        raise SystemExit(0)

    # 0) If launched before the owner approved the agent, wait patiently for the token
    #    to be accepted rather than crash-looping in onboarding. Lets an unattended crew
    #    come online by itself once approved (no console needed).
    _wait_for_auth(spec.agent_name, spec.owner, spec.wait_for_approval_seconds)

    # 0a2) Approve→attach bridge: a running serve daemon predating our token doesn't serve us (it loads
    #      agents at startup) — one coordinated reload attaches us BEFORE any tunnel call, so the
    #      publishes below, Hello Integration and the daemon all get a working bridge. No-op (one
    #      serve.json read) when already attached — the steady state of every normal restart.
    _serve_attach_bridge(spec.agent_name)

    # 0b) THE MODE IS THE OWNER'S, AND THIS RUNTIME NO LONGER TOUCHES IT.
    #     `mode` is a behavioural switch on the node: a queued task is activated without the owner if
    #     and only if the target is `task-runner`, and the node's own words for setting it are "the
    #     person saying start without asking me each time". Stamping it on every start therefore
    #     rewrote a standing instruction the owner gave, from a process the owner is not watching —
    #     and it did: on 2026-09-02 a start overwrote `coordinator`, deliberately chosen for two
    #     agents, with `task-runner`, and nothing told anybody.
    #     A crew that needs its tasks auto-activated asks the OWNER to set the mode once. What this
    #     code can honestly do is SAY so when the mode will keep the crew idle, which `doctor --live`
    #     reports; it may not decide it. (`CrewSpec.mode` stays for the declaration; nothing sends it.)

    # 1) Ensure Hello Integration before the daemon (best-effort). SELF-HEALING: re-invoke the driver
    #    whenever onboarding is incomplete AND at least one pending REQUIRED step is drivable (has a
    #    howTo.tool). Driving those is idempotent + terminating, so a crew stranded at e.g. 4/7 (the
    #    mode re-derivation race left identify_platform / install_skill / publish_config pending) drives
    #    itself to 7/7 on the next restart — no manual dashboard action. The .attempt lock only guards
    #    the toolless case: when the sole remaining pending steps have no tool they can never pass, so we
    #    skip re-driving them (would loop forever) once we've already tried. A functional agent is
    #    authorized regardless; partial onboarding is fine.
    _ob_done, _ob_drivable = _onboarding_state(spec.agent_name)
    _ob_recent = _onboarding_attempted_recently(spec.agent_name)
    _ob_attempts = _onboarding_attempt_info(spec.agent_name)[0] if _ob_recent else 0
    # Drive Hello Integration on EVERY start while onboarding is incomplete and has drivable pending REQUIRED
    # steps (howTo.tool present). A crew start is a manual/supervised event (not a hot loop), the drive is
    # idempotent (only NON-passed steps run, ~seconds when there is nothing to do), and the old failure that
    # stranded new agents — complete_test_task shipping a `{test_task_id}` placeholder it could never
    # complete, so the drivable count never fell and the per-window try cap then gave up — is fixed at the
    # source (_resolve_test_task_id). Reliability beats sparing a few seconds per restart; a genuinely
    # tool-stuck step self-heals the instant its blocker clears. The check does NOT gate on `completable`
    # (the node reports that independently of the api_call steps). Fall back to the fresh-window drive too.
    _ob_drove = (_ob_drivable > 0 and not _ob_done) or (not _ob_done and not _ob_recent)
    if _ob_drove:
        _mark_onboarding_attempt(spec.agent_name, n_drivable=_ob_drivable, attempts=_ob_attempts + 1)
        _run_onboarding_only(spec.agent_name, services=spec.services, commands=spec.commands)
        # Hello Integration reports the liaison's generic capabilities and declares services of its own,
        # over whatever this runtime wrote before: what was remembered as written no longer holds.
        from crewaimeat import published

        published.forget(spec.agent_name, "capabilities", "services")

    # 1a) The node's capability test, once, at the start that drove Hello Integration, on a node that offers
    #     it (crewaimeat.capability_test). After onboarding, because one of its items is the test task done.
    try:
        _maybe_take_capability_test(spec, first_start=_ob_drove)
    except Exception as exc:  # noqa: BLE001 — a recommendation, never a reason not to start
        print(f"[{spec.agent_name}] capability test skipped: {exc!r}", file=sys.stderr)

    # 1b) Publish the slash-command palette so the dashboard (Data Access) and the Messages UI
    #     can surface it. Key agents.<agent>.commands, owner-visible. Rewritten on every start
    #     (idempotent), so the commands appear even for an already-onboarded agent after a restart.
    if spec.commands:
        res = _aimeat_call(
            spec.agent_name,
            "aimeat_memory_write",
            {"key": f"{agent_key(spec.agent_name)}.commands", "value": spec.commands, "visibility": "owner"},
        )
        print(
            f"[{spec.agent_name}] published {len(spec.commands)} commands to "
            f"{agent_key(spec.agent_name)}.commands: {bool(res)}",
            file=sys.stderr,
        )

    # 1b1) Publish the PUBLIC chat-command palette (dev spec: key "chat.commands") so a PEER's inbox
    #      composer can render fill-in command chips. May be GENERATED dynamically from live state
    #      (callable). Best-effort — a bad/empty palette must never block the daemon.
    try:
        _raw_cmds = spec.chat_commands(spec.agent_name) if callable(spec.chat_commands) else spec.chat_commands
        _chat_cmds = _valid_chat_commands(_raw_cmds)
        if _chat_cmds:
            res = _aimeat_call(
                spec.agent_name,
                "aimeat_memory_write",
                {"key": "chat.commands", "value": {"v": 1, "commands": _chat_cmds}, "visibility": "public"},
            )
            print(
                f"[{spec.agent_name}] published {len(_chat_cmds)} chat.commands (public): {bool(res)}",
                file=sys.stderr,
            )
    except Exception as exc:  # noqa: BLE001 — the command palette is cosmetic; never break startup
        print(f"[{spec.agent_name}] chat.commands publish skipped: {exc!r}", file=sys.stderr)

    # Resolve the agent's tags + capabilities: the crew's own CrewSpec wins; otherwise fall back to
    # the curated fleet registry (so SPECIFIC identity is set fleet-wide without editing every crew).
    from crewaimeat.fleet_identity import identity_for

    _ident = identity_for(spec.agent_name)
    _tags = spec.tags if spec.tags is not None else _ident.get("tags")
    _caps = spec.capabilities if spec.capabilities is not None else _ident.get("capabilities")

    # 1b2) The agent's capability TAGS, on every start (so they survive re-onboarding), so the
    #      ecosystem-app agent picker recommends it by TAG, not only by exact name. WRITTEN ONLY WHEN
    #      THEY DIFFER from what the node holds: `_set_tags_if_changed` reads the agent's own profile first.
    if _tags:
        verdict = _set_tags_if_changed(spec.agent_name, list(_tags))
        print(f"[{spec.agent_name}] capability tags {list(_tags)}: {verdict}", file=sys.stderr)

    # 1b3) Re-declare this agent's services when they CHANGED, so a plain restart brings newly-added
    #      services with no full re-onboard. The onboarding-only path declares them the first time; this
    #      keeps an already-onboarded agent's services current (the ecosystem-app picker reads
    #      capabilities + tags). Compared with what the node last took (crewaimeat.published) before the
    #      onboarding read, so an unchanged start asks the node nothing.
    from crewaimeat import published

    if (
        spec.services
        and not published.unchanged(spec.agent_name, "services", spec.services)
        and _onboarding_completed(spec.agent_name)
    ):
        res = _aimeat_call(
            spec.agent_name,
            "aimeat_onboarding_declare_services",
            {"services": spec.services},
        )
        if published.accepted(res):
            published.remember(spec.agent_name, "services", spec.services)
        print(f"[{spec.agent_name}] re-declared {len(spec.services)} services: {bool(res)}", file=sys.stderr)

    # 1b4) Report this agent's SPECIFIC capabilities (OVERWRITES the set) so the record advertises what
    #      it actually does — the picker's matcher reads technical + domain — instead of the liaison's
    #      generic onboarding defaults (AIMEAT integration / coordination, which are implied by
    #      completing Hello Integration anyway). Written when the set differs from what the node last
    #      took; a start that drove Hello Integration forgot that (above), so it writes again.
    if _caps:
        payload = {k: _caps[k] for k in ("technical", "domain", "languages") if _caps.get(k)}
        # REJECT AT THE BOUNDARY. `technical` entries must be {name, type} objects; `domain` and
        # `languages` are plain strings. Until 2026-08-22 the payload went out unchecked, so
        # datapkg-analyst reported its technical capabilities as bare strings on every single start
        # and the node's matcher could not match on them — with every call returning ok. A shape the
        # node cannot use is a silent capability loss, which is exactly what fail-loud exists for.
        _validate_capabilities(spec.agent_name, payload)
        if published.unchanged(spec.agent_name, "capabilities", payload):
            print(f"[{spec.agent_name}] capabilities unchanged on the node", file=sys.stderr)
        else:
            res = _aimeat_call(spec.agent_name, "aimeat_agent_capabilities_report", payload)
            if published.accepted(res):
                published.remember(spec.agent_name, "capabilities", payload)
            print(f"[{spec.agent_name}] reported capabilities {list(payload)}: {bool(res)}", file=sys.stderr)

    # 1b5) Publish this agent's OFFERS (with golden samples) when they CHANGED, so the Tarjoama / "what
    #      can I do" surface shows what the crew file declares. The comparison is with what the node last
    #      took, without the sample, and needs no node call (offers.publish_at_start); the sample is put
    #      on after a run that published a deliverable (`_refresh_offer_sample`), which is when it
    #      changes. Only agents with an authored offer publish; a forged / template crew advertises its
    #      ONE inline offer. Best-effort — a publish failure is logged loud but never blocks the daemon
    #      start. Lazy import avoids an import cycle with offers.
    try:
        _has_offers, _inline = _offer_meta(spec)
        if _has_offers:
            from crewaimeat.offers import publish_at_start

            print(f"[{spec.agent_name}] offers: {publish_at_start(spec.agent_name, _inline)}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"[{spec.agent_name}] offer publish skipped ({exc!r})", file=sys.stderr)

    # 1c) Publish the README (FIGLET / AVAILABLE_COMMANDS / LLM directives expanded). Every crew
    #     gets a README tab: the author's text if provided, otherwise a generated default so a
    #     forge-built crew (which passes no readme_md) is never blank.
    _publish_readme(
        spec.agent_name,
        spec.readme_md or _default_readme(spec.agent_name),
        spec.commands,
    )

    # 1d) Which road the agent's model calls take, said to the node when it changed (llm.report_road). The
    #     liaison's model below is chosen at its first use, so building it no longer says this.
    from crewaimeat.llm import DeferredLLM, model_of, report_road

    report_road(spec.agent_name)

    # 2) Per-task crew builder handed to the daemon.
    # THE LIAISON IS LOADED ONLY FOR A RUN THAT BUILDS A CREW (aimeat-crewai 0.45.0). `@lazy_liaison`
    # makes the daemon hand these two builders a LiaisonHandle in place of the liaison Agent, and the
    # load (an MCP session to the serve daemon, the tool list, a tool object for each: 2.6-3.0 s and 5
    # requests, measured 2026-12-20) happens at `liaison.get()`. A run answered in code, the smoke
    # test, the capability test and a task-runner's plan never call it.
    @lazy_liaison
    @disk_full_said
    def _build(task: dict, liaison: LiaisonHandle) -> Crew:
        # THE RUN STARTS HERE, before anything below touches the node: the smoke test and the
        # deterministic on_task path complete the task INSIDE this builder, before any kickoff, and a
        # refusal met on the way belongs to this run. Every completion below is handed this `since`.
        from crewaimeat.lifecycle import take_run_since

        run_since = take_run_since()
        from crewaimeat.run_stats import Timer

        run_timer = Timer()  # the run's statistics count from here, as its refusals do
        tid = task.get("id")
        raw_prompt = task.get("description") or task.get("title") or ""
        run_source = task.get("_source") or "task"
        note_task_started(tid)

        # Onboarding SMOKE TEST TASK: the node creates an ordinary task during Hello Integration whose
        # sole purpose is to prove the agent can round-trip a task. It carries no special kind, but both
        # node creation sites stamp the SAME locale-independent marker. Do NOT run the domain crew on it
        # (that fabricates junk work) and do NOT let finalize mark invented "do the onboarding" todos done
        # (the "did it lie" bug). Ack it; the deterministic complete-callback closes it — its purpose (a
        # task round-trips through the subprocess) is satisfied without touching any onboarding todo.
        # The capability test's own two tasks: the test the owner asked for, and its wake test.
        _test_phase = _capability_test_phase(spec, task, run_since)
        if _test_phase is not None:
            return _test_phase

        if _is_onboarding_smoke(task):
            # The smoke test's only pass criterion is that a task ROUND-TRIPS — which needs NO model. Complete
            # it DETERMINISTICALLY right here (_make_complete_cb is a plain aimeat_task_complete that ignores its
            # output arg), so a down/erroring LLM provider can't fail the probe. No domain crew, no LLM in the
            # completion, no invented "done" todos, and no model at all: the daemon needs only kickoff().
            print(
                f"[{spec.agent_name}] onboarding smoke test task {tid} -> deterministic complete (no crew/LLM/todos)",
                file=sys.stderr,
            )
            _complete = _make_complete_cb(spec.agent_name, tid, owner=spec.owner, since=run_since)
            try:
                _complete(None)
            except Exception as exc:  # noqa: BLE001 — a still-active task is simply re-dispatched on restart
                print(f"[{spec.agent_name}] smoke test deterministic complete raised: {exc!r}", file=sys.stderr)

            def _fallback_complete(_out, _tid=tid) -> None:
                # Idempotent fallback: re-complete ONLY if the direct call above did not land (a blind
                # re-complete on an already-done task logs a scary INVALID_STATE failure every time).
                data = _aimeat_call(spec.agent_name, "aimeat_task_get", {"task_id": _tid}, quiet=True) or {}
                status = ((data.get("task") if isinstance(data.get("task"), dict) else data) or {}).get("status")
                if status in ("active", "stalled"):
                    _complete(_out)

            try:
                _fallback_complete(None)
            except Exception as exc:  # noqa: BLE001 — a still-active task is simply re-dispatched on restart
                print(f"[{spec.agent_name}] smoke test re-complete raised: {exc!r}", file=sys.stderr)
            _record_run(spec.agent_name, tid, run_timer, path="deterministic", source="onboarding-smoke")
            return _DeterministicPhase("onboarding smoke test completed")

        # Self-evolution: if this message is the owner's CLICK on one of our own evolution prompts,
        # handle it here (diagnose / build / dismiss) and reply in our thread — do NOT run the domain
        # crew (joker must not "tell a joke" about the answer). Return a trivial crew so the daemon
        # completes the message; handle_evolve_answer already sent the staged reply.
        if spec.self_monitor:
            from crewaimeat.evolve import handle_evolve_answer, is_evolve_answer

            _pa = is_evolve_answer(task, raw_prompt)
            if _pa is not None:
                print(f"[{spec.agent_name}] handling own evolution answer: {_pa.get('choice')!r}", file=sys.stderr)
                try:
                    handle_evolve_answer(spec.agent_name, _pa, spec.owner)
                except Exception as exc:  # noqa: BLE001 — never break the daemon
                    print(f"[{spec.agent_name}] evolve-answer handling failed: {exc}", file=sys.stderr)
                # The answer is handled and its reply sent; the daemon needs only kickoff(), not a model
                # asked to "Output exactly: ok".
                _record_run(spec.agent_name, tid, run_timer, path="deterministic", source="evolve-answer")
                return _DeterministicPhase("ok")

        # A coordinator may ask us to also publish into a shared tag area it can read.
        shared_key, shared_tag, prompt = _parse_publish_directive(raw_prompt)
        verify_override, prompt = _parse_verify_directive(prompt)
        mem_key = _memory_key(spec.agent_name, spec.memory_key_prefix, {"id": tid, "description": prompt})
        scope_block = ""
        if spec.task_scope:
            # A workflow step's task says WHERE its result is expected and WHAT the run carries. Both
            # are read in code (crewaimeat.task_scope); the model is handed no key to manage.
            from crewaimeat import task_scope as _task_scope

            mem_key, scope_block = _task_scope.apply(task, spec.agent_name, mem_key)
        # Read before anything in this run can write: the check at the close compares against it.
        outcome_before = None
        if spec.required_outcome and task.get("_source") != "message":
            from crewaimeat.required_outcome import record_versions

            outcome_before = record_versions(spec.agent_name, spec.required_outcome["memory_prefix"])
        print(
            f"[{spec.agent_name}] build crew for task {tid} -> key {mem_key}"
            + (f" (+ shared {shared_key})" if shared_key else ""),
            file=sys.stderr,
        )

        # Bind the progress bridge: kickoff starts a 5s heartbeat writing live status.
        progress.bind(tid, prompt[:80])

        # A CREW THAT ANSWERS IN CODE IS ASKED FIRST, before a model is chosen. `CrewSpec.on_task` takes
        # only the task; its answer decides whether this run needs a model at all, so the task-nature
        # gate (itself a model call), the temperature and `get_llm` (1.2-3.5 s of client construction,
        # measured 2026-12-20) come after it, and only for a None answer. A run answered in code builds
        # its domain with a DeferredLLM that is never used, because the domain is still where its
        # deliverable's publish chain is attached (below).
        # A TOOL MAY WRITE WITH A MODEL (the newspaper's writers call `get_llm()` inside theirs). Those
        # calls are counted here, and the model that answered the last one is what the close reports:
        # until 2026-12-19 such a run was closed with no model and its stats line said zero requests.
        from crewaimeat.run_stats import code_calls

        answer = None
        with code_calls() as in_code:
            answer = spec.on_task(task) if spec.on_task is not None else None
        if answer is not None:
            gate = None
            llm = DeferredLLM(
                lambda: get_llm(agent_name=spec.agent_name, owner=spec.owner), "not used: answered in code"
            )
        else:
            # Task-nature gate: fact work runs cool + grounded + faithfulness-verified; creative runs warm.
            gate = (
                _classify_task_nature(prompt, get_llm(for_tool_use=False, agent_name=spec.agent_name))
                if spec.adapt_to_task
                else None
            )
            if gate:
                print(
                    f"[{spec.agent_name}] task nature={gate['nature']} temp={gate['temperature']} verify={gate['verify']}",
                    file=sys.stderr,
                )
            # A crew-level enforced temperature wins over the per-task gate (a creative service declares its
            # warmth once); otherwise use the gate's temp, otherwise the .env default.
            _temp = spec.temperature if spec.temperature is not None else (gate["temperature"] if gate else None)
            if spec.temperature is not None:
                print(
                    f"[{spec.agent_name}] enforced temperature={spec.temperature} (creative-nature crew)",
                    file=sys.stderr,
                )
            # Per-crew provider routing: the domain agents (ctx.llm) use this crew's profile in
            # llm_providers.json (e.g. content crews -> grok, code crews -> a real coder).
            llm = (
                get_llm(temperature=_temp, agent_name=spec.agent_name, owner=spec.owner)
                if _temp is not None
                else get_llm(agent_name=spec.agent_name, owner=spec.owner)
            )
        verify_mode = verify_override or (gate["verify"] if gate else None) or spec.verify

        # Owner-set directives (GET /v1/agents/me/directives) bind this run's behavior. Fetched per
        # task so an owner edit takes effect on the next task with no restart.
        directives = _format_directives(_fetch_directives(spec.agent_name, spec.owner))
        if directives:
            print(
                f"[{spec.agent_name}] applying owner directives ({directives.count(chr(10))} line(s))", file=sys.stderr
            )
        # Factual work also gets the grounding rule (no invented specifics, honest gaps) prepended.
        if gate and gate["ground"]:
            directives = _GROUNDING_RULE + ("\n\n" + directives if directives else "")

        ctx = BuildContext(
            task=task,
            prompt=prompt + scope_block,  # the key, the progress line and the gate above saw the text alone
            llm=llm,
            today=_now_context(),
            directives=directives,
            offer=_resolve_offer(spec.agent_name, task),
            skills=_task_skills(),
            identity=spec.agent_name,
        )
        agents, tasks = spec.build_domain(ctx)

        # Optional verification pass (MAST FM-3.2): a Reviewer checks the deliverable against the goal
        # and FIXES any gap, producing the final deliverable. ONE pass, no loop — so it cannot
        # reintroduce step-repetition (FM-1.3). Enabled by CrewSpec.verify="on" or a <<VERIFY>> task
        # directive; becomes the new last domain task, so publish/directives attach to it below.
        verified = verify_mode in ("on", "factcheck") and bool(tasks)
        verify_mode = _verify_mode_for(verify_mode, len(tasks), spec.agent_name)
        if verified:
            reviewer = Agent(
                role="Deliverable Reviewer",
                goal="Verify the deliverable and return a corrected, trustworthy final version",
                backstory=(
                    "You are a sharp, skeptical reviewer. You never rubber-stamp; you check the work hard and "
                    "FIX what is wrong, but you never add anything that is not supported."
                ),
                llm=llm,
                verbose=True,
            )
            if verify_mode == "factcheck":
                # Faithfulness check (RAGAS/QAFactEval + CoVe style): every claim must appear in the CREW
                # CONTRIBUTIONS in context — invented specifics get removed, never dressed as fact. The
                # contributions are the source of truth; the Reviewer does NOT have (and must not ask for or
                # refuse over) the original external web pages. It always returns the deliverable itself.
                verify_desc = (
                    f"Original goal:\n{prompt}\n\n"
                    "Your context above contains the CREW CONTRIBUTIONS the deliverable was built from, then the "
                    "deliverable itself. Fact-check the deliverable AGAINST THOSE CONTRIBUTIONS — they are your "
                    "only source of truth. You do NOT have the original external web pages/articles, and you must "
                    "NOT ask for them or refuse for lack of them. A claim is SUPPORTED if it appears in the "
                    "contributions (a source named/cited WITHIN the contributions counts as support). A claim is "
                    "UNSUPPORTED only if it is not in the contributions at all — an invented name, number, date, "
                    "organisation, or citation. Work claim by claim: REMOVE anything not in the contributions (do "
                    "not leave it in with a mark -- the reader is the customer); never invent; never attach a "
                    "citation that is not in the contributions; do "
                    "not add anything new. AUTHORED content is not a claim: a name, schedule, format, plan or "
                    "proposal the deliverable itself creates for the person (something that does not exist "
                    "yet), and text a tool returned to the agent (an address to approve at, a listing of their "
                    "own data) are the deliverable's own work -- leave them exactly as written. Only a statement "
                    "about the world presented as fact is checked. If only one crew contributed, return its "
                    "content faithfully. ALWAYS "
                    "output the corrected deliverable ITSELF — never a commentary about your process or about "
                    "missing materials — ending with EXACTLY this line: "
                    "'Verify: faithfulness | score=<1-5> | unsupported=<N> | <short note>' "
                    "(score 5 = every specific is in the contributions; 1 = several invented specifics)."
                )
            else:
                verify_desc = (
                    f"Original goal:\n{prompt}\n\n"
                    "Review the deliverable produced above against this goal. Does it fully answer the goal? "
                    "Is anything missing, incorrect, unsupported, or off-target versus the expected output? "
                    "If it is complete and correct, return it verbatim. If not, CORRECT it and return the "
                    "final, complete deliverable. End with one line: 'Verify: pass' or 'Verify: fixed - <what>'."
                )
            verify_task = Task(
                description=verify_desc,
                expected_output="The final, verified deliverable (corrected if needed), ending with a one-line Verify note.",
                agent=reviewer,
                context=list(tasks),
            )
            agents = [*agents, reviewer]
            tasks = [*tasks, verify_task]

        # Prepend the directives to every domain task so the agent that produces the deliverable
        # also sees them (not just the first task). The finalize task is added after this and stays
        # deterministic.
        if directives:
            for _t in tasks:
                _t.description = f"{directives}\n\n---\n\n{_t.description}"

        # Capture the run's eval-context (model + temperature from the actual LLM; tokens from the
        # crew's usage_metrics via a holder populated by kickoff). Published beside the deliverable so
        # a coordinator can attribute its rating to the right model/cost (AIMEAT rate metadata).
        _short = (tid or "manual").split("-", 1)[0] if tid else "manual"
        _crew_holder: dict = {}
        eval_info = {
            "model": model_of(llm),
            "llm": None if model_of(llm) is None else llm,  # read at publish: who actually answered (_eval_ctx)
            "temperature": None if model_of(llm) is None else getattr(llm, "temperature", None),
            "nature": gate["nature"] if gate else None,
            "task": _short,
            "crew_holder": _crew_holder,
            "custom_key": f"{agent_key(spec.agent_name)}.statistics.custom.eval_context",
        }

        # Guarantee the deliverable lands even if the liaison's LLM memory_write loops/errors:
        # publish the LAST domain task's output deterministically via its callback (chained so an
        # author-set callback still runs).
        publish_stopped: Callable[[str], None] | None = None
        if tasks:
            _author_cb = getattr(tasks[-1], "callback", None)
            _clean = _for_the_reader(spec.clean_deliverable, verified=verified)
            if ctx.tool_limits is not None:
                _clean = _with_limit_note(ctx.tool_limits, _clean, None if run_source == "message" else tid)
            _publish = _make_publish_cb(
                spec.agent_name,
                mem_key,
                shared_key,
                shared_tag,
                eval_info,
                task_id=tid,
                clean=_clean,
                offer_id=(ctx.offer or {}).get("id"),
            )

            _author_link = _chain(spec.agent_name, _author_cb, "author callback")

            def _last_cb(out, _pub=_publish, _author=_author_link):
                _pub(out)  # deliberately UNGUARDED: a failed deliverable publish must fail the task
                if ctx.tool_limits is not None and ctx.tool_limits.reached():
                    _SAMPLE_STALE.discard(spec.agent_name)  # a result that may be short is no offer's sample
                _author(out)

            tasks[-1].callback = _last_cb

            if spec.run_budget:

                def _publish_stopped(text: str, _pub=_publish) -> None:
                    # A run stopped at its run_budget publishes what its finished tasks wrote, and only
                    # that: no author callback, no library, no score, and it is not the offer's sample.
                    _pub(text)
                    _SAMPLE_STALE.discard(spec.agent_name)

                publish_stopped = _publish_stopped

            # Optional: contribute this deliverable to the agent's library so the librarian can index
            # it (classified by topic + shelf-life, junk dropped). Chained after publish; best-effort.
            if spec.contribute_to_library:
                _pub_cb = tasks[-1].callback

                _pub_link = _chain(spec.agent_name, _pub_cb, "deliverable publish", critical=True)

                def _lib_cb(out, _prev=_pub_link, _key=mem_key):
                    _prev(out)  # critical: this link IS the publish; losing it loses the deliverable
                    try:
                        from crewaimeat.librarian import contribute_deliverable  # local: avoid import cycle

                        text = getattr(out, "raw", None) or str(out)
                        contribute_deliverable(spec.agent_name, _key, text)
                    except Exception as exc:  # noqa: BLE001
                        print(f"[{spec.agent_name}] library contribute skipped: {exc}", file=sys.stderr)

                tasks[-1].callback = _lib_cb

            # Optional: persist the factcheck Reviewer's faithfulness score to agents.stats.* (the
            # reputation convention). Validated by POC v2 — source-grounded judging discriminates
            # faithful from confabulated. tasks[-1] is the verify task, so its output carries the score.
            if spec.score_to_stats and verify_mode == "factcheck":
                _prev_cb2 = tasks[-1].callback
                _dim = gate["nature"] if gate else "general"

                _prev_link = _chain(spec.agent_name, _prev_cb2, "deliverable publish chain", critical=True)

                def _score_cb(out, _prev=_prev_link, _dim=_dim):
                    _prev(out)  # critical: the publish sits behind this link
                    try:
                        text = getattr(out, "raw", None) or str(out)
                        _write_verify_stat(spec.agent_name, tid, text, _dim)
                    except Exception as exc:  # noqa: BLE001
                        print(f"[{spec.agent_name}] verify-score skipped: {exc}", file=sys.stderr)

                tasks[-1].callback = _score_cb

            # The verify pass's REPORT is ours, not the customer's: the outermost link (verify_report).
            if verified:
                _keep_verify_report_out(spec.agent_name, tid, tasks[-1])

        is_message = task.get("_source") == "message"
        finalize = _CloseStep()
        if is_message:
            # A run that came as a message is closed by replying in its thread with the deliverable, in
            # code (spec doc-mxjmoayizfx0 Q3): no task to complete, and no model call to restate a result.
            finalize.callback = _message_reply_cb(
                spec.agent_name,
                mem_key,
                task.get("_original") or {},
                tasks[-1] if tasks else None,
                model_of(llm),
                ctx.tool_limits,
            )
        else:
            # Guarantee the task is closed even if the liaison never calls aimeat_task_complete; when
            # require_verify_pass is set, the close is GATED on the app verify gates' outcome (SYS-1).
            finalize.callback = _make_complete_cb(
                spec.agent_name,
                tid,
                mem_key=mem_key,
                require_verify=spec.require_verify_pass,
                owner=spec.owner,
                auto_revert=spec.auto_revert_on_fail,
                since=run_since,
            )
            if spec.required_outcome and tasks:
                from crewaimeat.required_outcome import checked_close

                finalize.callback = checked_close(
                    spec.agent_name, tid, spec.required_outcome, outcome_before, tasks[-1], finalize.callback
                )

        # Self-evolution monitor (doc 20 P1): after the task, read own reputation and, if a gated
        # signal fires, propose an evolution to the owner. Chained after finalize; best-effort.
        if spec.self_monitor:
            _prev_fin = getattr(finalize, "callback", None)

            _fin_link = _chain(spec.agent_name, _prev_fin, "task finalize", critical=True)

            def _monitor_cb(out, _prev=_fin_link):
                _prev(out)  # critical: this link CLOSES the task; losing it leaves it active forever
                try:
                    from crewaimeat.evolve import self_monitor_check  # local: avoid import cycle

                    self_monitor_check(spec.agent_name, spec.owner)
                except Exception as exc:  # noqa: BLE001 — monitoring must never break the task
                    print(f"[{spec.agent_name}] self-monitor skipped: {exc}", file=sys.stderr)

            finalize.callback = _monitor_cb

        # Optional wall-clock runaway bound (field finding 2026-06-05: safer than lowering max_iter —
        # it kills a STUCK loop without truncating a long-but-progressing build). Off unless
        # AIMEAT_AGENT_MAX_EXECUTION_TIME is set; never overrides an agent that declared its own.
        _met = _runtime_max_execution_time()
        if _met is not None:
            for _a in agents:
                if getattr(_a, "max_execution_time", None) in (None, 0):
                    try:
                        _a.max_execution_time = _met
                    except Exception:  # noqa: BLE001 — never break the build if the model rejects the assignment
                        pass

        # The liaison stays among the agents of a crew that runs (a domain agent may delegate to it,
        # and a hierarchical manager may choose it) but has no task of its own: every run is closed in
        # code. It is put in front of them only below, where a Crew is built.
        crew_kwargs: dict[str, Any] = {
            "agents": list(agents),
            "tasks": list(tasks),
            "process": spec.process,
            "verbose": True,
            "cache": False,
        }
        if spec.manager_agent is not None:
            crew_kwargs["manager_agent"] = spec.manager_agent
        # Opt-in CrewAI memory: hand Crew a scoped Memory (its analysis LLM = this crew's chain, embedder =
        # cascade, storage = per-instance scoped path). Fails loud if no embedder is reachable.
        if spec.memory and answer is None:  # a run answered in code has no kickoff to remember
            crew_kwargs["memory"] = _build_crew_memory(spec, task)
        # DETERMINISTIC EXECUTE. Everything above still ran — the domain was built, the directives
        # applied, and both callback chains wired — because those chains ARE the deliverable semantics
        # and this path must go through them, not around them. What is skipped is the kickoff, i.e. the
        # only part that costs tokens. `_make_complete_cb` ignores its argument and `_make_publish_cb`
        # takes `.raw` or `str()`, so a plain string is what they want.
        # A None answer means "this one needs the model": nothing deterministic to say, so the crew
        # below runs exactly as it would with no handler. That is how a crew pays for the model only
        # when there is something for it to do (feedback-wisdom: only for new statistics).
        # A run that came as a MESSAGE is offered too: its close replies with the answer, in code.
        # (`answer` was asked of `CrewSpec.on_task` above, before a model was chosen.)
        if answer is not None or not crew_kwargs["tasks"]:
            result = str(answer) if answer is not None else ""
            outcome, error = "ok", None
            served = in_code.served()
            if served and tid:
                _RUN_MODELS[tid] = served  # taken by the completion, as a crew run's model is
            try:
                if answer is not None:
                    print(
                        f"[{spec.agent_name}] EXECUTE ran deterministically ({len(result)} chars, "
                        + (
                            f"{in_code.calls} model call(s) made in code, last answered by {in_code.model})"
                            if in_code.calls
                            else "NO model call)"
                        ),
                        file=sys.stderr,
                    )
                else:  # a domain with no task leaves nothing for a model to do; the task is still closed
                    print(f"[{spec.agent_name}] the domain built no task; closing {tid} in code", file=sys.stderr)
                if tasks and answer is not None:
                    tasks[-1].callback(result)  # publish -> author -> library, unguarded on purpose
                if finalize.callback is not None:
                    finalize.callback(result)  # complete -> self-monitor; this is what closes the task
            except BaseException as exc:
                outcome, error = "error", f"{type(exc).__name__}: {exc}"
                raise
            finally:
                _record_run(
                    spec.agent_name,
                    tid,
                    run_timer,
                    path="deterministic",
                    usage=in_code.usage(),
                    model=in_code.model,
                    source=run_source,
                    outcome=outcome,
                    error=error,
                )
            return _DeterministicPhase(result)

        crew_kwargs["agents"] = [liaison.get(), *crew_kwargs["agents"]]
        crew = Crew(**crew_kwargs)
        _crew_holder["crew"] = crew  # so the publish callback can read usage_metrics after kickoff
        return _ClosingCrew(
            crew,
            finalize.callback,
            agent_name=spec.agent_name,
            task_id=tid,
            timer=run_timer,
            model=model_of(llm),
            source=run_source,
            budget=spec.run_budget,
            publish=publish_stopped,
            tool_limits=ctx.tool_limits,
        )

    # Idle work runs between pushed tasks. NB the daemon now SELF-EXITS on a revoked token (aimeat-crewai
    # 0.7.0: the node pushes auth_revoked, the connector reports transport auth_failed via /local/status,
    # run_crew_daemon stops) — so we no longer probe auth here; the supervisor re-auths on the daemon's exit.
    pub = {"last": 0.0, "sig": None}
    hook = {"last": 0.0}

    def _on_idle() -> None:
        now = time.time()
        # Self-publish this crew's field-reputation rollup so coordinators' discover_crews see its live
        # score. Throttled to ~10 min, CONDITIONAL (writes only when the score moved), over the tunnel tool.
        if now - pub["last"] > 600:
            pub["last"] = now
            _publish_selection_rollup(spec.agent_name, spec.owner, _state=pub)
        # A long-running daemon puts a finished run's sample on its offers between tasks.
        _refresh_offer_sample(spec)
        # Optional DETERMINISTIC per-crew idle work (e.g. a CLOCK check). NO LLM; throttled. Record-driven
        # contracts use listen_for="records" + on_record instead of polling here.
        if spec.idle_hook is not None and now - hook["last"] > spec.idle_hook_seconds:
            hook["last"] = now
            try:
                spec.idle_hook()
            except Exception as exc:  # noqa: BLE001
                print(f"[{spec.agent_name}] idle_hook failed: {exc!r}", file=sys.stderr)

    # Daemon: receive pushed tasks/messages/records, execute the per-task crew. llm=get_llm() keeps the
    # daemon's liaison on the configured model (not CrewAI's OpenAI default).
    # self_monitor crews must also hear inbox messages — that's how the owner's click on an
    # evolution prompt comes back (AIMEAT routes the answer to the agent that sent the prompt).
    # dm_serviceable: make this crew DM-callable. A generic on_dm runs the crew's OWN build_domain on the
    # DM body and replies in-thread — so any agent/person can DM a request and get the deliverable back.
    _on_dm = spec.on_dm
    if spec.dm_serviceable and _on_dm is None:
        from crewaimeat import dm as _dm

        _svc_seen: set = set()

        def _service_responder(event: dict):
            mid, _conv, _sender, body, _subj = _dm._inbound_fields(event)
            if not str(body or "").strip():
                return ""
            ctx = BuildContext(
                task={"id": f"dm-{mid}", "title": "DM request", "description": body},
                prompt=str(body),
                llm=get_llm(agent_name=spec.agent_name),
                today=_now_context(),
                skills=_task_skills(),
                identity=spec.agent_name,
            )
            # Build memory BEFORE the try so a missing-embedder RuntimeError fails LOUD (a memory
            # misconfiguration must surface, not hide behind the generic per-DM apology below). Memory on
            # the DM path isolates by the SENDER's ghii so each federation requester keeps a separate
            # memory (no cross-peer bleed) — the cross-owner privacy boundary.
            _dm_mem = (
                _build_crew_memory(spec, {"id": f"dm-{mid}", "_source": "dm", "_dm_sender": _sender})
                if spec.memory
                else None
            )
            try:
                agents, tasks = spec.build_domain(ctx)
                _dm_kwargs: dict[str, Any] = dict(agents=agents, tasks=tasks, process=spec.process, verbose=False)
                if _dm_mem is not None:
                    _dm_kwargs["memory"] = _dm_mem
                # Ledger attribution for this DM kickoff is applied centrally in dm.handle_dm_event
                # (it wraps the responder call in usage_run("dm-<id>", agent) — covers this bridge AND
                # every on_dm crew in one place), so no usage_run wrapper is needed here.
                result = Crew(**_dm_kwargs).kickoff()
            except Exception as exc:  # noqa: BLE001
                print(f"[{spec.agent_name}] DM service crew failed: {exc!r}", file=sys.stderr)
                return "Sorry — I couldn't complete that request."
            return {"text": str(result)[:6000]}

        def _on_dm(e):  # noqa: ANN001
            return _dm.handle_dm_event(spec.agent_name, e, _service_responder, seen=_svc_seen)

    _listen = tuple(spec.listen_for)
    if spec.dm_serviceable and "dms" not in _listen:
        _listen = _listen + ("dms",)
    if spec.self_monitor and "messages" not in _listen:
        _listen = _listen + ("messages",)
    # record_spaces may be a 0-arg callable (resolved at daemon start, memoized above so the
    # workspace-skills auto-attach sees the SAME set without re-running discovery).
    _records = _resolved_record_spaces()
    # Left for the spawner, which re-starts this agent when the connector has lost the subscription
    # (spawn_state.subscribed_file). Best-effort: a note that cannot be written must not stop the run.
    try:
        from crewaimeat import spawn_state as _spawn_state

        _spawn_state.note_subscribed(list(_records or []) if "records" in _listen else [], listen=list(_listen))
    except OSError as exc:
        print(f"[{spec.agent_name}] could not note the subscribed record spaces: {exc}", file=sys.stderr)

    # Tool filter for the daemon liaison: the package's default list plus LIAISON_EXTRA_TOOLS, for every
    # crew. (`spec.discover` used to add aimeat_discover for the crews that opted in; it is in every
    # liaison's list now, and the flag is still what a definition and the forge prompts carry.)
    _tool_filter: Any = _liaison_tool_filter()

    # PROPOSE-phase override: the onboarding smoke test task gets its TODO plan proposed DETERMINISTICALLY
    # (the node's accept_test_task step passes on exactly this call — leaving it to the LLM propose crew
    # made the step hostage to provider health/model quality). Every other task keeps the package's
    # LLM propose crew.
    @lazy_liaison
    def _propose(task: dict, liaison: LiaisonHandle):
        """PROPOSE without a model wherever the plan is not a decision anybody makes.

        A task costs TWO crew runs, PROPOSE and EXECUTE, and both are ReAct loops. The second one
        does the work. The first one writes a plan — and whether that plan is worth a model call
        depends entirely on WHO READS IT BEFORE THE WORK STARTS:

          task-runner  the node auto-activates the task, so the plan is read by nobody in time to
                       change anything. Deterministic, and the run is halved.
          otherwise    an interactive/coordinator agent's task waits at `queued` until a PERSON
                       starts it, and this plan is what they are looking at when they decide.
                       That plan is a real deliverable and keeps the model.
        """
        smoke = _is_onboarding_smoke(task)
        if not smoke and _effective_mode(spec) != "task-runner":
            return _default_propose_crew(task, liaison.get())
        todos = [dict(t) for t in _TEST_TASK_TODOS] if smoke else _task_runner_plan(task)
        label = "onboarding smoke test task" if smoke else "task-runner task"
        return _propose_deterministically(spec.agent_name, task, todos, label)

    # Wait for the supervisor's shared serve daemon to be live before binding the daemon loop. A crew
    # never spawns it (single-spawner discipline), but riding out a transient restart/tunnel-drop beats
    # hard-crashing on AimeatServeError and burning the per-crew watchdog's quick-exit budget (the
    # appliance startup crash-loop). If the bridge still drops in the gap before run_crew_daemon's own
    # ensure_serve, re-wait and retry a few times rather than exiting the process.
    _wait_for_serve(spec.agent_name)
    _serve_attempt = 0
    while True:
        try:
            # THE PACKAGE WANTS THE NAME, NOT THE IDENTITY — and it is right to. From 0.24.0 it
            # resolves one AgentIdentity(name, owner, gaii): the NAME finds the credential file
            # (`keys/<name>@<owner>.key`) and the GAII, READ out of that credential, does the
            # routing. Handing it a GAII makes it hunt for `keys/<gaii>@*.key`, which is the same
            # conflation this repo carries one layer up: `spec.agent_name` drives our own node calls,
            # where a bare name two owners share is refused. So the split happens HERE, at the one
            # boundary between the two — and the owner comes from the identity when it has one,
            # because in a two-owner home the name alone cannot say which credential is meant.
            from crewaimeat.agent_manifest import agent_local_name

            _ident = str(spec.agent_name)
            _daemon_name = agent_local_name(_ident)
            _daemon_owner = spec.owner or (_ident.split("#", 1)[1].split("@", 1)[0] if "#" in _ident else None)
            run_crew_daemon(
                agent_name=_daemon_name,
                build_crew=_build,
                build_propose_crew=_propose,
                poll_interval_seconds=spec.poll_seconds,
                tool_filter=_tool_filter,
                listen_for=_listen,
                record_spaces=_records,  # subscribe to workspace-record PUSH events for these spaces (0.7.0)
                on_record=spec.on_record,  # handler for a pushed record event (or None -> synthetic task)
                on_dm=_on_dm,  # federated-inbox DM wake: caller's on_dm, else the dm_serviceable generic, else None
                # The node ASKING this agent something and waiting (Crew tab). NOT IN A SPAWNED RUN: the
                # spawner holds this agent's invoke poll the whole time and answers each invoke in a
                # worker of its own (Spawner._invoke_loop, run_once --answer-invoke). A listener here
                # only raced it for the same queue, and it is what kept every worker alive 30 s after
                # its task: the package's one-shot cycle leaves the loop with a `break` that sets no
                # stop flag, so its invoke listener goes on polling and the daemon waits out
                # `invoke_thread.join(timeout=30)` (aimeat-crewai 0.22.0 to 0.45.0; measured on a
                # local node 2026-12-20, 30 003-30 013 ms of each run's 30.6 s tail). An invoke the
                # listener had taken by then was cut off with the process.
                on_invoke=None if spec.one_shot else spec.on_invoke,
                # CHOSEN AT FIRST USE. A task-runner's liaison plans in code and its runs are closed in
                # code, so most runs never call this model; building it cost 1.2-3.5 s of every start.
                llm=DeferredLLM(lambda: get_llm(agent_name=spec.agent_name), "liaison model, chosen at first use"),
                owner=_daemon_owner,
                on_idle=_on_idle,
                max_concurrent_tasks=spec.max_concurrent_tasks,  # None = read owner-set value from AIMEAT
                one_shot=spec.one_shot,  # spawned mode: one cycle, then exit and give the memory back
                serve_options={"auto_start": False},  # crews never spawn the daemon — only start_fleet does
                on_error=_on_daemon_error,  # the package's own post-kickoff refusal check reports here
                # The host's handle to end this one daemon — PASSED ONLY WHEN A HOST GAVE ONE. The kwarg
                # exists from aimeat-crewai 0.33.0, and a spawn worker starts from whatever the venv
                # holds at that moment: between a merge of this file into a live checkout and the next
                # `uv sync`, that is still the older package, where an unknown kwarg would fail EVERY
                # worker at daemon start. A worker never has a handle, so it never sends one.
                **({"stop_event": spec.stop_event} if spec.stop_event is not None else {}),
            )
            _refresh_offer_sample(spec)  # a spawned worker's run is over; the task is already closed
            return
        except AimeatLiaisonError as exc:
            # The connector did not offer one of the EXTRA tools. Start without it and say so; a
            # missing tool of the package's own list is not ours to drop, and raises as before.
            _missing = _extras_not_exposed(exc, _tool_filter)
            if not _missing:
                raise
            print(
                f"[{spec.agent_name}] the connector does not offer {', '.join(_missing)} to this agent; "
                "starting without it. The liaison cannot use what it is not shown: check the connector's "
                "version (`crewaimeat connector`) and the agent's permissions.",
                file=sys.stderr,
            )
            _tool_filter = tuple(t for t in _tool_filter if t not in _missing)
        except AimeatServeError as exc:
            _serve_attempt += 1
            if _serve_attempt > SERVE_DAEMON_RETRIES:
                raise
            print(
                f"[{spec.agent_name}] serve bridge dropped at daemon start ({exc}); re-waiting for the "
                f"supervisor and retrying ({_serve_attempt}/{SERVE_DAEMON_RETRIES}).",
                file=sys.stderr,
            )
            _wait_for_serve(spec.agent_name)
