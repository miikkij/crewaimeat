"""The permissions an agent asks for when it is approved: one list, for every place that registers one.

WHY ASK AT ALL. A connector that names no scopes gets the node's defaults, and the owner has to know
to tick more on the consent page. Nobody did: on a sold seat the crew's identity push
(`PATCH /v1/agents/concierge/tags`) needed agent:write, the agent held the four defaults, and the run
exited 0 with every write refused (2026-09-29). Since aimeat 3.21.0, `aimeat connect --scopes a,b,c`
puts the scopes in the device-authorization request, the consent page shows them, and the node keeps
what was asked beside what was granted. (That push needs no word of its own since aimeat-protocol
bcd4027ed, and is skipped when the node already holds the tags; what remains to ask for is what a
crew's TOOLS need, and the defaults.)

THE DEFAULTS ARE IN THE LIST ON PURPOSE. For a NEW agent the node grants what was requested INSTEAD of
its default (routes/agents/device-auth.ts v1.9.0), so a request that named only what the scaffold needs
beyond the defaults would approve an agent with no memory access -- and memory is where every crew puts
its deliverable. `NODE_DEFAULT_SCOPES` is the node's stock default (config.ts, AIMEAT_DEFAULT_AGENT_SCOPES);
an operator can change theirs, and a crew still needs these whatever the node's default says.

NOT ON A RE-APPROVAL. For an agent that already exists, requested scopes REPLACE what it holds (only the
scopes no wildcard carries survive). Asking again would cut an agent the owner gave `*` down to this list
without anyone deciding that. A reconnect that names nothing keeps what the owner granted, which is the
node's own rule, so a caller asks only when it is registering an agent for the first time -- or when the
point of reconnecting is to change the scopes (agency 2.0's reconnect).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

# The node's stock default for an agent that names nothing (aimeat config.ts SHIPPED_DEFAULT_AGENT_SCOPES).
# Four words until node 4.0.0, eight since. The four that came with it are not decoration: GET /v1/agents
# asks agent:read from 4.0.0, and every start read the agent's own row there before its tags push
# (aimeat_crew._node_tags, which reads the public profile since 2026-11-01). With the old copy here a
# new agent was approved WITHOUT it and that read was refused; aimeat-commercial met the same word on
# 2026-10-20 as a spawner that ran no agent. Tools that list the owner's agents still need it. Found 2026-11-01 when the live suites, dark since
# 4.0.0, ran again. tests/test_run_refusals_live.py measures this list against a real node.
NODE_DEFAULT_SCOPES: tuple[str, ...] = (
    "memory:read",
    "memory:write",
    "memory:delete",
    "catalogue:read",
    "organism:read",
    "agent:read",
    "messages:send",
    "storage:write",
)

# What a run of EVERY agent needs beyond the defaults: NOTHING, measured against the routes a run
# calls (aimeat-protocol main, 2026-10-02):
#   the deliverable, the README, `crews.runtime.<name>`     aimeat_memory_write        memory:write (a default)
#   its own tags, on every start                            aimeat_agent_tags_set      no word for its OWN record
#                                                           since bcd4027ed (requireScopeUnlessSelf); an older
#                                                           node wants agent:write, and the push is SKIPPED
#                                                           when the node already holds the tags
#                                                           (aimeat_crew._set_tags_if_changed)
#   its own capabilities, runtime, onboarding steps         ..._capabilities_report,   no word (SCOPE_EXEMPT_TOOLS)
#                                                           ..._runtime_report
#   its own tasks: list, plan, close, fail                  aimeat_task_*              no word (isOwnTask)
# The four words that were here, and why each left:
#   agent:write     the tags push -- no longer needed for the agent's own record, and it is also the word
#                   that lets an agent approve a new agent by itself (routes/agents/device-auth.ts), which
#                   the basic agents must never hold: the concierge reads messages from strangers.
#   task:write      creating an `agent_task` schedule (schedule-gate.ts) and starting a sibling's task --
#                   a crew that wires `schedule` asks for it through forge_catalog; closing its OWN task
#                   never needed it.
#   workflow:read   GET /v1/schedules -- the same `schedule` capability, the retire probe and agency 2.0.
#   wallet:read     GET /v1/ledger/usage -- `crewaimeat costs`, pulse and agency 2.0's costs view, all
#                   read by a probe or a product, not by a crew's run.
# A crew's EXTRA needs come from the tools it wired (forge_catalog.required_scopes); agency 2.0 names what
# its own features call as every agent it manages (aimeatagency.connect.REQUIRED_SCOPES).
REQUIRED_SCOPES: tuple[str, ...] = ()

# What EVERY agent this runtime runs writes with, whatever its job: the deliverable goes to memory.
# Measured 2026-10-02 by aimeat-protocol on a sandbox: an agent proposed with memory:read alone read its
# data and then failed -- the node refused aimeat_memory_write, the task ended `failed` and the spawner
# logged exit 3. So a proposal carries this beside what the job needs, and `crew.menu` states it as
# `required_scopes` so a proposer reads it from the runtime instead of carrying a copy that falls behind
# (the node keeps its own copy, data/crew-runtime-scopes.ts, only as the fallback for an agent with no
# runtime yet). agent:write is NOT in it and must not be: see REQUIRED_SCOPES above.
RUNTIME_WRITE_SCOPES: tuple[str, ...] = ("memory:write",)

# What every run READS with: the owner's model choice (`crews.llm.default` and the agent's own key,
# llm_choice._read), a node-defined agent's definition (`crews.registry.<name>`), the record memo of a
# workspace-contract agent and the records a `required_outcome` names. The node gives this word to every
# proposal too (data/crew-runtime-scopes.ts); until 2026-12-20 `crew.menu` named only the write, and the
# concierge's proposer added the read by hand (compute_scopes).
RUNTIME_READ_SCOPES: tuple[str, ...] = ("memory:read",)

# THE NODE ROAD (llm_choice `{kind:'node'}`): the crew's model calls go to the node's /v1/llm, which
# requires `ai:use` (aimeat routes/llm-proxy.ts). Asked for whenever the owner routes the agent there.
NODE_ROAD_SCOPES: tuple[str, ...] = ("ai:use",)


def runtime_scopes(*, node_road: bool) -> list[str]:
    """What every run reads and writes with, plus what the node road needs when the agent takes it."""
    return scope_list(agent_needs(node_road=node_road))


# The connector release whose `connect` takes `--scopes`. An older CLI refuses an undeclared option and
# the whole registration fails, so a caller that cannot vouch for its connector checks this first.
SCOPES_FLAG_SINCE = "3.21.0"


def requested_scopes(extra: Iterable[str] = ()) -> list[str]:
    """Defaults, then what the scaffold needs, then `extra` (a crew's own tools), each once, in order."""
    out: list[str] = []
    for s in (*NODE_DEFAULT_SCOPES, *REQUIRED_SCOPES, *extra):
        s = str(s).strip()
        if s and s not in out:
            out.append(s)
    return out


def scopes_args(extra: Iterable[str] = ()) -> list[str]:
    """The two argv elements for `aimeat connect`: ["--scopes", "a,b,c"]."""
    return ["--scopes", ",".join(requested_scopes(extra))]


# =====================================================================================================
# ONE ANSWER: WHAT AN AGENT NEEDS, AND WHY (suositus 05, 2026-12-20)
#
# Four places listed an agent's permissions by hand: this module (the runtime's own), concierge_propose
# (a proposed agent's tools), forge_catalog (a forged crew's tools) and aimeat-commercial's first start
# of a sold place, which wrote the concierge's list into its own source and patched it after three
# outages (2.10., 4.10., 20.10.2026; on 20.10 the concierge had done no work on any sold place for 11
# days). The node keeps more copies (data/basic-agents.ts, public/js/services/agent-draft-known.js).
# `agent_needs` is the one function; `crewaimeat scopes` prints it as JSON with no running agent and no
# crewai import, and `crew.menu` sends each tool's row so the node can add a definition up itself.
#
# THIS MODULE IMPORTS NOTHING THAT IMPORTS crewai, on purpose: the container's first start calls the
# command before any agent exists, and the tool modules (workspace_tools, mcp_tools, ...) import the
# scaffold. So the table lives here and THEY read it, never the other way round.
#
# EVERY TOOL HAS A ROW, ALSO A TOOL THAT NEEDS NO WORD: the row says why it needs none, and
# tests/test_agent_scopes.py fails when crew_def.TOOL_REGISTRY or forge_catalog.CATALOG holds a tool
# this table does not. Each word below was read from the node's code of 2026-12-20 (aimeat 4.9.0:
# tool-catalog definitions via security/scope-word-snapshot.json, or the REST route's requireScope).
# =====================================================================================================


@dataclass(frozen=True)
class ToolNeed:
    """The node words one tool (or role) needs, and why, in the node's own terms."""

    scopes: tuple[str, ...]
    why: str


@dataclass(frozen=True)
class Need:
    """One word an agent needs: the word, why, and what brought it (default | runtime | node-road |
    tool:<id> | role:<id>)."""

    scope: str
    because: str
    source: str

    def as_dict(self) -> dict:
        return {"scope": self.scope, "because": self.because, "from": self.source}


# The node's words no wildcard carries (`*` or `<area>:*`): the owner gives each one by hand on the
# agent's page (aimeat scope-coverage.ts SCOPES_OUTSIDE_WILDCARD). A proposer holding `*` still does
# not hold them, so a proposal leaves them out and names them (concierge_propose.NO_WILDCARD).
OUTSIDE_WILDCARD: frozenset[str] = frozenset({"connections:read-as-owner"})

# The node's task start floor (aimeat services/agent/task-rules.ts TASK_START_FLOOR): an agent holding
# one of these BY NAME starts no task until the owner starts it or accepts the word for that agent. A
# tool that needs one says so in its `why`, because the owner pays for that word in every task.
TASK_START_FLOOR: frozenset[str] = frozenset(
    {
        "commerce:buy",
        "exchange:write",
        "connections:use",
        "outbound:send",
        "messages:send-as-owner",
        "messages:delete-as-owner",
        "memory:purge",
    }
)

_NO_NODE = "calls no node route that asks a word"

# Every tool id a definition may name (crew_def.TOOL_REGISTRY), every forge_catalog capability, and the
# tools only a Python crew has (marked "crew file only"). Keyed by the tool id the definition uses.
TOOL_NEEDS: dict[str, ToolNeed] = {
    "memory": ToolNeed(
        ("memory:read", "memory:write"),
        "aimeat_memory_read / aimeat_memory_write at exact keys",
    ),
    "web": ToolNeed((), f"{_NO_NODE}: SearXNG or DuckDuckGo from the agent's own computer"),
    "news": ToolNeed((), f"{_NO_NODE}: the publishers' RSS feeds from the agent's own computer"),
    "article_fetch": ToolNeed((), f"{_NO_NODE}: plain HTTP from the agent's own computer"),
    "browser": ToolNeed((), f"{_NO_NODE}: a fenced Chromium on the agent's own computer"),
    "local_memory": ToolNeed((), f"{_NO_NODE}: findings stay on the agent's computer until the run publishes"),
    "decline": ToolNeed((), "ends the agent's OWN task as declined, which takes no word (isOwnTask)"),
    "schedule": ToolNeed(
        ("workflow:read", "task:write"),
        "GET /v1/schedules asks workflow:read; aimeat_schedule_create and an agent_task schedule ask "
        "task:write (schedule-gate.ts)",
    ),
    "dm": ToolNeed(
        ("messages:read", "messages:send"),
        "aimeat_dm_inbox / aimeat_dm_thread ask messages:read (without it a DM wake says only that a "
        "message arrived), aimeat_dm_send and the reply ask messages:send",
    ),
    "delegate": ToolNeed(
        ("agent:read", "task:write"),
        "aimeat_agents_list asks agent:read (finding the crew to hand to), aimeat_task_create on the "
        "other agent and the worker rating (POST .../tasks/:id/rate) ask task:write",
    ),
    "image": ToolNeed(
        ("storage:write",),
        "the generated image is uploaded through POST /v1/storage (presigned), which asks storage:write; "
        "a node-made image also takes the node road's ai:use",
    ),
    "app_build": ToolNeed(
        ("app:write", "cortex:write", "ext:write"),
        "POST /v1/apps asks app:write; installing a cortex cortex:write; activating an extension ext:write",
    ),
    "app_tools": ToolNeed(
        ("exchange:invoke", "ext:invoke"),
        "aimeat_app_tool_invoke asks exchange:invoke for the call and ext:invoke because the backing "
        "extension action runs with the agent's own token",
    ),
    "file_fetch": ToolNeed(
        ("exchange:invoke", "ext:invoke", "organism:write"),
        "the picked records are piped to an app tool (exchange:invoke, ext:invoke) or appended as "
        "workspace rows (aimeat_workspace_rows_append asks organism:write)",
    ),
    "stream_record": ToolNeed(
        ("storage:write", "provenance:write"),
        "the recording is uploaded through POST /v1/storage (storage:write) with its provenance declared "
        "as original, which asks provenance:write (refused whole without it)",
    ),
    "crew_registry": ToolNeed(
        ("memory:read", "memory:write"),
        "aimeat_crew_publish asks memory:write; listing and installing a shared definition read memory",
    ),
    "exchange": ToolNeed(
        ("exchange:read", "exchange:write", "ext:invoke"),
        "the EXCHANGE routes ask exchange:read (proposals, work list) and exchange:write (accept, needs, "
        "bids, decide, start and deliver work); running an accepted offering runs its extension action "
        "(ext:invoke). exchange:write is on the node's task start floor: the owner starts or accepts",
    ),
    "decide": ToolNeed(("ai:use",), "aimeat_decide (POST /v1/ai/decide) asks ai:use"),
    "workspace": ToolNeed(
        ("organism:read",),
        "reading an organism's workspaces (aimeat_workspace_read and the index) asks organism:read",
    ),
    "workspace_write": ToolNeed(
        ("organism:read", "memory:write", "organism:write"),
        "the reads (organism:read); a record is written as a draft (aimeat_workspace_write asks "
        "memory:write) and published, and rows are appended or replaced (organism:write)",
    ),
    "mcp": ToolNeed(
        ("mcp:use",),
        "aimeat_mcp_call asks mcp:use, and the node lets the two lists through on it too (measured "
        "2026-10-12: mcp:use alone listed, listed the tools and called one)",
    ),
    "connections": ToolNeed(
        ("connections:read", "connections:read-through", "connections:read-as-owner"),
        "GET /v1/connections/attempts asks connections:read, the replies POST asks "
        "connections:read-through, the owner's items connections:read-as-owner (no wildcard carries it)",
    ),
    "notify": ToolNeed(("notifications:send",), "aimeat_notify (POST /v1/notifications) asks notifications:send"),
    # ---- tools only a Python crew file has (crew file only); a definition cannot name these ----
    "vision": ToolNeed(
        ("ai:use",),
        "crew file only: an attached image is read through POST /v1/ai/complete, which asks ai:use",
    ),
    "dm_attach": ToolNeed(
        ("storage:write",),
        "crew file only: a file or image attached to a reply is uploaded through POST /v1/storage",
    ),
    "delegate_dm": ToolNeed(
        ("agent:read", "messages:send"),
        "crew file only: the specialist is found in aimeat_agents_list (agent:read) and handed the "
        "request as a federated message (aimeat_dm_send asks messages:send)",
    ),
    "propose_agent": ToolNeed(
        ("memory:write", "memory:delete", "task:write", "agent:read"),
        "crew file only: aimeat_agent_propose asks memory:write; a promised schedule waits under a memory "
        "key and is deleted once made (memory:delete), made with POST /v1/agents/:name/schedules "
        "(task:write) after aimeat_agents_list shows the agent exists (agent:read)",
    ),
}

# The EXCHANGE tools may be named one by one (exchange_tools.EXCHANGE_TOOL_NAMES). Each one's words,
# read off the route it calls; the two gates are arithmetic on this computer.
_EXCHANGE_ONE: dict[str, tuple[str, ...]] = {
    "exchange_browse": (),
    "exchange_detail": (),
    "exchange_accept": ("exchange:write",),
    "exchange_run": ("ext:invoke",),
    "exchange_post_need": ("exchange:write",),
    "exchange_bid": ("exchange:write",),
    "exchange_proposals": ("exchange:read",),
    "exchange_proposal_decide": ("exchange:write",),
    "exchange_work_list": ("exchange:read",),
    "exchange_work_start": ("exchange:write",),
    "exchange_work_deliver": ("exchange:write",),
    "exchange_match_score": (),
    "exchange_band_decide": (),
}
for _name, _words in _EXCHANGE_ONE.items():
    TOOL_NEEDS[_name] = ToolNeed(
        _words,
        f"EXCHANGE {_name.removeprefix('exchange_').replace('_', ' ')}: "
        + (", ".join(_words) + " on the route it calls" if _words else f"{_NO_NODE} (a public read or arithmetic)")
        + ("; exchange:write is on the node's task start floor" if "exchange:write" in _words else ""),
    )

# Tool ids that take a selector after a colon (crew_def._SELECTOR_TOOLS): the head's words, whatever the
# selector names.
SELECTOR_NEEDS: dict[str, ToolNeed] = {
    "mcp": ToolNeed(TOOL_NEEDS["mcp"].scopes, "ONE attached MCP server: " + TOOL_NEEDS["mcp"].why),
    "function": ToolNeed(
        ("work:request", "ai:use"),
        "ONE node AI function: aimeat_capabilities_invoke asks work:request, and the function's model "
        "call ai:use (without it 403 SCOPE_DENIED and no model is asked; measured on aimeat.io 2026-12-12)",
    ),
    "decide": ToolNeed(TOOL_NEEDS["decide"].scopes, "ONE decision rule: " + TOOL_NEEDS["decide"].why),
}

# Definition FIELDS that make the runtime call the node on the agent's behalf, whatever its tools.
FIELD_NEEDS: dict[str, ToolNeed] = {
    "record_spaces": ToolNeed(
        ("organism:read",),
        "a workspace-contract agent is woken by records: the runtime reads the space's index and each "
        "record with aimeat_workspace_read (record_wake), which asks organism:read",
    ),
}

# The tools a proposed agent may be given (concierge_propose), in the order the proposer lists them.
PROPOSABLE_TOOL_IDS: tuple[str, ...] = (
    "memory",
    "workspace",
    "workspace_write",
    "web",
    "news",
    "article_fetch",
    "schedule",
    "dm",
    "mcp",
    "connections",
    "notify",
)


def _proposer_ceiling() -> tuple[str, ...]:
    out: list[str] = []
    for tid in PROPOSABLE_TOOL_IDS:
        out += [s for s in TOOL_NEEDS[tid].scopes if s not in out and s not in OUTSIDE_WILDCARD]
    for s in (*SELECTOR_NEEDS["function"].scopes, *NODE_ROAD_SCOPES):
        if s not in out:
            out.append(s)
    return tuple(out)


# What an agent needs for what it IS for the place, not for a tool it calls. The command takes these
# as --role; a crew file states the ones it always has as ROLES.
ROLE_NEEDS: dict[str, ToolNeed] = {
    "roster": ToolNeed(
        ("agent:read",),
        "the spawner and the fleet host read the owner's roster (GET /v1/agents?run_mode=spawn) AS one of "
        "the owner's agents, and the route asks agent:read from node 4.0. On a new place the first agent "
        "is the only one there is: without it no roster is read and no agent runs (aimeat-commercial, "
        "20.10.2026, 11 days)",
    ),
    "anchor": ToolNeed(
        ("agent:write",),
        "the connector's ONLY principal takes the approved agents' enrolment (POST /v1/agents/v2/enrol "
        "asks agent:write from node 4.0); it is also the word that approves an agent, so it belongs to a "
        "crewless anchor and not to an agent that reads strangers' messages (suositus 09). A node that has "
        "the connector anchor (`aimeat connect anchor`, aimeat-protocol 2026-12-21) takes the enrolment "
        "with agent:enrol from the anchor itself, and then no agent needs this role",
    ),
    "proposer": ToolNeed(
        _proposer_ceiling(),
        "a proposal may not ask for a word its proposer does not hold, so the proposer holds every word "
        "a proposable tool needs and the node road's ai:use (the words no wildcard carries excepted: the "
        "owner gives those by hand)",
    ),
}


def tool_need(tool_id: str) -> ToolNeed | None:
    """The row for `tool_id` (selector forms included), or None when no row names it."""
    row = TOOL_NEEDS.get(tool_id)
    if row is not None:
        return row
    head, sep, selector = str(tool_id).partition(":")
    if sep and selector and head in SELECTOR_NEEDS:
        return SELECTOR_NEEDS[head]
    return None


def tool_scope_words(tool_id: str) -> tuple[str, ...]:
    """The words of `tool_id`; raises KeyError for a tool the table does not know (fail loud)."""
    row = tool_need(tool_id)
    if row is None:
        raise KeyError(f"no permission row for the tool {tool_id!r}: add it to agent_scopes.TOOL_NEEDS")
    return row.scopes


def missing_rows(tool_ids: Iterable[str]) -> list[str]:
    """The tool ids the table has no row for (the test that keeps a new tool from shipping without one)."""
    return [t for t in tool_ids if tool_need(t) is None]


class UnknownTool(ValueError):
    """A tool or role the table has no row for. An empty answer would read as "needs nothing"."""


def agent_needs(
    *,
    tools: Iterable[str] = (),
    roles: Iterable[str] = (),
    fields: Iterable[str] = (),
    node_road: bool,
    defaults: bool = False,
) -> list[Need]:
    """Every word the agent needs, each with why and what brought it, in the order they come.

    `defaults` puts the node's stock default first: a REGISTRATION that names scopes gets them INSTEAD of
    the default (device-auth.ts), so it has to name the defaults too (forge, a sold place's first start).
    A proposal does not: the node adds the runtime's words to it itself. A word appears once, at its
    first reason; `needs_json` lists every reason per word.
    """
    out: list[Need] = []
    if defaults:
        out += [Need(s, "the node's stock default for a new agent (config.ts)", "default") for s in NODE_DEFAULT_SCOPES]
    out += [
        Need(s, "every run reads the owner's model choice and its own records", "runtime") for s in RUNTIME_READ_SCOPES
    ]
    out += [
        Need(s, "every run writes its deliverable, README and status to memory", "runtime")
        for s in RUNTIME_WRITE_SCOPES
    ]
    if node_road:
        out += [
            Need(s, "the owner's road is the node: model calls go to /v1/llm", "node-road") for s in NODE_ROAD_SCOPES
        ]
    unknown: list[str] = []
    for t in tools:
        row = tool_need(str(t))
        if row is None:
            unknown.append(str(t))
            continue
        out += [Need(s, row.why, f"tool:{t}") for s in row.scopes]
    for f in fields:
        row = FIELD_NEEDS.get(str(f))
        if row is None:
            unknown.append(f"field:{f}")
            continue
        out += [Need(s, row.why, f"field:{f}") for s in row.scopes]
    for r in roles:
        row = ROLE_NEEDS.get(str(r))
        if row is None:
            unknown.append(f"role:{r}")
            continue
        out += [Need(s, row.why, f"role:{r}") for s in row.scopes]
    if unknown:
        raise UnknownTool(f"no permission row for {', '.join(unknown)}: add it to agent_scopes")
    return out


def scope_list(needs: Iterable[Need]) -> list[str]:
    """The words of `needs`, each once, in order."""
    out: list[str] = []
    for n in needs:
        if n.scope not in out:
            out.append(n.scope)
    return out


def tool_rows(tool_ids: Iterable[str]) -> dict[str, dict]:
    """`{tool id: {"scopes": [...], "because": why}}` -- the per-tool half `crew.menu` sends."""
    out: dict[str, dict] = {}
    for t in tool_ids:
        row = tool_need(t)
        if row is not None:
            out[t] = {"scopes": list(row.scopes), "because": row.why}
    return out


SPEC = "crewaimeat.agent-scopes/1"


def needs_json(
    *,
    tools: Iterable[str] = (),
    roles: Iterable[str] = (),
    fields: Iterable[str] = (),
    node_road: bool,
    defaults: bool = False,
    agent: str | None = None,
) -> dict:
    """The command's answer: the list to ask for, and every word with every reason that brought it."""
    tools, roles, fields = list(tools), list(roles), list(fields)
    needs = agent_needs(tools=tools, roles=roles, fields=fields, node_road=node_road, defaults=defaults)
    by_word: dict[str, list[dict]] = {}
    for n in needs:
        by_word.setdefault(n.scope, []).append({"because": n.because, "from": n.source})
    return {
        "spec": SPEC,
        "agent": agent,
        "road": "node" if node_road else "local",
        "defaults": defaults,
        "tools": tools,
        "roles": roles,
        "fields": fields,
        "scopes": scope_list(needs),
        "needs": [{"scope": s, "reasons": rs} for s, rs in by_word.items()],
        "outside_wildcard": sorted(s for s in by_word if s in OUTSIDE_WILDCARD),
        "task_start_floor": sorted(s for s in by_word if s in TASK_START_FLOOR),
    }
