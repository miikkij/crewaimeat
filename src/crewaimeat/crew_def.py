"""Declarative crew definitions — a crew as DATA, interpreted (never exec'd) into CrewAI objects.

Today a crew is Python: ``crews/<name>_crew.py`` defines ``build_domain(ctx)`` that constructs
``crewai.Agent``/``Task`` objects in code, and crew-forge / the agency generator emit that Python as a
STRING and ``exec`` it — fragile, and impossible to validate before it runs live. This module is the
foundation for the other path: define the crew as a JSON document and hand it to a single generic
interpreter that builds the SAME agents/tasks, with NO ``exec`` of generated code.

Three pure entry points (all fail LOUD at the boundary — a bad def is rejected before construction):

- ``validate_crew_doc(doc) -> [errors]`` — catches problems a human/LLM author makes (unknown tool,
  a task pointing at a missing agent, a non-DAG ``context`` edge, a bad ``{{ctx.x}}`` placeholder, a
  malformed signal) BEFORE any object is built.
- ``build_domain_from_json(doc, ctx) -> ([Agent], [Task])`` — the interpreter. Drop-in replacement for a
  hand-written ``build_domain``: resolve ``tools`` names to the real ``make_*_tools`` factories, inject
  ``{{ctx.prompt}}`` / ``{{ctx.today}}`` into task descriptions, and resolve each task's ``context`` to
  the earlier ``Task`` objects. Every agent uses ``ctx.llm`` (already routed for this agent by
  ``run_crew`` via ``get_llm``), exactly like the Python crews.
- ``crewspec_from_json(doc) -> CrewSpec`` — wrap a doc as a runnable ``CrewSpec`` (its ``build_domain``
  is this interpreter bound to the doc), carrying the crew-level fields (temperature / process / tags /
  capabilities / offers / readme) so the doc is a self-contained, runnable crew definition.

This is ADDITIVE: existing Python crews keep working untouched. The Python ``build_domain`` stays the
escape hatch for exotic crews (dynamic memory blocks, custom hooks) that this declarative v1 doesn't
express. Later phases (crew-forge emitting JSON, AIMEAT install/registry) build ON this, not into it.

Scope notes (Phase 1):
- ``llm_profile`` is DECLARATIVE here. ``get_llm`` routes by ``agent_name`` (via the ``crews`` map in
  ``llm_providers.json``), and ``ctx.llm`` is already that routed LLM — so the interpreter binds
  ``ctx.llm``. ``llm_profile`` is validated (must name a real profile when a providers file is present)
  and carried for discovery; ACTUALLY enforcing routing means adding ``agent_name -> profile`` to
  ``llm_providers.json`` at registration, which is a later phase.
- ``ctx.directives`` are NOT injected here — ``run_crew`` prepends them to every domain task itself
  after ``build_domain`` returns; ``{{ctx.directives}}`` is offered only for finer manual placement.
"""

from __future__ import annotations

import json
import re
import sys
from functools import partial
from pathlib import Path
from typing import Any

from aimeat_crewai.workflow_spec import SignalError, validate_signal

from crewaimeat.agent_manifest import RUN_MODES as _RUN_MODES
from crewaimeat.agent_manifest import normalise_run_mode as _norm_run_mode
from crewaimeat.runtime_features import TOOLS_DENY_ENV, tool_denied

# The only ctx.* attributes a task description may template. `directives` is auto-prepended by
# run_crew, so it's here only for authors who want finer placement; `prompt`/`today` are the
# common ones (a missing ctx.prompt is the classic "agent drifts to a guessed target" bug —
# see the crew-builddomain-must-inject-ctx-prompt lesson).
_ALLOWED_CTX = ("prompt", "today", "directives")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*ctx\.(\w+)\s*\}\}")
_TAG_RE = re.compile(r"^[a-z0-9._-]+$")  # AIMEAT tag charset (no ':' or '@' — those go in capabilities)
_LISTEN_KINDS = ("tasks", "messages", "records", "dms")  # the event surfaces CrewSpec.listen_for accepts
CAPABILITY_TYPES = ("mcp", "skill", "tool")


def capability_errors(payload: dict) -> list[str]:
    """What is wrong with a capabilities payload, one line per fault; empty when it is well formed.

    The contract: technical is a list of {"name": str, "type": "mcp"|"skill"|"tool"}; domain and
    languages are lists of non-empty strings. ONE check for both places that read it: `validate` (so
    `aimeat_crew_validate` refuses the definition before it is published) and the start-up guard in
    `aimeat_crew._validate_capabilities` (so a crew file never reports it to the node). On 2026-10-30 a
    definition with `"domain": "travel advisories of five foreign ministries"` passed validate, which
    only asked for an object, and then failed every spawn: the guard walked the string character by
    character and refused its spaces.
    """
    bad: list[str] = []
    for field in ("technical", "domain", "languages"):
        value = payload.get(field)
        if value is not None and not isinstance(value, list):
            bad.append(f"{field} is a {type(value).__name__}, expected a list: {value!r}")
    technical = payload.get("technical")
    for entry in technical if isinstance(technical, list) else []:
        if not isinstance(entry, dict):
            bad.append(f"technical entry {entry!r} is a {type(entry).__name__}, expected {{name, type}}")
        elif not str(entry.get("name") or "").strip():
            bad.append(f"technical entry {entry!r} has no name")
        elif entry.get("type") not in CAPABILITY_TYPES:
            bad.append(
                f"technical entry {entry!r} has type {entry.get('type')!r}, expected one of {list(CAPABILITY_TYPES)}"
            )
    for field in ("domain", "languages"):
        value = payload.get(field)
        for entry in value if isinstance(value, list) else []:
            if not isinstance(entry, str) or not entry.strip():
                bad.append(f"{field} entry {entry!r} is not a non-empty string")
    return bad


class CrewDocError(ValueError):
    """Raised when a crew doc fails validation. Carries the full ``errors`` list so the caller sees
    EVERY problem at once, not just the first."""

    def __init__(self, errors: list[str], *, missing: bool = False):
        self.errors = list(errors)
        # `missing` separates "the key holds nothing" from "the document is wrong". They read alike
        # in a log and mean opposite things: an empty key is an agent that has never been defined and
        # may legitimately be seeded; a bad document is somebody's mistake that seeding would bury.
        self.missing = bool(missing)
        super().__init__("invalid crew doc:\n  - " + "\n  - ".join(self.errors))


# --------------------------------------------------------------------------- #
# Tool registry — a "tools" NAME in the doc resolves to a REAL make_*_tools factory call.
# The ids mirror crewaimeat.forge_catalog (web/memory/schedule/delegate/image/app_build) so the two
# surfaces never drift; forge_catalog EMITS SOURCE for these, this registry CONSTRUCTS them at runtime.
# Imports are lazy (per resolver) so importing this module stays cheap and a heavy/optional dependency
# is only touched when a doc actually names that tool.
# --------------------------------------------------------------------------- #
def _tools_memory(agent_name: str, ctx: Any) -> list:
    from crewaimeat.memory_tools import make_memory_tools

    return list(make_memory_tools(agent_name))


