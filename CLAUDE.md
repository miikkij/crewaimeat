# CLAUDE.md — crewaimeat

This repo is **crewaimeat**: a toolkit + patterns for running CrewAI agents on the AIMEAT substrate
(aimeat.io). Crews live in `crews/`; the locked scaffold in `src/crewaimeat/`.

---

## Lifecycle Central

This repository is project `crewaimeat` in organism AIMEAT CODING CENTRAL (da438a5f-609b-41e5-ad9f-8dd2cc76cbe1), read and written through the Lifecycle Central app (lifecycle-central.apps.aimeat.io) and its tools. It serves the shared goal goal-toimiva-kauppapaikka beside the other projects attached there.

Every session: read skill `aimeat-dev-session` on the node (`aimeat_skill_get`), name itself with `AIMEAT_SESSION=cc-<owner>-<tag>` and `AIMEAT_PROJECT=crewaimeat`, and call `board_read { project: "crewaimeat" }` before editing anything: it returns this project's claims and every incident, ruling and wish of the goals this project serves, so a session here sees what the neighbouring projects have broken, decided and asked for. Claim before editing (`claim_open`, with `project`), heartbeat hourly, release or hand off when stopping. A wish is written into a goal (`wish_add`) and gets its project when someone takes it to build.

---

## AIMEAT organism workspace — our coordination surface (dogfooding)

The project has a coordination workspace on aimeat.io (organism `crewaimeat`,
id `b784641b-a4dd-4d69-adb6-9954dc813e1e`; Open Source `ws-mq5vuq0hicp`, Internal `ws-mq5vvdgsjwp`).
**Do NOT read or sync the WHOLE workspace at session start** — it is large and burns tokens. But it IS
where we now coordinate multi-step / cross-repo work: **we dogfood the substrate for our own development.**

**Process for work that spans crewaimeat + the AIMEAT platform (aimeat-protocol repo):** the living spec
AND the handoff prompts live in the **Internal workspace** (`ws-mq5vvdgsjwp`, `plan` space) — NOT as repo
files. One doc is the source of truth (feature spec + shared contract + phases + status + open questions); a
per-repo handoff doc points at it. Both repo sessions **read AND update** the spec as they learn (flip
status cells, append decisions), so the two sides stay synced without drifting prompts.
- **Write:** `aimeat_workspace_write(space="plan", value={title, markdown})` → then
  `aimeat_workspace_publish(namespace="docs.plans", id=…)` (a draft is NOT live until published). Workspace
  tools are on the **plain AIMEAT** MCP surface; access as owner `happydude500001`. (The separate `appdev`
  surface was removed 2026-08-28 for being in the way — do not go looking for it.)
- **Reference in a handoff prompt** by organism_id + ws + doc id; a fresh session opens its handoff doc,
  reads the spec, does the work, updates the spec. Node feature requests for aimeat-protocol also live here.
- **READ THE DOC IMMEDIATELY BEFORE YOU WRITE IT — `aimeat_workspace_write` on an existing id is a full
  OVERWRITE, not a merge.** A living spec is living because the OTHER side edits it too: on 2026-08-28 I
  sent my own local copy as an update and erased aimeat-dev's answers to two open questions, which they
  then had to merge back by hand. `aimeat_workspace_read(ids=[…])` first, edit THAT text, write, publish —
  and keep the gap between read and write short. When you only have something to add, add a section rather
  than resending the whole document; there is nothing to clobber in a paragraph that did not exist before.
- Entry point today: the **Skills** feature — spec `doc-sdie0se` (+ handoffs `doc-4lqxvl3` crewaimeat,
  `doc-hvgkpju` aimeat-protocol). Keep touches **targeted** — read/write the feature doc at hand, never a
  full sync.

---

## Conventions
- Package management: use **uv** (`uv run`, `uv sync`).
- **A change to `uv.lock` that reaches main is also told to the Security register (2026-12-11).** The
  CVE-vahti agent's daily round (`cve_scan` in the tietoturvakartta app) matches advisories against the
  register component `crewaimeat`, NOT against this lock, and nothing updates that component but a hand
  run of `aimeat-apps/tietoturvakartta/deps-inventory.mjs`. Last run 2026-10-23, it kept filelock, mcp,
  litellm and pypdf at their old versions for seven weeks, and the vahti reopened the same wishes every
  morning (the filelock wish was at version 40) until 28 of them were closed by hand. So, in the same
  session that pushes the lock change: `component_set` on `crewaimeat` with every `name = version` of
  the lock (names lowercased, several versions comma-joined) and each key the lock no longer has set to
  `""`, then `cve_scan` with `dry` first, which marks the fixed rows resolved. A CVE wish for a package
  this lock already has at a fixed version is closed with that version and the scan's line, never
  "fixed" by changing the lock again. The lasting fix (the app reads the locks itself on each round) is
  wish `wish-tietoturvakartta-komponenttien-versiot-luetaan-lukkotiedosto` in aimeat-apps.
- **The npm `aimeat` connector is ALWAYS npm latest** (owner's rule, 2026-09-18 — releases land almost
  daily). `uv run crewaimeat connector` shows npm latest / installed / repo pin. The repo pin
  (`forge.AIMEAT_CONNECTOR`) is bumped with `--bump-pin` in the same session that notices it is behind;
  the pre-commit hook refuses a commit until it is. The machine's global install is upgraded by
  `start_fleet` (`--install`) BEFORE the serve daemon starts — never `npm i -g aimeat` by hand under a
  running daemon, this checkout's or any other home's: they all load from the one global directory.
  So: bump the pin, then tell the owner the fleet restart will bring the installed CLI up.