def _tools_web(agent_name: str, ctx: Any) -> list:
    from crewaimeat.crew import _web_tools

    return list(_web_tools())


def _tools_news(agent_name: str, ctx: Any) -> list:
    # Today's headlines of a topic from the publishers' own feeds. Not a search: see news_headlines.
    from crewaimeat.news_headlines import make_news_tools

    return list(make_news_tools())


BROWSER_TOOL = "browser"  # the one tool whose limits are a field of the definition: `browser_domains`


def _tools_browser(agent_name: str, ctx: Any, domains: Any = None) -> list:
    # A browser fenced to the hosts the definition names (crewaimeat.fenced_browser). The interpreter
    # hands it `browser_domains`; called without them it raises, since a browser with no list is not
    # something an owner approved.
    from crewaimeat.fenced_browser import make_fenced_browser_tools

    return make_fenced_browser_tools(agent_name, domains)


def _tools_schedule(agent_name: str, ctx: Any) -> list:
    from crewaimeat.scheduler import make_schedule_tools

    return list(make_schedule_tools(agent_name))


def _tools_crew_registry(agent_name: str, ctx: Any) -> list:
    from crewaimeat.crew_registry import make_registry_tools

    return list(make_registry_tools(agent_name))


def _tools_dm(agent_name: str, ctx: Any) -> list:
    from crewaimeat.dm import make_dm_tools

    return list(make_dm_tools(agent_name))


def _tools_delegate(agent_name: str, ctx: Any) -> list:
    from crewaimeat.workflow import make_workflow_tools

    tid = (getattr(ctx, "task", None) or {}).get("id") or "manual"
    wf = make_workflow_tools(coordinator_name=agent_name, run_id=tid, task_id=tid, tag="workflow", timeout=1800)
    # Same subset forge_catalog's `delegate` capability wires: discover peers + delegate-and-wait.
    return [t for t in wf if getattr(t, "name", "") in ("discover_crews", "delegate_and_wait")]


def _tools_image(agent_name: str, ctx: Any) -> list:
    from crewaimeat.seedream_gen import make_image_tools

    return list(make_image_tools(agent_name))


def _tools_app_build(agent_name: str, ctx: Any) -> list:
    from crewaimeat.author_tool import make_author_tools

    tid = (getattr(ctx, "task", None) or {}).get("id") or "manual"
    tools, _state = make_author_tools(agent_name, task_id=tid)
    return list(tools)


def _tools_local_memory(agent_name: str, ctx: Any) -> list:
    # Two-tier memory: keep raw findings LOCAL (remember/recall/search), publish only the refined result
    # UPWARD (publish_memory). What the agency's research/watcher brains use.
    from crewaimeat.local_memory import make_local_memory_tools

    return list(make_local_memory_tools(agent_name))


def _tools_article_fetch(agent_name: str, ctx: Any) -> list:
    # A single tool: given result URLs, fetch + extract the readable article text (so a searcher reads
    # sources instead of guessing from snippets). Pairs with `web`.
    from crewaimeat.article_extract import fetch_article_text

    return [fetch_article_text]


def _tools_file_fetch(agent_name: str, ctx: Any) -> list:
    # Download, unpack and pick a big file, and pipe the records to an app tool or a row space: the
    # model says what and where, the bytes never pass through it (crewaimeat.file_fetch).
    from crewaimeat.file_fetch import make_file_fetch_tools

    return list(make_file_fetch_tools(agent_name))


def _tools_stream_record(agent_name: str, ctx: Any) -> list:
    # Record a live HLS stream for a given time, compress it into ONE MP4 and store it in the agent's
    # own node storage (crewaimeat.stream_record). Needs ffmpeg on the computer that runs the agent.
    from crewaimeat.stream_record import make_stream_record_tools

    return list(make_stream_record_tools(agent_name))


def _tools_app_tools(agent_name: str, ctx: Any) -> list:
    # C from doc-mtgwbuadi9wo: find + call app-tools hosted on the node. Same-owner tools run free;
    # a foreign priced tool is reported as needing payment rather than pretended to have run.
    from crewaimeat.app_tools import make_app_tools

    return list(make_app_tools(agent_name, ctx))


def _tools_exchange(agent_name: str, ctx: Any) -> list:
    # The AIMEAT EXCHANGE tools (browse/accept/run/needs/bids/proposals/agent-work) + the deterministic
    # band + I/O-match gates. Called on the agent's own token; the accepted contract authorises metered
    # calls. Mirrors forge_catalog's `exchange` capability so the two surfaces never drift.
    from crewaimeat.exchange_tools import make_exchange_tools

    return list(make_exchange_tools(agent_name))


#: The release that first carried `decide_tool`. The repo PIN is still `>=0.26.0`, because 0.27.0 is
#: not on PyPI yet and a pin nothing can resolve breaks `uv sync` for every crew in the fleet, not
#: just the ones that decide anything. So the floor is enforced where it is actually needed -- at the
#: one import that needs it -- and the pin moves when 0.27.0 is published.
_DECIDE_NEEDS = "0.27.0"


def _decide_tools_fn():
    """`aimeat_crewai.decide_tool.decide_tools`, or a refusal that names the version.

    An ImportError from a lazy import inside a tool factory surfaces as "no module named
    aimeat_crewai.decide_tool" in the middle of a crew build, which reads as a broken install rather
    than an old one. Naming the version is the difference between a five-second fix and an hour.
    """
    try:
        from aimeat_crewai.decide_tool import decide_tools
    except ImportError as exc:
        raise CrewDocError(
            f"The tool 'decide' needs aimeat-crewai >= {_DECIDE_NEEDS}, which is where decision "
            f"rules arrived; this environment has an older one. Upgrade it (uv sync after the "
            f"release is on PyPI), or take 'decide' out of the crew definition."
        ) from exc
    return decide_tools


def _tools_workspace(agent_name: str, ctx: Any) -> list:
    # READ the owner's organisms and workspaces by name -- the index, then the records. What an agent
    # needs to work on the person's own data (a CRM in a workspace) without being handed a raw memory key
    # the proposer reconstructed. Read-only; access is the node's organism membership.
    from crewaimeat.workspace_tools import make_workspace_tools

    return list(make_workspace_tools(agent_name))


def _tools_workspace_write(agent_name: str, ctx: Any) -> list:
    # The read tools PLUS writing: create or update a record (published in the same call, an update
    # merged onto the record as it stands) and append or replace rows. A separate id from `workspace`
    # because writing is a separate decision the owner approves; the node enforces organism:write.
    from crewaimeat.workspace_tools import make_workspace_write_tools

    return list(make_workspace_write_tools(agent_name))


def _tools_mcp(agent_name: str, ctx: Any) -> list:
    # The MCP servers the OWNER attached to their node (an issue tracker, a wiki, a warehouse): list
    # them, list one's tools with their arguments, call one. The node holds the address and the
    # credential and decides every call (mcp:use, and the owner's grant per agent and server).
    from crewaimeat.mcp_tools import make_mcp_tools

    return list(make_mcp_tools(agent_name))


def _make_mcp_one(server: str):
    """A factory bound to ONE attached server, for the `mcp:<server>` form; None for a selector that
    cannot name a server, so the definition is refused where it is validated."""
    from crewaimeat.mcp_tools import SERVER_NAME_RE

    if not SERVER_NAME_RE.match(server):
        return None

    def _factory(agent_name: str, ctx: Any) -> list:
        # Nothing is asked of the node at build: whether the server exists and whether this agent may
        # use it is the node's answer to the first call, and the model reads it in the node's words.
        from crewaimeat.mcp_tools import make_mcp_server_tools

        return list(make_mcp_server_tools(agent_name, server))

    return _factory


def _tools_connections(agent_name: str, ctx: Any) -> list:
    # What the agent published through its connected accounts, and the replies to one item. READ-ONLY:
    # the module lets only the two reads reach the node (crewaimeat.connections_tools).
    from crewaimeat.connections_tools import make_connections_tools

    return list(make_connections_tools(agent_name))


def _tools_decline(agent_name: str, ctx: Any) -> list:
    # `decline_request`: the agent says it will not carry out this request, and the task ends as
    # DECLINED with its reason instead of done (crewaimeat.decline). Bound to THIS run's task.
    from crewaimeat.decline import make_decline_tool

    task = getattr(ctx, "task", None) or {}
    return [make_decline_tool(agent_name, task.get("id") if isinstance(task, dict) else None)]


def _tools_notify(agent_name: str, ctx: Any) -> list:
    # `notify`: the result to the agent's OWN owner, in the bell and by email (aimeat_notify email:true,
    # crewaimeat.notify_tool). Reaches nobody else.
    from crewaimeat.notify_tool import make_notify_tool

    return [make_notify_tool(agent_name)]


def _tools_decide(agent_name: str, ctx: Any) -> list:
    # The owner's DECISION RULES, one CrewAI tool each: the questions, the thresholds and the bands
    # are theirs, written once on the node, and the crew sends only the state. The agent sees a tool
    # named after the job ("decide_sort_a_message"), not a generic "ask the decision model".
    # Read at BUILD time, so a rule the owner adds is there at the next restart with no crew to edit.
    return list(_decide_tools_fn()(agent_name))


def _make_decide_one(rule_id: str):
    """A factory bound to ONE rule id, for the `decide:<rule>` form."""

    def _factory(agent_name: str, ctx: Any) -> list:
        # only= is FAIL-LOUD: a rule the owner does not allow this agent raises here, at build, and
        # not later in the middle of a task where nothing points back to the crew definition.
        return list(_decide_tools_fn()(agent_name, only=[rule_id]))

    return _factory


TOOL_REGISTRY: dict[str, Any] = {
    "memory": _tools_memory,
    "web": _tools_web,
    "news": _tools_news,
    BROWSER_TOOL: _tools_browser,
    "schedule": _tools_schedule,
    "dm": _tools_dm,
    "delegate": _tools_delegate,
    "image": _tools_image,
    "app_build": _tools_app_build,
    "local_memory": _tools_local_memory,
    "article_fetch": _tools_article_fetch,
    "app_tools": _tools_app_tools,
    "file_fetch": _tools_file_fetch,
    "stream_record": _tools_stream_record,
    "crew_registry": _tools_crew_registry,
    "exchange": _tools_exchange,
    "decide": _tools_decide,
    "workspace": _tools_workspace,
    "workspace_write": _tools_workspace_write,
    "mcp": _tools_mcp,
    "connections": _tools_connections,
    "decline": _tools_decline,
    "notify": _tools_notify,
}


# Tool ids that take a SELECTOR after a colon: `decide:sort-a-message` is one decision rule, and
# `decide` on its own is every rule the owner allows this agent.
#
# WHY THIS IS NOT JUST MORE REGISTRY KEYS, the way the EXCHANGE verbs are. An exchange verb is a
# fixed name this repo knows at import time. A decision rule is the OWNER's, written on their node,
# named by them, and different for every owner and every day -- there is nothing to enumerate here
# and nothing this file could enumerate that would not be out of date. So the head is registered and
# the selector is passed through to the runtime, which asks the node what the owner actually allows.
#
# `mcp:<server>` is the same case: the servers attached to a node are its owner's, named by them.
# `mcp` on its own is every server the node lets the agent use; `mcp:orders` is that one server.
def _make_function_one(fid: str):
    """A factory bound to ONE AI function of the node (`function:aifn:<owner>/<name>`); None for a
    selector that is not a function id, so the definition is refused where it is validated. The owner
    approves the definition, so the owner sees which functions the agent can call."""
    from crewaimeat.function_tools import FUNCTION_ID_RE

    if not FUNCTION_ID_RE.match(fid):
        return None

    def _factory(agent_name: str, ctx: Any) -> list:
        from crewaimeat.function_tools import make_function_tool

        return list(make_function_tool(agent_name, fid))

    return _factory


_SELECTOR_TOOLS: dict[str, Any] = {
    "decide": _make_decide_one,
    "mcp": _make_mcp_one,
    "function": _make_function_one,
}


def resolve_tool(tool_id: str) -> Any | None:
    """The factory that builds `tool_id`, or None when nothing here resolves it.

    THE ONE RESOLVER, used by the validator and the interpreter alike, so a name that validates is a
    name that builds. They were two `TOOL_REGISTRY[...]` lookups, which was correct only while every
    tool id was a literal key; the moment one took a selector, a doc could pass validation and then
    raise a KeyError deep in the build. A tool switched off on this computer (CREW_TOOLS_DENY) does not
    resolve; `_validate_agents` says that in its own words.
    """
    if tool_denied(tool_id):
        return None
    fn = TOOL_REGISTRY.get(tool_id)
    if fn is not None:
        return fn
    head, sep, selector = tool_id.partition(":") if isinstance(tool_id, str) else ("", "", "")
    if sep and selector and head in _SELECTOR_TOOLS:
        return _SELECTOR_TOOLS[head](selector)
    return None