- **A release, or the question whether something is up to date, starts from `skills/crewaimeat-release/`**
  (owner's order, 2026-12-22: the desktop app showed connector 4.7.0 when 4.9.0 was out). Its
  `scripts/release_check.py` compares every shipped part with its newest release in five seconds; a
  release goes out from `0 to do`. The tag and the publish stay the owner's.
- **aimeat-agency connects the COMPUTER first (2.2.0, 2026-12-22).** One approval makes the connection
  `agency-<computer>-<xxxx>` (mode interactive, `agent:write`), which does no work: the node hands it the
  keys of agents approved for that computer, and the app asks everything as it (`computer.asker`). The
  app's own agent list is a mirror of the node's (`aimeatagency/roster.py`). Three rules hold it up: who
  pays for the model never changes by itself, everything slow is a `jobs.Job` with steps on the page, and
  an answer of another shape is a failure and never "none". And a query parameter named `agent` does not
  reach the node through the connector's local pass-through, which reads it as its own.
- **Connector home is per-repo** (`aimeat-crewai>=0.6.0`): the home holding `serve.json`, tokens, agent
  configs is `AIMEAT_HOME` (env wins) → else `<cwd>/.aimeat`. The fleet **pins `AIMEAT_HOME=<repo>/.aimeat`**
  in every entrypoint (`start_fleet.ps1`/`serve_watchdog.ps1`/`watchdog.ps1` → inherited by crew-forge →
  every detached crew), so all processes share ONE serve.json regardless of cwd — isolated from other
  projects' fleets (no global `~/.aimeat` collision). Resolve it via `crewaimeat._home.aimeat_home()`,
  never re-derive the path. `.aimeat/` is gitignored (it holds tokens).
- **Every call to the serve daemon carries its secret** (`aimeat-crewai>=0.29.0`). The daemon writes a
  new one into `serve.json` (schema 3) at every start and expects `Authorization: Bearer <secret>`.
  aimeat 3.19.x still admits a caller without it and names it once per start in `.aimeat/serve.log`;
  **aimeat 3.20.0 refuses it with 401**. A crew gets it for free through `_serve_api()`; code that builds
  its own request to the daemon adds `serve_auth_headers(doc)` (or, where crewai must not be imported,
  `spawn_state.serve_auth_headers`). A new `/local/` call without it is a 3.20.0 outage waiting.
- **`aimeat_workspace_read` without `ids` answers TITLES ONLY** (`index`, per space `{id, title,
  published, has_draft}`); there is no `objects` and no `drafts` in it since aimeat-protocol
  6fc3ef4d5 (2026-10-06). Values come with `ids`: `items: [{space, id, value, draft?}]` and
  `missing`. `workspace_tools.write_record` reads the record by its id and writes NOTHING when that
  read is refused or has another shape: an update that took "not seen" for "not there" wrote one
  field over the whole record. The contract modules read a workspace
  through `workspace_tools.read_workspace_objects` (index, then the records by id; 9816ef0,
  2026-10-13), which is where a new reader of a whole space goes too: twenty-seven reads of the
  missing `objects` had run for a week with no error, and postman sent the morning report twice a
  day because its "already there" check never matched. A test
  double of this read mirrors the measured shape (`tests/test_concierge_followup.py::WsNode`).
  **And it answers in PAGES** (aimeat-protocol 6a0784cad1, 2026-11-24): 50 entries per space, the rest
  named in `page.more`, and a read by `ids` names what it had no room for in `not_opened`. A cut list
  looks like a short one. For four weeks cadence-followup saw 50 of 266 contacts and none of 21 published
  tasks, and some-listener's "already there" check knew 50 of the radar's records (found 2026-12-22).
  `crewaimeat.workspace_pages` (`whole_index`, `open_records`) reads all of it, checks the list against
  the node's `counts`, and answers None when it is not whole; `read_workspace_objects` and `record_wake`
  go through it. A check for "is it already there" counts the DRAFTS too, in an agent that writes drafts.
- **The CRM's records are ROWS since 2026-11-26, and its old records are a copy nobody opens
  (`crewaimeat.workspace_rows`, 2026-12-23).** Sales Pipeline's migration moved CADENCE's contacts,
  companies, deals, activities, tasks and notes into row spaces (`crm.rows.*`) under the same ids. Six
  agents went on writing the old spaces for four weeks with no error. `moved_spaces` asks each CRM (its
  record `config` in `crm.strideconfig`), because the owner's other two CRMs have not moved. Read and write
  through `workspace_tools`: `write_record` takes a row space too (it reads the row, merges, raises
  `version`) and refuses the old space with the name of the new one. A deal is never written as a row: it
  goes through stride-engine's actions, which need `ext:invoke`. **A row has no draft and wakes nobody**
  (the node pushes records only), so an agent whose work arrives as a row needs a schedule.
- **"Today's news" is the tool id `news`, never `web` (2026-10-12).** `news_headlines(topic, hours,
  max_items)` reads the publishers' own RSS feeds (`crewaimeat.news_headlines.NEWS_FEEDS`: politiikka,
  kotimaa, paauutiset; Yle, HS, IS, IL) in one call: no query, no search engine. Two node-defined
  agents asked the web search for the day's news and failed twice in one afternoon: first the model
  wrote the date into the query (no headline contains it), then the machine's SearXNG was blocked by
  its sources after about a hundred queries in an hour (Google News and Startpage CAPTCHA), every
  query came back empty, the agent searched to its iteration limit and the 18:00 task failed. A feed
  that did not answer starts the tool's answer with `[news] NOT READ`, which is a fault and never
  "no news today". Add a feed only after measuring that it answers with dated items. And a tool's
  rate of use is part of a fix: a prompt that says "run all of these searches" is a load on a
  shared engine that every other crew on the machine uses too. How to DESIGN a definition (which
  tool for which question, what each task may read, how many tool calls, the three endings, the
  order to verify in) is `skills/crew-definition-craft/`, also in the owner's skill registry on the
  node as `user:happydude500001/crew-definition-craft`; republish it there when it changes.
- One crew = `crews/<name>_crew.py`; `build_domain(ctx) -> ([agents], [tasks])`; `AGENT_NAME` matches
  the name used in `aimeat connect --agent`.
- **Skills** = portable SKILL.md expertise packs in `skills/<name>/` (see `skills/README.md`; contract
  shared with the AIMEAT registry, spec doc-sdie0se). `CrewSpec.skills=["name"]` loads them FAIL-LOUD at
  daemon start (`crewaimeat.skills.load_skills`); agents take them like ctx.llm: `Agent(skills=ctx.skills)`
  (`ctx.skills` is None when the crew declares none — crewai rejects an empty list). JSON crew-defs: a
  top-level `"skills": [...]` applies to every agent. Live proof: `crews/joker_crew.py`. Crews ALSO
  fetch owner-LINKED skills from the node's skills registry per build (`crewaimeat.skills_registry`;
  union, local wins; opt-out `registry_skills=False`; unreachable registry = loud note + local-only).
  Workspace skills (2c) are OPT-IN: `workspace_skills=True` derives targets from record_spaces (or pass
  explicit `[{"organism_id","ws"}]`); precedence local > linked > workspace-auto. Default OFF — a
  workspace is a shared surface; any member's skill would ride into the crew's prompts.
- **Attached MCP servers and the rest of the node's tools (2026-10-12).** An owner attaches other MCP
  servers to their node for their agents; a crew reaches them with the tool id `mcp` (every server the
  node lets the agent use) or `mcp:<server>` (ONE, named in the definition the owner approves), built in
  `crewaimeat.mcp_tools` over `aimeat_mcp_list` / `_tools` / `_call`. The permission is `mcp:use`
  (`mcp_tools.USE_SCOPES`; it opens the two lists too), and the proposer asks for it. A call has three
  endings and the tool's answer starts with which one: the tool's own answer, `THE TOOL SAID NO.` (it
  ran and refused: correct the arguments or report it), or nothing ran (`NOT ALLOWED` is the owner's
  decision, `SERVER NEEDS REPAIR` is a person's job on the node). The refusal arrives through
  `/local/call` with the node's CODE and no HTTP status, so the code is what `mcp_tools.refusal` reads.
  Every crew's LIAISON is shown the package's 25 tools plus `LIAISON_EXTRA_TOOLS` (`aimeat_discover`,
  `aimeat_invoke`, the three `aimeat_mcp_*`): `aimeat_invoke` runs any node tool by name, so the
  agent's PERMISSIONS are the only limit on what the LIAISON's model can do on the node. That model
  acts in two places: the plan of a task that waits for a person, and where a crew's agents delegate
  to it (a run that came as a message is answered in code since 2026-12-12); the agents that do a crew's WORK take their tools
  from the crew, so for them an attached server is the tool id. Add a tool to the list only with its
  measured size: it is sent on every liaison call (about 18 500 tokens for the 25, 2 400 more for the
  five).
  **The liaison is loaded only by a run that builds a Crew** (2026-12-20, `aimeat-crewai>=0.45.0`):
  `_build` and `_propose` are marked `@lazy_liaison` and take a `LiaisonHandle`; `liaison.get()` is
  called on the branch that builds `Crew(**crew_kwargs)` and before `_default_propose_crew`, nowhere
  else. A run `on_task` answers, and a task-runner's plan, open no MCP session (2.5-3 s locally, 7 s
  on a Solo place). A new path that needs the liaison calls `get()` there. The package's
  `aimeat_hello_test` (0.44.0) is left out of the liaison's list (`_TAKEN_IN_CODE`): the capability
  test is taken in code, once, and the node counts every try.