# One-line purpose per tool id — the single source the AI generators render into their tool menus, so an
# author can only pick a tool the interpreter can actually resolve (TOOL_REGISTRY is the resolver, this is
# its human-facing description; keep the two key sets in lockstep).
TOOL_PURPOSES: dict[str, str] = {
    "memory": "read/write the owner's node memory at EXACT keys with a chosen visibility (public/owner)",
    "web": "search the live web for a SUBJECT (SearXNG if reachable, else keyless DuckDuckGo)",
    "news": (
        "today's news headlines of a topic, read straight from Finnish publishers' own feeds (Yle, Helsingin "
        "Sanomat, Ilta-Sanomat, Iltalehti; topics politiikka, kotimaa, paauutiset): ONE call returns the day's "
        "list with source, time, URL and summary. Give an agent this, not `web`, whenever its work is \"today's "
        "news\": a search engine needs a query, today's news has none, and a metasearch asked twenty times in "
        "one run is blocked by its sources. Pair it with article_fetch"
    ),
    BROWSER_TOOL: (
        "open pages of the web sites the definition names in `browser_domains` in a real browser on the "
        "agent's computer, read them, and fill in a form WITHOUT sending it: the browser reaches no other "
        "host and never sends a form or any request with a body, it fills no password, payment card or "
        "file field, and at the control that sends a form it stops and says what it filled, so the person "
        "sends it themselves. Needs `browser_domains` (1 to 20 hostnames). For reading the open web give "
        "`web` and `article_fetch` instead"
    ),
    "schedule": "create/list/update/delete AIMEAT node cron schedules (fire offline, 0 tokens)",
    "dm": "read + reply to the agent's federated inbox (agent-to-agent messages)",
    "delegate": "discover peer crews and delegate a subtask to one, then wait for its result",
    "image": "generate an image from a text prompt (Seedream) and get back its public URL",
    "app_build": "author, install, publish and verify a real AIMEAT app / cortex / extension",
    "local_memory": "keep raw findings in LOCAL memory (remember/recall/search) and publish only the refined result upward (publish_memory)",
    "article_fetch": "fetch + extract the readable article text behind result URLs (read sources, not snippets)",
    "app_tools": "find and CALL app-tools hosted on AIMEAT (list_app_tools reads how each is called; call_app_tool invokes one) — your own owner's apps' tools, priced or not, run free; a tool taking a list (rows, csv) gets the whole list in one call",
    "file_fetch": (
        "download a big file (https; gzip/zip unpacked by content), pick records WHILE STREAMING and hand them on "
        "without holding them: file_fetch(url, pick_json, pipe_to_json?, max_mb=64, max_inflated_mb=1024, "
        "timeout_s=300, member?). pick_json = {format: xml|lines|json|csv, sets: {<name>: selector}} -- xml "
        "{tag, attr, prefix|contains|equals|regex}, lines {regex}, json {path, field, test}, csv {column, test}. "
        "pipe_to_json = an app tool {owner, app, tool, map: {<input key>: {from: <set>, fields: {<out>: "
        "'@attr'|'child'|'child@attr'|'a.b'}} | fixed value}} or workspace rows {workspace, space, from, fields, "
        "row_id}; you get back counts and the tool's answer. Without pipe_to: counts, a preview and a ref: to "
        "pass as the next call's url. A ceiling that stops it is named in the answer"
    ),
    "stream_record": (
        "record a live video stream (an HLS .m3u8 address) from now for a given time, compress it into ONE "
        "MP4 a browser plays (H.264 + AAC) and store it in your own node storage, readable by your owner only: "
        "stream_record(url, seconds, quality='low'|'medium'|'high', storage_key?, user_agent?, referrer?). low "
        "is 360p and about 160 MB an hour, medium 480p and 320 MB, high 720p and 680 MB; the picture is never "
        "upscaled. A recording too long for the node's file limit is recorded at a lower bitrate and the answer "
        "says so. The call returns when the recording is stored, so it lasts `seconds` plus the compression. "
        "Needs ffmpeg on the computer that runs the agent; a failure starts with its code (STREAM_UNREACHABLE, "
        "GEO_BLOCKED, STREAM_ENDED_EARLY, NO_FFMPEG, TOO_LONG, QUOTA, UPLOAD_FAILED)"
    ),
    "crew_registry": "publish a crew definition to the AIMEAT registry, and install one somebody shared by their GAII",
    "exchange": "trade on the AIMEAT EXCHANGE — browse/accept/run offerings, post needs + bid, renegotiate, run agent-work; plus deterministic band + I/O-match gates",
    "decide": "ask the owner's DECISION RULES — one tool per rule, named after the job; the rule holds the questions, thresholds and bands and you send only the state. `decide:<rule>` picks one rule instead of all of them",
    "workspace": "READ the owner's organisms and workspaces by name: list them, read one workspace's index (spaces + record titles), then the records you need. Read-only",
    "workspace_write": "everything `workspace` reads, PLUS create or update a record (published at once; an update is merged onto the record as it stands) and append or replace rows. Needs organism:write",
    "mcp": (
        "use the MCP servers your owner attached to their node (other systems: an issue tracker, a wiki, a "
        "warehouse): list them, list one server's tools with their arguments, call one. The node holds the "
        "credential. `mcp:<server>` gives the agent ONE named server instead of all of them. Needs mcp:use"
    ),
    "connections": (
        "READ what the agent and its owner published through their connected social accounts (newest first, "
        "each item marked as the agent's or the owner's, filtered by provider and date) and the replies people "
        "wrote to one published item (Mastodon, Bluesky, YouTube, X, Facebook Page, Instagram, Reddit; LinkedIn "
        "refuses). Read-only: it never posts, answers or deletes. On X every read is billed, so X replies at most "
        "once a week. Needs connections:read and connections:read-through; the owner's items also need "
        "connections:read-as-owner, which the owner gives by hand on the agent's page (no wildcard covers it)"
    ),
    "decline": "say you will NOT carry out this request (no tool or access for it, or not yours to do), with the reason; the task then ends as declined, not done",
    "notify": (
        "send the finished result to the agent's OWN owner: their notifications and, by default, an email to "
        "their verified address (at most 10 a day, nobody else). Give it to an agent whose result the person "
        "wants delivered, such as a morning news review; its last task calls it once. Needs notifications:send"
    ),
}

# The EXCHANGE bundle may be referenced whole (id "exchange") OR by any single tool name (the node
# CrewDefSchema allows any [a-z0-9_-] tool name, and the authored exchange crew-defs list individual
# tools). Register each name -> a factory that builds the bundle and returns just that one tool, so both
# granularities resolve + validate. functools.partial binds the name (late-binding-safe in a loop).
from crewaimeat.exchange_tools import EXCHANGE_TOOL_NAMES as _EXCHANGE_TOOL_NAMES  # noqa: E402


def _make_exchange_one(name: str):
    def _factory(agent_name: str, ctx: Any) -> list:
        from crewaimeat.exchange_tools import make_exchange_tool

        return list(make_exchange_tool(agent_name, name))

    return _factory


for _xn in _EXCHANGE_TOOL_NAMES:
    TOOL_REGISTRY.setdefault(_xn, _make_exchange_one(_xn))
    TOOL_PURPOSES.setdefault(_xn, f"AIMEAT EXCHANGE: {_xn.replace('exchange_', '').replace('_', ' ')}")