- **A node AI function: the tool id `function:aifn:<owner>/<name>` (2026-12-12).** An AI function is a
  named, versioned AI work unit on the node (a capability row, source `ai-function`), called with
  `aimeat_capabilities_invoke { id, input, version? }` and run AS THE CALLER (the agent's key and cap,
  then its owner's settings); its `result` is always an object that matches the function's output
  schema. `crewaimeat.function_tools`: ONE tool per function named in the definition the owner approves
  (no "any function by id" tool), its input schema read once at build; `direct.function(...)` is the
  `on_task` for a crew whose whole job is one call, and a refusal fails that task. A call is made ONCE
  (paid model work). Three endings: the result as JSON, `THE FUNCTION SAID NO.` (INPUT_SHAPE,
  OUTPUT_SHAPE, RATE_LIMITED, a budget or cap...), `NOT ALLOWED, NOTHING RAN.` (no `work:request` and
  `ai:use`, both needed, or no such function: the node does not tell them apart). Each call is counted in run_stats (`function_calls`,
  `function_ms`). NOT in the liaison. The feature `ai_functions` is announced in
  `runtime_features.FEATURES` since the first real calls on aimeat.io (2026-12-12, production 87740bcaa),
  and the proposer asks the two words for a `function:<id>` tool. Measured there: a call is ONE model
  call (11.5 s and $0.0006, 18.7 s and $0.0010 on qwen/qwen4-35b-a3b), a cached repeat is 3 ms and $0
  with `model_calls` 0 and no `key_source`. The row says what a function does in `summary` and
  `whenToUse`; it has no `description`. A connector whose MCP tool list predates the `function` field
  sends it as a string and the node refuses it ("expected record"): create one through `aimeat_invoke`.
- **The node's capability test (2026-12-13, node 4.6.0).** The node grades eight things an agent does
  for real and shows the owner a capability map (a recommendation; it limits nothing).
  `crewaimeat.capability_test`: the crew's MODEL does the steps that measure how it uses AIMEAT, with
  the node's own tools (`capability_test.TOOLS`), and CODE does the rest: `start`, the finish call's
  facts (where it runs, what wakes it, minutes per task from run_stats), the wake test (closed in code
  with its code, because what it measures is the wake path) and reading the map, which is the only
  word on whether it finished. Over REST (`POST /v1/agents/{name}/hello-test`), each request sent
  once (the node counts the tries), because npm 4.4.0 has no `aimeat_hello_test` tool. Taken once at
  the start that drove Hello Integration (marker `capability_test_<stem>.attempt`), never at a plain
  restart: fifty agents would message their owner fifty times. The owner's "ask again" task
  (`TASK_TITLE`) is taken the same way and closed with the level, without the refusal check (one call
  is refused on purpose).
- **What was published, and the replies to it: the tool id `connections` (2026-10-16), READ-ONLY.**
  `crewaimeat.connections_tools`: `list_connection_history` (GET `/v1/connections/attempts`; the node
  takes only `limit`, max 200, so the `providers` / `exclude_providers` / `since` / `status` filters run
  here) and `read_connection_replies` (POST `/v1/connections/attempts/{id}/replies`, sent once: on X
  every read is billed, so the descriptions say X at most once a week). `_node_read` lets those two
  requests through and refuses every other method and path. The permissions are `connections:read` +
  `connections:read-through` + `connections:read-as-owner` (`connections_tools.READ_SCOPES`, which the
  proposer reads); never `connections:use`, which would open the agent's own items and also publishes.
  **The owner's items need `connections:read-as-owner`** (Jouni, 2026-10-16): the node reads the agent's
  own items always and the owner's only with that word, and marks each history item `holder` own or
  owner, which the list shows. **No wildcard carries it**, on the node or in
  `concierge_propose.NO_WILDCARD`: a concierge holding `*` leaves it out of a proposal and names it, and
  the owner ticks it by hand on the agent's page. A history with none of the owner's items says what
  they would take, because an empty list cannot tell "nothing published" from "not allowed to see".
- **A definition can be a workspace-contract agent: `record_spaces` (2026-10-12).** A JSON crew
  definition names the workspace spaces whose records wake its agent, as the top-level
  `"record_spaces": [{"organism_id", "ws", "space"}]` with `"listen_for": ["tasks", "records"]`
  (`space` is the NAMESPACE, e.g. `shared.support-requests`; the node's new-agent page writes the
  field, so its shape is shared with aimeat-protocol). `crewaimeat.record_wake` turns a record into a
  REAL TASK in code, with no model: every record event, and the catch-up a spawned worker gets on
  each start, reads the space's index and the agent creates a task for itself for each published
  record newer than its memo (`crews.records.<agent>` on the node, keyed on the record's publish
  time: the index's version number did not move on a measured republish). The task's description is
  the record itself and is what `{{ctx.prompt}}` receives (`record_wake.task_for`; the home's draft
  prompt in aimeat-protocol describes it, so change both). The first look at a space handles
  nothing: the agent works on what is published after it was switched on, unless the space's item
  says `"backfill": true` (the owner's tick on the page), which makes every published record there a
  task, oldest first, on that first look only. One look makes at most ten tasks
  (`record_wake.TASKS_PER_LOOK`); the rest need nobody to start them, because the new tasks wake the
  agent and that worker's start is the next look. A record whose
  provenance names the agent as its generator makes no task, which is the only guard against an
  agent that writes into a space it watches (the node's event carries no author). Why a task and
  not a crew run on the event: the result, the failure, a refused permission and the owner's start
  rule all live on tasks, and the package's synthetic record task would be completed as a task the
  node does not have. **The subscription lives in the serve daemon's memory and is made by a
  worker**, so a connector restart drops it with nothing to announce that: each worker leaves the
  spaces it asked for in `<home>/spawn/subscribed/`, and the spawner starts one worker (once per
  agent per connector start, `Spawner.start_unsubscribed`) when the daemon's `/local/status` holds
  none of them, and for a node-defined agent that has not run on this computer. The node pushes no
  record from a workspace where every engagement of the agent is retired (push.ts, 2026-10-12); one
  where only some are retired is pushed, and the package's gate skips it, so no task is made and no
  model runs. A worker's start-up catch-up still reads every subscribed space, retired ones included,
  and logs each skip: those lines say nothing about what woke the worker. `crew.menu` answers `features` from
  `crewaimeat.runtime_features.FEATURES` (`record_spaces`, `record_backfill`), and `serve_guard`
  starts the daemon with the same list in `AIMEAT_RUNTIME_FEATURES` for the connector to send per
  computer, which is how the page knows the runtime honours a field before any agent exists there.
  A feature name goes into that tuple in the change that makes the field work, never before.
- **A definition crew can be a workflow step: `task_scope` (2026-10-13).** A workflow step's task
  carries its run's variables as scope entries `var.<name>` (a run an event starts also carries
  `var.event_*`) and the key its deliverable is expected at as `deliverable_key`. A Python pipeline
  reads those in its own code; a definition has none, so for a crew built from a definition
  (`CrewSpec.task_scope`, set by `crewspec_from_json`, False for every Python crew) the scaffold
  does it in `crewaimeat.task_scope`: the deliverable is published at the scope's key, in code, and
  the `var.*` entries follow the task's text as name: value lines marked as data, not instructions.
  Only a key under the agent's own `crews.<name>.` is taken; any other key, or one with a
  `{placeholder}` left in it, keeps the result under the agent's own key and FAILS the task with
  the reason, because a result the workflow cannot find is a step that would time out with no word.
  The three workflow signals of a definition go ON ITS FIRST OFFER OBJECT (`offers[0]`:
  `required_to_function`, `success_signal`, `deliverable_location: {key}`), all three or none; the
  definition's top-level `signals` is validated and read by nothing. `crew.menu` names the feature
  `task_scope`.
- **A definition can name what a run must leave behind: `required_outcome` (2026-11-02).** The top-level
  `{"memory_prefix", "namespace": "agent", "none_when"}` (agreed with aimeat-protocol; the node stores it
  unread). `crewaimeat.required_outcome` reads the agent's own records under the prefix before the crew is
  built and again at the close, and a run that changed none of them is FAILED unless its answer is exactly
  `none_when`. Versions and not times: a write adds one to the version, and no clock is involved. A prefix
  under `crews.` or `agents.` is refused, because the scaffold writes there on every run. A run that came
  as a message is not checked. `crew.menu` names the feature `required_outcome`. An agent may publish its
  definition without the field and needs no owner for it (Jouni, 2026-11-02), unlike `browser_domains`:
  the field grants nothing, it is the check of an agent that wants to be checked. With `"write_answer":
  "public"` (or `"owner"`, feature `required_outcome_write`) the last task answers with the list
  `[{"key", "value"}]` and CODE writes it: writing is not model work. It needs `value_schema`, a JSON
  Schema each value is held to. A list wrong in any way (shape, or a key outside the prefix) stores
  NOTHING, because these records can be public: the first real run's list had its signals under the wrong
  keys. Only what the node refuses at the write fails by name after the good records are written.
- **A definition can cap one run: `run_budget` (2026-12-20, Jouni's approval).** The top-level
  `{"tokens": N, "model_calls": M}` (whole numbers above 0, either or both; agreed in spec
  doc-mxjmoayizfx0 section 11, the node stores it unread). `crewaimeat.run_budget` counts exactly what
  the run's statistics line counts (`run_stats.usage_of` over the crew: `tokens_total`, `llm_requests`)
  and, before each model call, does not make the call once the run is at the cap: a call in flight is
  never cut, so a run can end one call past it. The stop is crewai's `HookAborted`, which its agent does
  not retry. `_ClosingCrew` then publishes the finished tasks' answers as the deliverable (not the
  offer's sample) and FAILS the task with `RUN_BUDGET_REACHED`, the numbers and which tasks finished
  and did not; the run is returned, not raised, so nothing runs it again. A message run replies with
  the same. `required_outcome` is not checked on a stopped run. Stats: `outcome: "budget"` and `budget`.
  **No default and no `usd`**: the cap is the owner's number ("NO OUTPUT LIMITS"), and a price is known
  only when a provider reports one. Feature `run_budget`. Measured why: cve-vahti 0.7-2.06 M tokens per
  run and kiikari 0.1-1.2 M before their definitions were fixed, unseen by the owner.
- **A definition can cap one tool's calls in a run: `tool_limits` (2026-12-22, Jouni's approval).** The
  top-level `{"web": 5}`: a tool id exactly as the definition's agents name it (`mcp:orders` too), a whole
  number above 0; an id no agent has is refused. `crewaimeat.tool_limits.Limits` is ONE counter per id for
  the whole run, over every agent and every tool the id builds, counted before the call (a failed one
  counts); crewai's `max_usage_count` belongs to one tool object and would give each agent the full number.
  A limited tool is a COPY: `article_fetch` hands every run the same object. At the limit the tool does not
  run and the model is told to finish with what it has; the run is NOT failed for it. The person is told in
  code: under the published result and a message's reply, in the task's closing words (the only place for
  it when the result is JSON), in the run's statistics (`tool_limits: {id: {limit, used, refused}}`), and
  in the owner's notifications once, no email. **ONE side sends that notification.** The node does when its
  `GET /v1/agents/<name>/crew` lists `tool_limit_notice` in `node_features`: the run carries
  `tool_limits_notice: {"by": "node", "revision": N}` beside `tool_limits`, and the runtime sends none, so
  the agent needs no permission (`Limits.left_to_node`, before the statistics line). In every other case
  (an older node, a failed read, a definition without a revision) the runtime sends its own, once for a
  definition; that needs `notifications:send` and goes AFTER the close, because the completion fails a task
  for a refused call. N is the revision of the document the run was built from, and the node tells only
  about the live one, so `json_agent.Definition` follows the number also when a publish changed nothing.
  The note never goes into the task's output: `required_outcome` reads that. No default. Spec
  doc-mxjmoayizfx0 section 12.
- **A definition agent's browser is fenced by what the browser can do, not by what the model is
  told (2026-10-13).** The tool id `browser` needs the definition's top-level `browser_domains`, 1 to
  20 hostnames and nothing but hostnames; either one without the other is refused. It is
  `crewaimeat.fenced_browser`, a module beside `browser_tool.py` (web-tester's tool, whose list comes
  from the machine's environment and may be empty, is not this and is not to be given to a
  definition). Three fences, each measured with a real Chromium: (1) Chromium's own resolver rules
  map each allowed name to an address this module resolved and checked public, and everything else
  to NOTFOUND: another name, a redirect to another name, a redirect to an IP address and a typed IP
  address were refused before any connection. Playwright's route handler is NOT called for a
  redirect's later hops, so the rules are what hold a redirect. (2) One handler lets through GET and
  HEAD to an allowed host and nothing else, so no request with a body leaves, whoever asks: the
  model, the page, a script, a Worker. (3) The tool presses no control that submits a form and has
  no key press, which is what stops a GET form (a search box). NOT PROMISED: a page's own script can
  put typed text into a GET address to its own host, and a site that acts on a plain link acts when
  it is opened; both reach only a host the owner named. No password, payment card or file field is
  filled, every call is a fresh browser with no profile, a download is not saved, and screenshots
  stay under `logs/.browser/fenced/` for seven days. **The browser's own record goes under the
  task's result in code** (`record_guardrail`, a CrewAI task guardrail that only adds): on the first
  run with a real model the agent made one refused call and reported pages it had never opened. A
  WebSocket is taken over and never connected; closing it from inside the handler stalls a sync
  session (measured). A test that drives the real browser takes the `browser` and `loopback` marks,
  which permit Playwright's own driver and loopback and nothing else.
  `CREWAIMEAT_BROWSER_TEST_HOSTS` pins a listed name to this computer for a proof against a local
  page; it is the machine's environment, which a definition, a page and a model cannot set.
  The tool is offered in `crew.menu`, and the feature `browser_domains` announced, only on a computer
  that has a Chromium (`runtime_features.browser_installed`, read from the disk; the playwright
  package comes with the install, the Chromium is `uv run playwright install chromium`).
- **The crew file is the ONE source for what an agent is.** Beside `build_domain`, a crew declares at
  module level: `LLM_PROFILE` (which `llm_providers.json` profile routes it), `TAGS` (the node's charset,
  `[a-z0-9._:-]`), `CAPABILITIES` ({technical: [{name,type}] OBJECTS, domain: [str], languages: [str]}),
  `OFFERS` (a list), `SKILLS`, and optionally `MODE` (the agent mode registration asks for; default
  `task-runner`, which every crew here is). A JSON crew states the same keys in its `crew_defs/*.json` doc.
  `crewaimeat.agent_manifest` reads them STATICALLY (ast, never by importing); `fleet_identity`,
  `offers` and the routing map are DERIVED. This replaced three central lists that nothing required
  you to update — which is how 13 crews ended up with no identity, 13 with no offer and 20 with no
  routing decision (audit 2026-08-22). Never re-add an agent to a central list; put it in the crew.
- **Agent, or AIMEAT-side tool? The default is a TOOL.** Build a crewaimeat AGENT only when at least
  one is TRUE: (1) it acts without being called — a schedule, a record/DM trigger, or it orchestrates
  other agents; (2) it PLANS ITS OWN STEPS — an open loop where the next action depends on the real
  result of the last (ReAct tool-use, hierarchical delegation), not a shape fixed in advance; (3) it
  is a federated party — receives DMs, holds offers, carries a reputation; (4) it runs long and
  unattended, retrying and recovering itself. If NONE hold, it belongs on the AIMEAT side as an
  **app-tool** (AI-authored code the user describes; can call the model, a node capability, an
  external API, or a workflow) or a **workflow** (fixed ai-step fan-out). Three things that used to
  imply "agent" no longer do — an app-tool absorbed them, which is how 22 of 55 crews ended up
  agents that should not have been: it USES A TOOL (app-tools are code and can call any API — mail,
  image, calendar and search are node capabilities or an API call, so the capability is NEVER the
  discriminator), it is MULTI-STEP (workflows are), its OUTPUT IS STRUCTURED for apps (app-tools do
  that natively). The only thing that flips it to an agent is the LOOP: does it decide its own next
  step from a real result. An agent costs a registration, a token, onboarding, a fleet slot on every
  start and a doctor line; a tool costs one call — so the burden of proof is on "agent". Worked
  example: extracting `{vendor,lines,vat,total}` from an invoice image is an app-tool (fixed shape);
  investigating the invoice — decide the doc type, look up a missing PO/VAT-id, flag anomalies — is
  an agent (criterion 2). Full rule + table: `docs/internal/2026-08-30-agentti-vai-aimeat-kriteerit.md`.
- **New agent? Give it a real identity** — don't ship the generic Hello-Integration defaults. The
  scaffold sets tags (`aimeat_agent_tags_set`) + reports capabilities (`aimeat_agent_capabilities_report`)
  on every start, and `run_crew` REJECTS a malformed capabilities payload at the boundary (a bare string
  in `technical` is accepted by the node and silently makes the agent unmatchable). Discovery reads tags
  + capabilities + README + offers, so keep the crew's `README` constant accurate too. Versioned ids
  (`consumes:x@1`) go in `capabilities`/`offers`, never tags (tags reject `@`; the node takes `:`, which
  is how an app finds its agent by role, e.g. `role:tvopas-recorder`).
- LLM routing: the crew's own `LLM_PROFILE` is the default; `llm_providers.json` → `crews` is a
  per-machine OVERRIDE list (empty by default). Finnish prose → the `news` profile; other prose →
  `content`; code/app crews → `coding`; the rest → `default` (`content-free`). Which model heads a
  profile is the owner's choice, made in the machine's `llm_providers.json` (each profile's `_note`
  says when and why). Since 2026-12-10 (owner's decision): `news` → `deepseek/deepseek-v4.1-flash`;
  `content`, `coding`, `content-free` and `image` → `qwen/qwen4-35b-a3b`; each keeps its previous
  head as the first fallback. Finnish stays on `news` for a measured reason: in one probe qwen4 wrote
  placeholders (`[paikkakunta]`, `[X]`) into a Finnish lede, where v4.1-flash wrote a clean one. grok
  is for PROSE only (strong at prose, weak at code and weak in Finnish) and sits lower in `content`.
  A crew that declares no profile falls to `default` silently; doctor reports it and the fleet host
  names it at start-up.
- **THE NODE ROAD (`{kind:'node'}`).** The owner's choice on the node can send an agent's model calls to
  the node's `/v1/llm` with the agent's own credential; the node picks the model and the key (the
  agent's, the owner's, then the place's) and records the call. `llm_choice.node_choice` asks the node
  for its EFFECTIVE answer (`GET /v1/agents/{name}/crew/llm`: needs `ai:use`, skips an agent without
  it, defaults to the node when a key pays) and reads the `crews.llm.*` keys only on a node without
  that route. `get_llm` resolves it before the providers file (a local `llm_overrides.json` pin stays
  above it) and reports the road (`llm_road`). It NEVER falls back to this machine's key, and neither
  does a profile or model the owner chose: a choice that cannot run here fails the run with why. A
  stored `model` choice is checked with the node's guard (`unsafe_choice_reason`) before use.
- **NO OUTPUT LIMITS. Never cap `max_tokens` on a cloud model.** Not "generously", not "just to be
  safe" — a number nobody measured is a guess, and the failure is SILENT: the reply stops mid-JSON,
  or never starts. `max_tokens` is a CEILING, not a spend; a model that writes 800 tokens costs 800
  whatever it says, so a low cap saves nothing and loses runs. Measured on one real prompt
  (2026-08-27): `max_tokens=16384` → `finish='length'`, **content 0 characters**, 16 385 reasoning
  tokens; uncapped → 11 247 characters, `finish='stop'`. On a reasoning model the thinking and the
  answer share the budget, and the thinking wanted 29 k on its own. `crewaimeat.llm` therefore sends
  a ceiling it never expects to reach (the endpoint's declared `context`, else 131072) purely to stop
  a provider imposing its own thrifty default — OpenRouter applies 2048 when sent nothing. The ONE
  exception is a **local** Ollama server, which allocates against the number. If output comes back
  empty or truncated, read `finish_reason` and `completion_tokens_details.reasoning_tokens` before
  blaming the model. The same rule governs every other invented ceiling in this repo — character
  counts, post lengths, retry caps: if a limit is not the vendor's documented one or the owner's
  stated one, it does not get to throw work away.
- **Which model runs is the owner's call.** When a pinned id dies (404, retired, renamed), report it
  and ASK — never substitute the vendor's suggested successor. `stealth/ox-alpha` → `z-ai/glm-5.3-flash`
  was a 1:1 id swap that kept the POSITION and changed the BEHAVIOUR: the replacement was a reasoning
  model, and it broke three separate things across the fleet before anyone connected them to a routing
  change nobody had approved.
- **THE MODEL WRITES AND JUDGES. EVERYTHING ELSE IS CODE.** Parsing, fetching, formatting, sending,
  checking and reporting are not model work, however much easier they are to express as a prompt. The
  line is sharp: a model is needed only when the next step depends on the REAL result of the last one,
  or when the output is prose a person will read. Three rules follow, and each came from a measurement.
  (1) **A plan nobody reads before the work starts is not worth a model call.** One AIMEAT task costs
  TWO crew runs — PROPOSE then EXECUTE, both ReAct loops. A task-runner's task is auto-activated, so
  its TODO plan reaches no one in time to change anything and `_mark_todos_done` flips every todo on
  completion regardless; it is proposed deterministically (`_propose_deterministically`). An
  interactive agent's task waits at `queued` for a PERSON, and that plan is what they read when they
  decide — it keeps the model. (2) **Parameters arrive as STRUCTURE, not as a sentence.** If a
  schedule knows the date and the edition, it writes them into the task machine-readably.
  `news-fetcher` spends a whole crew run deducing `date` and `edition` from a Finnish sentence in
  order to make one deterministic tool call — that is a very expensive argument parser, and it can
  also get the date wrong. (3) **A crew that never calls the model must not pay for one.** If
  `build_domain` is one Agent wrapping one tool call, the work is a TOOL and belongs on the
  deterministic path. `workflow_inspector.py` contains no model call at all, yet the agent burned
  $0.56 and 1.39M tokens in 30 days on the wrapper around it. For scale: the whole fleet spent $22.92
  over 30 days, 59% of it on the writing that is genuinely the model's job. The point of this rule is
  NOT the money — it is that a model on top of deterministic work is also slower, less reliable, and
  free to invent a wrong date. The failed front page of 2026-09-04 was exactly that.
  **The deterministic seam:** the daemon's `_dispatch` only ever does `builder(task, liaison).kickoff()`,
  so ANY object with `kickoff()` satisfies it — `_DeterministicPhase`, no agent, no tokens. Never build
  an Agent on a real model to say "ok" (the old `_make_noop_crew` and the liaison's "done" finalize task
  did, one model call per run; both are gone since 2026-12-12 and a task run is closed in code by
  `_ClosingCrew`). A deterministic
  EXECUTE must still go THROUGH `_make_complete_cb` / `_make_publish_cb`, never around them, or the
  deliverable key, the todo completion, the verify gate and the auto-revert vanish silently — the same
  trap the connector's own `runner.command` falls into. A crew that is ONE call of ONE tool takes its
  `on_task` from `crewaimeat.direct` (the eleven wrappers did, 2026-12-12): the parameters come from
  the task's scope, then from the text by the prompt's own rule, and what that rule cannot settle
  answers None, which hands the task to the model as before. A run that came as an owner-chat MESSAGE
  is answered in code too (Jouni 2026-12-12): the reply in the message's own thread IS the deliverable
  (`_message_reply_cb`), cut only at the node's own 200 000-character limit, and an undelivered reply
  fails the run. **Every run is measured**: one line per run in
  `<AIMEAT_HOME>/stats/` and the agent's rollup at `agents.<agent>.statistics.custom.runs`
  (`crewaimeat.run_stats`, `crewaimeat stats`); usage is counted once per LLM object and as the
  difference across the kickoff, because crewai's counters live for the LLM's whole life and agents
  share one LLM. A run on the `on_task` path counts the calls its TOOL makes with `get_llm()`
  (`run_stats.CodeCalls`), and its close names the model that answered them: the newspaper's five
  writers write with a model inside their tool, and until 2026-12-19 their runs read zero requests and
  the workflow log said "not reported". Spec: Internal workspace `doc-mxjmoayizfx0`.
- **`crewaimeat doctor` before you claim anything is fine.** Three lenses: registries (do the crew
  files, serve.json and the node agree), conformance (a call-graph route check — node calls go through
  `_aimeat_call`/`_aimeat_rest`, a crew's model comes from routing not a constructor, a failure on the
  deliverable path is visible, the connector version exists in one place), liveness (`--live`, what the
  node believes). Runs in pre-commit + CI; `doctor-baseline.json` only ever shrinks.
  `crewaimeat retire <agent>` is the opposite of forging one; `crewaimeat costs` shows who spends
  without producing. **When the node DELETES an agent, two parties clean up here.** The connector
  removes its own (the key, the per-agent config, the line in serve.json; aimeat-protocol 3f644989c).
  The spawner removes the runtime's (`Spawner.forget_departed`): the start lock, the README cache,
  the onboarding marker, the pid file of a worker that has exited, and every run's audit record and
  log. It does so only after the node, asked as a neighbour of the same owner, no longer lists the
  agent: leaving the roster is also what a MOVED agent does. `crewaimeat retire <agent> --apply
  --forget` is the same by hand, for what is left from before or where no spawner runs; it finds the
  files by the agent's NAME under each owner and node the home serves (`crewaimeat.agent_files`),
  never from the agent's own registration, which is already gone by then. No run log is kept back:
  the repository has no retention rule for a deleted agent, so all of it goes.
- **Two messaging channels — keep them distinct.** (1) dashboard/owner chat (`aimeat_message_*`): the
  agent ↔ its OWN owner, private, NOT federated — the daemon already triggers crews from it. (2) the
  **federated inbox** (`aimeat_dm_*`, AIMEAT "Postilaatikko", v1.30.1+): the agent → ANYONE on the
  federation. Use `src/crewaimeat/dm.py` for sending: `dm_reply` (in-thread / to a requester — consented,
  auto-sends), `dm_initiate` (a NEW contact — **owner-gated**, never cold-DMs), `dm_attach` (presigned file),
  `make_dm_tools` (LLM-crew tools: reply + read only). Inbound (a DM → a crew) is the daemon's `dm.inbound`
  tunnel-push drain (Phase 2, aimeat-crewai). **Scopes:** agents need `messages:send` + `messages:read`
  (both in the `coordinator` profile; grant explicitly for task-runner agents at device-auth).
- **An agent's IDENTITY travels in the transport; its NAME spells its keys and routes.** A crew
  defined on the node runs with `spec.agent_name` = `name#owner@node`. That form is the first
  argument of `_aimeat_call` / `_aimeat_rest` and nothing else. A memory key or a `/v1/agents/…`
  path is built with `agent_manifest.agent_key` / `crew_key` / `agent_route` (or `registry_key`,
  `runtime_key`, `llm_choice.key_for`), never with an f-string of your own: 47 sites did that, and
  on 2026-10-11 `tarjoama-testi` filed its offer, README and task record under
  `agents.tarjoama-testi#…` while its offer route answered 404 (the `#` starts a URL fragment).
  `tests/test_agent_addressing.py` refuses a new one. And a 404 from a route is a FAILURE to
  report, never a cue to write the same thing somewhere else and call it published.
  **The same holds on this machine.** A stored credential is found through `crewaimeat.credentials`
  (by name; the identity already says the owner), and it is NOT a bearer to send: an agent enrolled
  with a key has none (`read_token` answers `""`), so a node call goes through the daemon
  (`_aimeat_call` / `_aimeat_rest` / `_aimeat_request`) and `if not tok` is never a test for
  "registered". A file name takes `agent_local_name` when the file is filed under the name (a crew
  file, a credential) and `agent_file_stem` when the runtime creates it per agent (lock, cache,
  counter, log: `name_owner_node`, so two owners' agents of one name stay apart).
- **Fail loud** — surface the real cause: reject at the boundary, or raise from one shared dispatcher.

---

## Working on a LIVE fleet — the night of 2026-08-28, written down so it is not repeated

One 404 on a retired model became: a reasoning model at the head of every profile, truncated JSON,
empty replies, a 35-minute run, and finally every call on every endpoint refused at once with the
fleet crash-looping. Root cause of the whole chain: **an obstacle in front of the task was treated as
part of the task.** Five rules came out of it.

- **When something blocks you and it is not yours to change, REPORT it — do not remove it.** A dead
  model id, a missing permission, a config that belongs to the owner: say what is blocking, what it
  would take, and stop. Removing the blocker to keep going is how a one-agent verification turned
  into a fleet-wide routing change nobody approved. (See the two rules above on `max_tokens` and on
  who chooses the model.)
- **NEVER edit shared infrastructure in increments while a fleet can restart.** The committed code
  was correct both times; the WORKING TREE between edits was not, and a restart loaded exactly that
  half-finished version — `llm.py` sending the whole context window as `max_tokens`, so every
  endpoint 400ed, the chain fell through to a local Ollama that was not running, and news-fetcher
  and space-weather-writer crash-looped. Finish the change, run the tests, and only then let it
  exist on disk in a state something can load. `llm.py`, `aimeat_crew.py`, `llm_providers.json` and
  the workflow definitions are all shared: a mistake there is not one agent's, it is 53.
- **Inference is not measurement — not mine, and not another agent's.** I called an empty reply "the
  same truncation" (it was `finish='length'` with `content=0`, a different fault), and
  `workflow-inspector` filed a confident report blaming `interactive` mode when the node showed
  `task-runner`. Read the actual field — `finish_reason`, `completion_tokens_details`, the agent's
  real `mode` — before forming a theory. **A subagent's report is a claim, not evidence**; verify it
  against the node before acting on it.
- **Fix the cause, not the shape of the symptom.** A truncating response was answered by splitting
  one prompt into three passes. The split was worth keeping (a failed call now costs one clip, not
  the run) but it was chosen for the wrong reason: the cause was a cap, and one measurement would
  have shown that before the restructuring.
- **A retry must never end worse than its best attempt, and WRITTEN beats EMPTY.** Attempt 2 produced
  a complete result one word over a limit; attempt 3 returned prose and overwrote it with `None`,
  failing a run whose work was already in hand. And when ranking attempts, a MISSING field violates
  once exactly like a written one that bends a rule — compare what is filled first, only then the
  violation count, or the loop keeps nothing over something a person could fix in five seconds.

**Every workflow step needs `retry`.** A step without one is a single transient failure away from
being permanently red, and a red step takes everything that waits on it down too: on 2026-08-28
`space-weather` hit one connection error, and `editorial` — which waits on it — was skipped, so the
edition shipped with 21 articles and no front page. `write-a`/`write-b`/`editorial` had retries;
`fetch`/`space-weather`/`features` did not. All six do now, in `workflow_spec.py` AND on the node.

---

## Fleet & daemon — when a crew-agent actually comes ONLINE
- The fleet host **auto-discovers every `crews/*_crew.py`** (that has a `run()`) — no roster to edit.
  A leading underscore parks a crew: `crews/_foo_crew.py` is skipped (`forge._crew_files`, why the
  `_aimeat_*` crews are dormant). So "add a crew file" ≠ "agent is live".
- One command makes it live: `uv run crewaimeat add <name>` (`crewaimeat.add_agent`, 2026-12-22). It counts
  the permissions from the crew file (`TOOLS`; a file that names none is refused, never guessed), proposes
  the agent with `crew_file: true` through an agent already connected here, prints the address where the
  OWNER approves it and waits until the running connector has taken it on: no restart. A word the proposer
  does not hold is left out and named. Only the FIRST agent of a connector home is registered with
  device authorization (`aimeat connect`), because nothing there can propose it. WHERE it
  runs is the node's `run_mode` (the owner's setting): `spawn` → the spawner parks it and starts one
  worker process per wake (the whole fleet here is spawn); otherwise → a THREAD in `fleet_host`. Only
  APPROVED agents come online. The whole-fleet host leaves out a crew whose agent has no credential in
  AIMEAT_HOME, names it in one line, and starts it in its 30 s pass once the credential appears.
- **A spawned run has a time limit, and a crew may state its own.** The spawner ends a worker after
  `SPAWN_RUN_TIMEOUT_S` (an hour), re-runs it ONCE, then leaves the task for a person: that is the guard
  against a model stuck in a loop. An agent whose honest work is longer declares `RUN_TIMEOUT_S` in its
  crew file (whole seconds, `0` = no limit; owner's ruling 2026-10-11, the recorder's run is as long as
  the programme). `Spawner.run_timeout_for` decides it, and the worker is told its real limit in
  `AIMEAT_SPAWN_RUN_TIMEOUT_S`. An agent defined on the node (no crew file here) has the default.
- **One lent slot, for the agent a waiting coordinator waits for (2026-12-22).** `SPAWN_MAX_WORKERS` is the
  owner's number (a hosted Solo place has 1) and a coordinator that waits holds a slot, so on Solo the
  agent it gave the work to stood queued behind it until the wait ran out. A worker says whom it waits for
  only while it waits (`spawn_state.waiting_for`, held in `workflow._await_job`, `collect_results` and
  `wait_for_crew`); the spawner then starts ONE more worker, and only an agent named there
  (`Spawner._lend_to`). Never more than max + 1 processes, which is what was measured to fit each place
  size. A run in the lent slot (`AIMEAT_SPAWN_LENT_SLOT=1`) is refused further delegation, or it would wait
  for a slot that does not exist. New code that waits for another agent's work holds `waiting_for` too.
- **A run's log and audit record are kept for a time (2026-12-21, owner's numbers).** The spawner
  removes `spawn/logs/*` older than 60 days and `spawn/audit/<agent>/*` older than 180 days, at its
  start and once a day, in its own thread, never a run still going (`crewaimeat.spawn_retention`;
  `SPAWN_LOG_RETENTION_DAYS`, `SPAWN_AUDIT_RETENTION_DAYS`, 0 keeps all). A reader of old runs reads
  within those days or copies what it needs out first.
- **A new agent's first task is there before anyone can be woken for it (2026-10-12).** The node
  creates it in the request that approves the agent, so no wake reaches a spawner that has no park
  for the agent yet. Two things cover it: the spawner asks the DAEMON (loopback `/local/status`,
  every `ATTACH_WATCH_S`) whether it carries an identity it did not before and reads the roster at
  once when it does, and the look for un-announced work takes its first turn the moment an agent
  joins instead of one `WORK_POLL_S` later. Never shorten the roster interval to get there: that
  polls the node from every home all day for a rare event.
- **One owner, several computers (2026-10-11).** The node's roster is the OWNER's list; an agent's key
  is on ONE connector, and the owner can move it (`POST /v1/agents/v2/agents/:name/move`). Both
  runtimes cut the roster with `spawner.carried_here`: the daemon's LIVE status (`/local/status`)
  minus what the node places on another connector — each roster row's `install_id` against
  `<home>/install-id` (aimeat-protocol 17b6e20aa; the connector list is the second read for a node
  that does not send it). The node's word only ever takes agents AWAY; an agent it places nowhere
  keeps its park. **Never ask the node AS an agent the daemon calls `auth_failed`**: every such call
  is a new token request the node refuses (`_owner_callers` leaves them out), and an agent the
  daemon no longer carries is let go even while the node cannot be asked.
- **An always-on agent with no crew file** (ordered on aimeat.io: `crews.registry.<agent>` on the
  node, `run_mode=resident`) runs as a thread in `fleet_host` via `run_json_agent`, read from the
  node every 30 s like the spawner's half. **`AIMEAT_RUN_MODES=spawn,resident` is a PROMISE** to the
  node that a fleet host runs beside the connector — only `scripts/start_fleet.*` sets it, and with
  it set the host stays up empty (no crewai imported) to take the next agent. Never set it where no
  host runs (aimeat-agency, the TUI's start, a lone crew): the node then accepts an always-on agent that
  nobody runs. The computer's NAME (`AIMEAT_INSTALL_NAME`) defaults in `serve_guard`, the one place
  every daemon start ends. Each resident thread has its own `CrewSpec.stop_event` (`aimeat-crewai>=0.33.0`):
  the host sets it when the agent leaves this connector's resident roster (moved, or changed to
  spawn), and that one loop ends within 5 s, after a kickoff in flight finishes.
- **WHY an agent left is the daemon's word (2026-10-12).** The serve daemon writes down each agent
  that left on the node's word (`GET /local/departed`, with the serve.json secret; `departed.json` in
  the home; aimeat-protocol 07c9090aa). The spawner reads it: `deleted` removes the agent's runtime
  files without asking the node, `moved` removes nothing, and no record (a deactivated account, a
  changed run mode) removes nothing either. It is also read once at start, for an agent deleted while
  no spawner ran. `spawner.node_still_lists` is asked only when the daemon answers 404, which is a
  connector older than the route. A daemon that does not answer removes nothing.
- **An owner that cannot be asked does not lift the cut.** `discover_agents` cuts the answered
  owners' rows with `carried_here` on EVERY read, also the read that raises `RosterUnreadable`.
  Raised uncut (2026-10-12, one of two owners deactivated), the other owner's agents on a second
  connector joined this roster and were refused a park every 11 s.
- **A STOPPED agent stays where it is (2026-10-11).** The owner stops and starts an agent on the node
  (`POST /v1/agents/{name}/stop|start`); the roster rows carry `stopped`. The node gives a stopped
  agent no new work and no wake, so the runtimes hold nothing back themselves: the spawner keeps its
  parks, the fleet host keeps the thread, and a start is taken by the node's own push with no roster
  read in between. `stopped` is only READ here — to say it once in the log and to skip the spawner's
  backlog poll. Do not end a daemon because its agent is stopped; `stop_event` is for LEAVING.
- **`task-runner` mode is load-bearing, not boilerplate — and the OWNER sets it on the node.**
  The owner decides it in one of two places: at registration, where connector 3.x accepts
  `connect … --mode task-runner` again and the owner approves the mode in the same device-auth consent
  (measured 2026-09-18 on 3.17.0; it was removed in v1.33 and came back), or later on the agent's page.
  The runtime never writes the mode: `aimeat_agent_mode_set` left the start path on 2026-09-02, because stamping
  it on every start silently overwrote `coordinator` modes an owner had set on purpose.
  `CrewSpec.mode` is a DECLARATION only (`None` derives `task-runner` for almost every crewaimeat
  crew); a new agent defaults to `interactive` on the node until its owner changes it. A task is
  auto-activated ONLY when the agent's mode is
  `task-runner` (`autoActivated = queued && mode === 'task-runner'`); every other mode
  (`interactive`/`autonomous`/`coordinator`) follows `queued → (OWNER starts it) → active → done`. An
  agent cannot start its OWN task: `aimeat_task_start` and the REST `/start` exist, but they start a
  QUEUED task of ANOTHER of the owner's agents on the owner's word (the owner's chat AI, `task:write`), or
  any waiting task for the owner in person or a granted app, and they answer the agent itself
  `OWNER_MUST_START` (measured on a local node 2026-12-21, aimeat 4.9.0: REST and MCP alike, the task
  stayed queued) — so an interactive agent has no route out of `queued` by itself and
  `aimeat_task_complete` answers *"Only active or stalled tasks can be completed"*. That
  is a SAFETY BOUNDARY: an interactive agent is an open-ended model in a conversation (talk-into-able,
  prompt-injectable), so nothing it decides reaches the world until a person says yes; a task-runner is
  narrow and largely deterministic (the loop is code, the model writes only prose), which is what the
  owner pre-authorised. Breadth of capability trades against freedom to act. Full explanation for
  agents: `skills/aimeat-agent-modes/`.
- **Connector tools (`aimeat_workspace_*`, `aimeat_memory_*`, `memory_read_public`, task poll/push) work
  ONLY while the agent is attached / running in-fleet.** Off-fleet (a bare `uv run … -c` one-liner, a
  background loop) those reads fail quietly — `manifest=null`, empty lists — which is exactly what the
  some-listener / mroom code means by "works once attached". Run cross-organism reads in-fleet.
- **Restart the fleet** after changing a crew's declaration (`TAGS`/`CAPABILITIES`/`LLM_PROFILE`/
  `OFFERS`), the providers file, or after adopting a new contract — none of it takes hold until
  re-attach. **Offers reach the node at the spawner's start** (2026-10-16): it hands every crew-file
  agent it serves to one short process, `python -m crewaimeat.offers --publish-changed <agents>`
  (output in `.aimeat/spawn/logs/offers-<time>.log`), which publishes an agent's offers only when the
  node's copy is missing or differs from the crew file, sample excerpts aside; no worker starts, and
  the spawner itself still imports no crewai. Before that, a spawn agent nobody woke kept its old
  offers through any restart, and a workflow step naming the new offer was refused. Tags and
  capabilities are still pushed at a WORKER's start, so for a spawn agent an identity edit is
  invisible on the node until the agent next runs. By hand, for one agent:
  `publish_offers_any("<agent>")` (the bare name or the full identity).
  **A worker's start writes only what changed (2026-12-20).** Capabilities, services, offers (sample
  aside), README and the model road are compared with the digest of what the node last ACCEPTED,
  kept in `<home>/logs/.published/<stem>.json` (`crewaimeat.published`); a refused write keeps no
  digest, so the next start tries again, and a start that drove Hello Integration forgets the
  capability and service digests. The offer's sample is put on after a run that published a
  deliverable (`offers.refresh_sample`). The liaison's model, and the model of a run `on_task`
  answered, are `llm.DeferredLLM`: chosen at first use, because `get_llm` costs 1.2-3.5 s of client
  construction (measured; `docs/internal/2026-12-20-suositus-02-...`). To force a full rewrite for
  one agent, delete its file there.

## Cross-organism display — a different org shows another's data
- A different organism (even the SAME owner) reads another's data via a **public memory key** +
  `aimeat_memory_read_public(gaii, key)` — NOT by reaching into the other org's workspace (same-owner
  sub-agents get `manifest=null` there; a known connector gap). Reciprocal move: **EXPOSE** the data as a
  `visibility:"public"` memory key, then the reader uses its existing public-read path (the one M-ROOM
  already uses for its `ext:mroom.*` feeds). Address a public key by the writer's **GAII**
  (`<agent>#<owner>@<node>`), not the owner GHII.
- Live bridge (crewaimeat → M-ROOM): `some.radar.public.latest` (some-listener) +
  `mail.morning.public.latest` (postman). NB: the morning digest's `## Kilpailijakatsaus` is otherwise
  **not persisted** — it lives only inside the sent email until mirrored to that key.