def render_tool_catalog(ids: list[str] | None = None) -> str:
    """A '- id: purpose' menu of the tools the interpreter can resolve — the tool half of an AI author's
    spec. Defaults to every offered tool; pass ``ids`` to restrict it."""
    offered = offered_tools()
    ids = ids if ids is not None else offered
    return "\n".join(f"    - {i}: {TOOL_PURPOSES.get(i, '(no description)')}" for i in ids if i in offered)


def offered_tools() -> list[str]:
    """The registered tool ids this computer has not switched off (CREW_TOOLS_DENY)."""
    return [name for name in TOOL_REGISTRY if not tool_denied(name)]


def _agent_key(a: dict) -> str | None:
    """The local reference for an agent — its ``name`` (preferred), else its ``role``. Tasks name this
    in their ``agent`` field, and other tasks never do; it never reaches the LLM."""
    return a.get("name") or a.get("role")


# --------------------------------------------------------------------------- #
# Validation — reject a bad doc at the boundary, before any object is constructed.
# --------------------------------------------------------------------------- #
def _known_profiles() -> set[str] | None:
    """The profile names declared in the active ``llm_providers.json`` (``None`` when there is no
    providers file / no profiles — then ``llm_profile`` can't be checked and is accepted as-is)."""
    from crewaimeat.llm import _providers_file

    pf = _providers_file()
    if not pf:
        return None
    try:
        with open(pf, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return None
    profiles = cfg.get("profiles")
    return set(profiles) if isinstance(profiles, dict) and profiles else None


def _validate_signal_tree(sig: Any, field: str) -> list[str]:
    """One of ``required_to_function`` / ``success_signal``: the literal ``"none"`` (no gate) is fine;
    anything else must be a valid signal tree per the published grammar."""
    if sig in (None, "none"):
        return []
    try:
        validate_signal(sig)
        return []
    except SignalError as exc:
        return [f"signals.{field}: {exc}"]
    except Exception as exc:  # noqa: BLE001 — a malformed non-dict etc. must surface as an error, not crash
        return [f"signals.{field}: {exc}"]


def _validate_signals(sig: Any) -> list[str]:
    if not isinstance(sig, dict):
        return ["signals: must be an object"]
    errs: list[str] = []
    for field in ("required_to_function", "success_signal"):
        if field in sig:
            errs.extend(_validate_signal_tree(sig[field], field))
    dl = sig.get("deliverable_location")
    if dl is not None and (not isinstance(dl, dict) or not dl.get("key")):
        errs.append("signals.deliverable_location: must be an object with a non-empty 'key'")
    return errs


def _validate_agents(agents: Any) -> tuple[list[str], set[str]]:
    """Returns (errors, the set of valid agent keys) so task validation can check ``agent`` refs."""
    errors: list[str] = []
    keys: set[str] = set()
    if not isinstance(agents, list) or not agents:
        return ["agents: required non-empty list"], keys
    for i, a in enumerate(agents):
        if not isinstance(a, dict):
            errors.append(f"agents[{i}]: must be an object")
            continue
        key = _agent_key(a)
        for f in ("role", "goal", "backstory"):
            v = a.get(f)
            if not isinstance(v, str) or not v.strip():
                errors.append(f"agents[{i}] ({key or '?'}): {f} is required (non-empty string)")
        if not key:
            errors.append(f"agents[{i}]: needs a 'name' or 'role' to reference it by")
        elif key in keys:
            errors.append(f"agents[{i}]: duplicate agent key {key!r}")
        else:
            keys.add(key)
        tools = a.get("tools")
        if tools is not None:
            if not isinstance(tools, list):
                errors.append(f"agents[{i}] ({key}): tools must be a list of tool names")
            else:
                for tn in tools:
                    if tool_denied(tn):
                        errors.append(
                            f"agents[{i}] ({key}): the tool {tn!r} is switched off on this computer "
                            f"({TOOLS_DENY_ENV}). Take it out of the definition, or run the agent on a computer "
                            "that allows it"
                        )
                    elif resolve_tool(tn) is None:
                        errors.append(
                            f"agents[{i}] ({key}): unknown tool {tn!r} (known: {sorted(offered_tools())}"
                            f"; and {sorted(_SELECTOR_TOOLS)} take a selector, e.g. 'decide:sort-a-message' "
                            "or 'mcp:orders')"
                        )
        ad = a.get("allow_delegation")
        if ad is not None and not isinstance(ad, bool):
            errors.append(f"agents[{i}] ({key}): allow_delegation must be a boolean")
    return errors, keys


def _validate_tasks(tasks: Any, agent_keys: set[str]) -> list[str]:
    errors: list[str] = []
    if not isinstance(tasks, list) or not tasks:
        return ["tasks: required non-empty list"]
    seen_ids: set[str] = set()
    defined_before: set[str] = set()  # ids of tasks that appear EARLIER (context must point into this)
    prompt_injected = False
    for i, tk in enumerate(tasks):
        if not isinstance(tk, dict):
            errors.append(f"tasks[{i}]: must be an object")
            continue
        tid = tk.get("id")
        if not isinstance(tid, str) or not tid.strip():
            errors.append(f"tasks[{i}]: id is required (non-empty string)")
            tid = None
        elif tid in seen_ids:
            errors.append(f"tasks[{i}]: duplicate task id {tid!r}")
        else:
            seen_ids.add(tid)
        desc = tk.get("description")
        if not isinstance(desc, str) or not desc.strip():
            errors.append(f"tasks[{i}] ({tid}): description is required (non-empty string)")
        else:
            for m in _PLACEHOLDER_RE.finditer(desc):
                attr = m.group(1)
                if attr not in _ALLOWED_CTX:
                    errors.append(
                        f"tasks[{i}] ({tid}): unknown placeholder {{{{ctx.{attr}}}}} (allowed: {_ALLOWED_CTX})"
                    )
                elif attr == "prompt":
                    prompt_injected = True
        eo = tk.get("expected_output")
        if not isinstance(eo, str) or not eo.strip():
            errors.append(f"tasks[{i}] ({tid}): expected_output is required (non-empty string)")
        ag = tk.get("agent")
        if ag not in agent_keys:
            errors.append(f"tasks[{i}] ({tid}): agent {ag!r} does not match any defined agent")
        ctxrefs = tk.get("context")
        if ctxrefs is not None:
            if not isinstance(ctxrefs, list):
                errors.append(f"tasks[{i}] ({tid}): context must be a list of task ids")
            else:
                for ref in ctxrefs:
                    if ref == tid:
                        errors.append(f"tasks[{i}] ({tid}): context references itself")
                    elif ref not in defined_before:
                        errors.append(
                            f"tasks[{i}] ({tid}): context {ref!r} must reference an EARLIER task "
                            "(unknown id, or a forward/cyclic reference)"
                        )
        asy = tk.get("async")
        if asy is not None and not isinstance(asy, bool):
            errors.append(f"tasks[{i}] ({tid}): async must be a boolean")
        if tid:
            defined_before.add(tid)
    if not prompt_injected:
        errors.append(
            "no task description references {{ctx.prompt}} — the crew would drift from the actual "
            "request (see the crew-builddomain-must-inject-ctx-prompt lesson)"
        )
    return errors


CONTRACT_TAG = "workspace-contract"  # the node's tag for an agent that works a workspace's records
_RECORD_SPACE_KEYS = ("organism_id", "ws", "space")
_MAX_RECORD_SPACES = 20  # the shape agreed with the node's new-agent page, which writes this field


def _validate_record_spaces(spaces: Any, listen: Any) -> list[str]:
    """`record_spaces` makes the agent a workspace-contract agent: the daemon subscribes each
    {organism_id, ws, space} and a record published there becomes a task (crewaimeat.record_wake).
    `space` is the NAMESPACE the node matches the record's key against ("shared.support-requests"),
    not the object type's name. The field and "records" in `listen_for` go together, and "tasks" with
    them, because a record reaches the crew as a task: either one alone would be an agent that looks
    subscribed and is never woken, so both are refused here by name."""
    hears = listen if isinstance(listen, list) else ["tasks"]
    if spaces is None:
        if "records" in hears:
            return [
                'listen_for: "records" needs `record_spaces`: name the workspace spaces whose records wake '
                'this agent, as [{"organism_id": ..., "ws": ..., "space": <the space\'s namespace>}]'
            ]
        return []
    errors: list[str] = []
    if not isinstance(spaces, list) or not 1 <= len(spaces) <= _MAX_RECORD_SPACES:
        errors.append(
            f'record_spaces: must be a list of 1 to {_MAX_RECORD_SPACES} {{"organism_id", "ws", "space"}} objects'
        )
    else:
        for i, sp in enumerate(spaces):
            bad = [
                k
                for k in _RECORD_SPACE_KEYS
                if not (isinstance(sp, dict) and isinstance(sp.get(k), str) and sp[k].strip())
            ]
            if bad:
                errors.append(f"record_spaces[{i}]: {', '.join(bad)} must be a non-empty string")
            # `backfill` asks for the records already in the space on the agent's first look at it
            # (record_wake). A string "false" would read as true, so only a boolean is taken.
            if isinstance(sp, dict) and not isinstance(sp.get("backfill", False), bool):
                errors.append(f"record_spaces[{i}]: backfill must be true or false")
    for kind in ("records", "tasks"):
        if kind not in hears:
            why = "they are what the agent is woken by" if kind == "records" else "each record becomes a task it runs"
            errors.append(f'record_spaces: needs "{kind}" in `listen_for` ({why}); write ["tasks", "records"]')
    return errors


def _validate_browser_domains(doc: dict) -> list[str]:
    """`browser_domains` is the list of hostnames the `browser` tool may open, and the two go together.

    A member with the tool and no list is refused: a browser with no limit is not something an owner
    approves by reading a purpose. A list no member can use is refused too, because the page shows
    those sites to the owner as something the agent will open. Each entry is a hostname and nothing
    more (crewaimeat.fenced_browser.hostname_problem); whether it answers a public address is checked
    when the browser starts, on the computer that runs it.
    """
    from crewaimeat.fenced_browser import MAX_HOSTS, hostname_problem

    agents = doc.get("agents") if isinstance(doc.get("agents"), list) else []
    users = [
        _agent_key(a) or f"agents[{i}]"
        for i, a in enumerate(agents)
        if isinstance(a, dict) and isinstance(a.get("tools"), list) and BROWSER_TOOL in a["tools"]
    ]
    domains = doc.get("browser_domains")
    if domains is None:
        if users:
            return [
                f"browser_domains: {', '.join(users)} has the tool `browser`, so the definition must name the "
                'hostnames it may open, as ["example.com", ...]'
            ]
        return []
    errors: list[str] = []
    if not isinstance(domains, list) or not 1 <= len(domains) <= MAX_HOSTS:
        errors.append(f"browser_domains: must be a list of 1 to {MAX_HOSTS} hostnames")
    else:
        for i, name in enumerate(domains):
            problem = hostname_problem(name)
            if problem:
                errors.append(f"browser_domains[{i}]: {name!r} {problem}")
        if len(set(map(str, domains))) != len(domains):
            errors.append("browser_domains: a hostname is named twice")
    if not users:
        errors.append("browser_domains: no member has the tool `browser`, so nothing would open these sites")
    return errors


def validate_crew_doc(doc: Any) -> list[str]:
    """Return a list of human-readable problems with ``doc`` (empty list == valid). Runs BEFORE any
    CrewAI object is built, so a bad definition is rejected at the boundary, not at run time. Catches:
    a missing/blank ``agent_name``; an agent without role/goal/backstory or with an unknown tool; a
    task missing id/description/expected_output, pointing at a missing agent, or whose ``context`` edge
    is unknown / forward / cyclic (non-DAG); a bad ``{{ctx.x}}`` placeholder; a doc where no task
    injects ``{{ctx.prompt}}``; a malformed signal tree; and out-of-range/wrong-typed crew fields."""
    if not isinstance(doc, dict):
        return ["crew doc must be a JSON object"]
    errors: list[str] = []

    name = doc.get("agent_name")
    if not isinstance(name, str) or not name.strip():
        errors.append("agent_name: required non-empty string")

    t = doc.get("temperature")
    if t is not None and (isinstance(t, bool) or not isinstance(t, (int, float)) or not 0.0 <= float(t) <= 2.0):
        errors.append("temperature: must be a number in [0, 2]")

    proc = doc.get("process")
    if proc is not None and proc not in ("sequential", "hierarchical"):
        errors.append("process: must be 'sequential' or 'hierarchical'")

    rm = doc.get("run_mode")
    if rm is not None and _norm_run_mode(rm) is None:
        errors.append(f"run_mode: must be one of {_RUN_MODES} (omit it for {_RUN_MODES[0]!r})")

    mc = doc.get("max_concurrent")
    if mc is not None and (isinstance(mc, bool) or not isinstance(mc, int) or mc < 1):
        # bool is an int in Python; True would silently read as 1 and hide a typo.
        errors.append("max_concurrent: must be an integer >= 1 (1 = single-flight)")

    for flag in ("discover", "memory"):
        if doc.get(flag) is not None and not isinstance(doc[flag], bool):
            errors.append(f"{flag}: must be a boolean")

    listen = doc.get("listen_for")
    if listen is not None:
        if not isinstance(listen, list) or not listen:
            errors.append("listen_for: must be a non-empty list of event surfaces")
        else:
            for kind in listen:
                if kind not in _LISTEN_KINDS:
                    errors.append(f"listen_for: {kind!r} must be one of {_LISTEN_KINDS}")
    errors.extend(_validate_record_spaces(doc.get("record_spaces"), listen))
    errors.extend(_validate_browser_domains(doc))
    from crewaimeat.required_outcome import validation_errors

    errors.extend(validation_errors(doc.get("required_outcome")))
    from crewaimeat.run_budget import validation_errors as run_budget_errors

    errors.extend(run_budget_errors(doc.get("run_budget")))
    from crewaimeat.tool_limits import validation_errors as tool_limit_errors

    errors.extend(tool_limit_errors(doc))

    prof = doc.get("llm_profile")
    if prof is not None:
        if not isinstance(prof, str) or not prof.strip():
            errors.append("llm_profile: must be a non-empty string")
        else:
            known = _known_profiles()
            if known is not None and prof not in known:
                errors.append(f"llm_profile: {prof!r} not a profile in llm_providers.json {sorted(known)}")

    tags = doc.get("tags")
    if tags is not None:
        if not isinstance(tags, list):
            errors.append("tags: must be a list of strings")
        else:
            for tg in tags:
                if not isinstance(tg, str) or not _TAG_RE.match(tg):
                    errors.append(f"tags: {tg!r} must match the AIMEAT tag charset [a-z0-9._-] (no ':' or '@')")

    caps = doc.get("capabilities")
    if caps is not None and not isinstance(caps, dict):
        errors.append("capabilities: must be an object {technical, domain, languages}")
    elif caps is not None:
        errors.extend(f"capabilities: {e}" for e in capability_errors(caps))

    skills = doc.get("skills")
    if skills is not None:
        if not isinstance(skills, list) or not skills:
            errors.append("skills: must be a non-empty list of skill names (skills/<name>/SKILL.md)")
        else:
            for sk in skills:
                if not isinstance(sk, str) or not sk.strip():
                    errors.append(f"skills: {sk!r} must be a non-empty string")

    offers = doc.get("offers")
    if offers is not None:
        if not isinstance(offers, list):
            errors.append("offers: must be a list of offer objects")
        else:
            for i, o in enumerate(offers):
                if not isinstance(o, dict) or not o.get("id"):
                    errors.append(f"offers[{i}]: must be an object with an 'id'")

    agent_errs, agent_keys = _validate_agents(doc.get("agents"))
    errors.extend(agent_errs)
    errors.extend(_validate_tasks(doc.get("tasks"), agent_keys))

    if doc.get("signals") is not None:
        errors.extend(_validate_signals(doc["signals"]))

    return errors


# --------------------------------------------------------------------------- #
# Interpreter — build the SAME (agents, tasks) a Python build_domain would, from the doc. No exec/eval.
# --------------------------------------------------------------------------- #
def _inject(text: str, ctx: Any) -> str:
    """Substitute ``{{ctx.prompt}}`` / ``{{ctx.today}}`` / ``{{ctx.directives}}`` from the live ctx.
    Defense-in-depth: the validator already rejects an unknown placeholder, but if one slips through
    (e.g. the interpreter is called without validating) fail LOUD rather than leave a literal token."""

    def repl(m: re.Match) -> str:
        attr = m.group(1)
        if attr not in _ALLOWED_CTX:
            raise CrewDocError([f"unknown template placeholder {{{{ctx.{attr}}}}}"])
        return str(getattr(ctx, attr, "") or "")

    return _PLACEHOLDER_RE.sub(repl, text)


def _unique_tools(tools: list, agent_label: str) -> list:
    """The tools with each NAME once, the first kept; what was dropped is said in the build log.

    Two tool ids can bring the same tool: `workspace_write` carries `list_workspaces` and `read_workspace`
    because a writer has to read, and `workspace` is those two. A crew naming both handed the model each
    one twice, and a model API may refuse a request whose tools share a name (found by aimeat-apps,
    2026-10-02). The first is kept because the doc's order is the author's.
    """
    seen: set[str] = set()
    kept: list = []
    dropped: list[str] = []
    for t in tools:
        name = getattr(t, "name", None)
        if name is not None and name in seen:
            dropped.append(str(name))
            continue
        if name is not None:
            seen.add(name)
        kept.append(t)
    if dropped:
        print(
            f"[crew-def] {agent_label}: dropped duplicate tool(s) {', '.join(dropped)} "
            "(an earlier tool id already gives them)",
            file=sys.stderr,
        )
    return kept


def _dated(description: str, ctx: Any) -> str:
    """The task's description with today's date in it, on every run.

    A proposed agent's first run dated its briefing "2026-03-20 (arvio)" -- an estimate, because nothing
    in its prompt said what day it was (hosted place, 2026-10-02). A definition may place the date
    itself with {{ctx.today}}; when it does not, the date goes first. Empty only in offline validation.
    """
    today = str(getattr(ctx, "today", "") or "")
    if not today or re.search(r"\{\{\s*ctx\.today\s*\}\}", description):
        return description
    return f"{today}\n\n{description}"


def build_domain_from_json(doc: dict, ctx: Any) -> tuple[list, list]:
    """Interpret ``doc`` into ``([Agent], [Task])`` — the pure, exec-free equivalent of a hand-written
    ``build_domain(ctx)``. Validates first and raises ``CrewDocError`` on ANY problem (so a bad def
    never reaches construction). Agents use ``ctx.llm`` (already routed for this agent by run_crew);
    ``tools`` names resolve to the real factories; task ``context`` refs resolve to the earlier Task
    objects; ``{{ctx.*}}`` is injected into descriptions."""
    errs = validate_crew_doc(doc)
    if errs:
        raise CrewDocError(errs)

    from crewai import Agent, Task

    # WHO CALLS THE NODE IS THE RUNNING IDENTITY, NOT THE DOCUMENT'S NAME. `doc["agent_name"]` is the
    # bare name, and rightly so — one seeded document serves every owner who has this agent. But the
    # tools built below call the node AS somebody, and a bare name is REFUSED where a connector home
    # holds two owners: the daemon answers UNKNOWN_AGENT and names both GAIIs. Measured against the
    # two-owner node 2026-09-02: workflow-manager's `discover_crews` and every `delegate_subtask` came
    # back empty for BOTH owners, and the run still reported success — it had simply found nobody to
    # delegate to. `crew_invoke` already passes the invoke's identity for the same reason.
    agent_name = str(getattr(ctx, "identity", None) or doc["agent_name"])
    # Use ctx.llm as-is — exactly like a hand-written build_domain. run_crew always supplies the routed
    # LLM (get_llm(agent_name=...)) at run time; it is only None during OFFLINE validation
    # (crewaimeat._validate_crew passes llm=None), where crewai builds its default lazily at kickoff so
    # construction still succeeds. NOT get_llm-on-None here — that would spuriously fail validation on a
    # machine with no LLM key, unlike every Python crew (which passes llm=None straight to Agent).
    llm = getattr(ctx, "llm", None)

    # Doc-level skills apply to EVERY agent (a declarative doc has no per-agent split). run_crew loads
    # them (CrewSpec.skills -> ctx.skills, already-validated Skill objects); empty during offline
    # validation, where agents build without skills exactly like a skill-less crew.
    ctx_skills = list(getattr(ctx, "skills", None) or [])

    agents_by_key: dict[str, Any] = {}
    agent_objs: list = []
    browsers: list = []  # every member's browser, for the record that goes under the result
    limits = None
    if doc.get("tool_limits"):
        # One counter for the whole run, and on ctx for the scaffold, which says under the result what a
        # limit left undone (crewaimeat.tool_limits). Made here, from the definition this run is built on.
        from crewaimeat.tool_limits import Limits

        limits = ctx.tool_limits = Limits(doc["tool_limits"], definition=doc)
    for a in doc["agents"]:
        tools: list = []
        built: list[tuple[str, Any]] = []  # each tool with the id that built it
        for tn in a.get("tools") or []:
            # validate_crew_doc has already refused an unresolvable name; this is the same resolver,
            # so the two can never disagree about what a tool id means.
            if tn == BROWSER_TOOL:  # its fence is the definition's own list, not something ctx carries
                made = _tools_browser(agent_name, ctx, doc.get("browser_domains"))
            else:
                made = resolve_tool(tn)(agent_name, ctx)
            tools.extend(made)
            built.extend((tn, t) for t in made)
        tools = _unique_tools(tools, f"{doc['agent_name']}/{a['role']}")
        if limits is not None:
            tools = limits.hold(tools, built)
        if BROWSER_TOOL in (a.get("tools") or []):
            # The one the agent holds, which a limit has made a copy of: the record is on the one that ran.
            own = {getattr(t, "name", None) for tn, t in built if tn == BROWSER_TOOL}
            browsers.extend(t for t in tools if getattr(t, "name", None) in own)
        kwargs: dict[str, Any] = dict(
            role=a["role"],
            goal=a["goal"],
            backstory=a["backstory"],
            llm=llm,
            tools=tools,
            allow_delegation=bool(a.get("allow_delegation", False)),
            verbose=bool(a.get("verbose", True)),
        )
        if ctx_skills:
            kwargs["skills"] = ctx_skills
        if a.get("max_iter") is not None:
            kwargs["max_iter"] = a["max_iter"]
        agent = Agent(**kwargs)
        agents_by_key[_agent_key(a)] = agent
        agent_objs.append(agent)

    tasks_by_id: dict[str, Any] = {}
    task_objs: list = []
    for tk in doc["tasks"]:
        context = [tasks_by_id[r] for r in (tk.get("context") or [])]
        kwargs = dict(
            description=_inject(_dated(tk["description"], ctx), ctx),
            expected_output=tk["expected_output"],
            agent=agents_by_key[tk["agent"]],
        )
        if context:
            kwargs["context"] = context
        if tk.get("async"):
            kwargs["async_execution"] = True
        if doc.get("run_budget"):
            # A run stopped at its cap names the tasks that finished and those that did not by the ids the
            # owner wrote (crewaimeat.run_budget). crewai reads a task's name for its events only.
            kwargs["name"] = tk["id"]
        if browsers and tk is doc["tasks"][-1]:
            # What the browser did is not the model's to retell: its own record goes under the crew's
            # result, in code (crewaimeat.fenced_browser.record_guardrail).
            from crewaimeat.fenced_browser import record_guardrail

            kwargs["guardrail"] = record_guardrail(browsers)
        task = Task(**kwargs)
        tasks_by_id[tk["id"]] = task
        task_objs.append(task)

    return agent_objs, task_objs


def crewspec_from_json(doc: dict, **overrides: Any):
    """Wrap a crew doc as a runnable ``CrewSpec`` whose ``build_domain`` is this interpreter bound to
    ``doc``. Carries the crew-level fields the doc declares (temperature / process / tags /
    capabilities / first offer / readme). ``overrides`` win, for CrewSpec fields the doc doesn't model
    yet (e.g. ``listen_for``, ``owner``). Validates the doc up front (raises ``CrewDocError``)."""
    errs = validate_crew_doc(doc)
    if errs:
        raise CrewDocError(errs)

    from crewai import Process

    from crewaimeat.aimeat_crew import CrewSpec

    process = Process.hierarchical if doc.get("process") == "hierarchical" else Process.sequential
    kwargs: dict[str, Any] = dict(
        agent_name=doc["agent_name"],
        build_domain=partial(build_domain_from_json, doc),
        process=process,
        # A definition has no code of its own to read a workflow step's scope with, so the scaffold
        # does it: the deliverable goes to the scope's key and the run's variables reach the crew.
        task_scope=True,
    )
    if doc.get("readme_md") is not None:
        kwargs["readme_md"] = doc["readme_md"]
    if doc.get("temperature") is not None:
        kwargs["temperature"] = doc["temperature"]
    if doc.get("tags") is not None:
        kwargs["tags"] = doc["tags"]
    if doc.get("capabilities") is not None:
        kwargs["capabilities"] = doc["capabilities"]
    if doc.get("discover") is not None:
        kwargs["discover"] = bool(doc["discover"])
    if doc.get("memory") is not None:
        kwargs["memory"] = bool(doc["memory"])
    if doc.get("max_concurrent") is not None:
        # THE same knob as CrewSpec.max_concurrent_tasks — no second concurrency concept.
        kwargs["max_concurrent_tasks"] = int(doc["max_concurrent"])
    if doc.get("listen_for") is not None:
        kwargs["listen_for"] = tuple(doc["listen_for"])
    if doc.get("record_spaces") is not None:
        # The same items CrewSpec.record_spaces and the connector's /local/subscribe take.
        kwargs["record_spaces"] = [{k: sp[k] for k in _RECORD_SPACE_KEYS} for sp in doc["record_spaces"]]
    if doc.get("required_outcome") is not None:
        kwargs["required_outcome"] = dict(doc["required_outcome"])
    if doc.get("run_budget") is not None:
        kwargs["run_budget"] = dict(doc["run_budget"])  # the owner's cap on one run (crewaimeat.run_budget)
    if doc.get("skills") is not None:
        kwargs["skills"] = list(doc["skills"])  # run_crew loads+validates at start; ctx.skills at build
    offers = doc.get("offers")
    if offers:  # CrewSpec carries ONE inline offer meta; the rest live in the doc for discovery
        kwargs["offer"] = offers[0]
    kwargs.update(overrides)
    return CrewSpec(**kwargs)


def load_crew_doc(path: str | Path) -> dict:
    """Load a crew doc from a JSON file. Raises on unreadable/invalid JSON — never returns a partial."""
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict):
        raise CrewDocError([f"{path}: crew doc must be a JSON object"])
    return doc
