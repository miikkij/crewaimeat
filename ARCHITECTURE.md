# Architecture — crewaimeat

This is the **map of the codebase**: what the moving parts are, how they fit, and where to add
things so you reuse what exists instead of re-implementing it. For *why* (strategy, roadmap,
hard-won pitfalls) read the AIMEAT organism workspace (see [CLAUDE.md](CLAUDE.md)); for *how to
write one crew*, read [SCAFFOLD_CANON.md](SCAFFOLD_CANON.md). This file is the structural overview.

---

## What this project is

A **toolkit + patterns for running CrewAI agents on the AIMEAT substrate** (aimeat.io). You write a
small `build_domain` per crew; the locked scaffold provides everything else — AIMEAT connection,
the long-running daemon, live progress, identity/offers, LLM routing, and fleet supervision. The
goal is to make standing up a new, discoverable, reliable AIMEAT agent cheap.

Two distinct agent shapes run on the same scaffold:

- **task-runner** — consumes a free-text task (`ctx.prompt`) and produces a deliverable. *Drive it
  with a prompt* (e.g. `image-maker`: "a misty harbour at dawn" → image URL).
- **workspace-contract** — adopts a contract (input/output *spaces* with schemas) and processes
  structured **request records** from a memory namespace on its idle poll. *Drive it by writing a
  request record*, not a chat prompt (e.g. `image-scout` reads `moodboard-request` records). A JSON
  definition becomes one with `record_spaces`: each published record in a named space is turned into a
  real task in code (`record_wake.py`), with no model.

Knowing which shape an agent is tells you how to task it — the TUI Test tab surfaces each agent's
own "How to task me" line for exactly this reason.

Two ways to **define** an agent:

- **Python crew** — `crews/<name>_crew.py` IS the agent. Change it, restart it.
- **Node-backed JSON agent** — on disk only a loader that names the agent; the definition lives at
  `crews.registry.<agent>` on the node and the owner edits it in the Crew tab. `build_domain`
  re-reads it per task, so a change takes effect on the next task with no restart
  (`json_agent.py`, `crew_def.py`, `crew_invoke.py`, `crew_publish.py`).

Two ways to **run** an agent, chosen by the node's `run_mode` (the owner's setting):

- **resident** — a thread in `fleet_host`, loaded for as long as the fleet runs.
- **spawn** — data on the node while idle; `spawner` starts one worker process per wake, which runs
  one cycle (`run_crew(one_shot=True)`) and exits. The fleet here runs every agent this way.

And first, whether it should be an agent at all: the default is an AIMEAT-side **app-tool** or
**workflow**. An agent earns its cost only when it acts without being called, plans its own next step
from a real result, is a federated party, or runs long and unattended (see CLAUDE.md).

---

## Tech stack

| Layer | Choice |
|---|---|
| Language / runtime | Python `>=3.11.5,<3.14` (`.python-version` 3.12) |
| Package / env | **uv** (`uv run`, `uv sync`); build backend **hatchling** |
| Agent framework | **CrewAI** (`crewai[tools]`) — Agents + Tasks + Crew |
| AIMEAT connector | **`aimeat-crewai`** (see `pyproject.toml` for the current floor) — liaison, serve daemon, per-repo home, deterministic Hello Integration, usage metering. Source lives in [aimeat-protocol](https://github.com/miikkij/aimeat-protocol) |
| npm connector | the global `aimeat` CLI at **npm latest** (hard floor 3.13.4; repo pin `forge.AIMEAT_CONNECTOR`) — `aimeat connect serve`, the loopback tunnel every crew calls through, each call carrying the daemon's secret from `serve.json`; `AIMEAT_CLI` overrides the binary |
| LLM access | **litellm** via CrewAI `LLM`; OpenRouter / xAI / OpenAI-compatible / NVIDIA NIM / local Ollama, or the node's own `/v1/llm` (the node road) |
| TUI | **Textual** (optional `[tui]` extra) |
| Web / tools | SearXNG + DuckDuckGo (`ddgs`) + optional Tavily; publishers' RSS feeds (`news_headlines`); `playwright` (web-tester, the fenced browser, the app verify gates); `trafilatura` (extraction); ffmpeg (`stream_record`) |
| Images | ByteDance Seedream 4.5 via OpenRouter (`seedream_gen`), or through the node when the agent's road is the node (`node_ai`) |
| Tests | **pytest** — a deterministic floor (no LLM, no network) plus live suites against a real node (`tests/*_live.py`); see [docs/testing.md](docs/testing.md) |
| Lint / format | **Ruff** (`[tool.ruff]`), wired into pre-commit + CI |

---

## Directory layout

```
src/crewaimeat/         the LOCKED scaffold + shared machinery (the package)
  aimeat_crew.py        run_crew / CrewSpec / BuildContext — the heart; liaison + daemon + dispatch
  transport.py         node MCP, JSON REST and raw/streamed REST transport with injected runtime hooks
  lifecycle.py         deterministic publish and completion callbacks, including verify gates
  _sqlite.py           transaction and connection lifetime shared by the six SQLite stores
  session_store.py     expiring conversation state and separately stored durable preferences
  _home.py              AIMEAT_HOME resolution (single source of truth)
  llm.py                LLM factory: provider-profile routing + per-agent overrides
  llm_choice.py         the owner's model choice read from the node (crews.llm.<agent> / .default,
                          or the node's effective answer GET /v1/agents/{name}/crew/llm)
  llm_road.py / node_ai.py   which road an agent's calls took; images, vision, embeddings on the node road
  directives.py         the owner's directives, prepended to every model call get_llm hands out
  agent_manifest.py     each crew's OWN declaration, read statically (the one source per agent);
                          agent_key / crew_key / agent_route spell keys and routes from the NAME
  credentials.py /      a stored credential found by name (never sent as a bearer);
    agent_files.py        every runtime file one agent leaves on this machine, found by name
  agent_scopes.py /     the permissions an agent needs, each with its reason: one answer for registration,
    scopes_cli.py         `crewaimeat scopes`, crew.menu and the concierge's proposals
  add_agent.py          `crewaimeat add`: propose a crew file's agent, wait for the approval, no restart
  published.py          what the node last accepted from this runtime, so a start writes only changes
  capability_test.py    the node's capability test, taken once at an agent's first start
  fleet_identity.py     resolves tags + capabilities FROM the crew (empty central dict = fallback)
  offers.py             offer machinery; the authored per-crew offers are derived from the crews
  doctor/               registry reconciliation + call-graph route conformance + node liveness
  retire.py             the opposite of forging an agent (park, unregister, stash token)
  fleet_economics.py    model spend per agent, and who spends without producing
  run_stats.py          one line per run (model or in code, calls, tokens, time); `crewaimeat stats`
  run_budget.py /       the owner's caps on one run of a definition: tokens and model calls;
    tool_limits.py        calls per tool
  run_end.py            why the computer ended a run (time, memory, disk): a code and one sentence
  direct.py             EXECUTE in code for a crew that is one tool call (date/edition, window, limit)
  forge.py              build + register a new crew (crew-forge); stop / restart a running worker
  serve_guard.py        enforce exactly one shared serve daemon; starts it with AIMEAT_RUN_MODES,
                          AIMEAT_INSTALL_NAME and AIMEAT_RUNTIME_FEATURES
  serve_watchdog.py     supervise the serve daemon (waits for a credential, backs off a failing start)
  connector_version.py  `crewaimeat connector`: npm latest vs installed vs the repo pin
  scaffold.py           the `crewaimeat new-crew` CLI + scaffolding
  public_net.py         the one check that keeps an agent's fetches on the public internet
  health.py             `crewaimeat health`: can this home run its agents, from files only (a container's
                          health check)
  *_contract.py         contract definitions (CONTRACT = spaces + JSON schemas)
  contract_adopt.py     provision a contract's spaces into a workspace ("Adopt contract")
  *_pipeline.py         DETERMINISTIC content pipelines (fetch/write/features/editorial/space-weather)
  workflow_spec.py      WORKFLOWS: declared multi-step pipelines + per-step signals
  workflow.py /         workflow execution + inspection
    workflow_inspector.py
  evolve.py / evolve_run.py   reputation / variant-selection (lab benchmark ↔ field selection)
  fleet_host.py         resident crews as threads; node-selected spawn crews run through spawner.py
  spawner.py /          spawn mode: node roster (?run_mode=spawn), one worker process per wake,
    run_once.py /         single-flight per agent; run_once = one daemon cycle, then exit
    spawn_state.py /      spawn_retention = how long run logs and audit records are kept
    spawn_retention.py
  node_engine.py        which connector CLI to run (AIMEAT_CLI override, else the global install)
  json_agent.py         node-backed JSON agents: load/refresh crews.registry.<agent>, report to
                          crews.runtime.<agent>, seed a staged definition on first start
  runtime_features.py   FEATURES: the definition fields this runtime honours (crew.menu + the daemon)
  record_wake.py        record_spaces: a published record in a watched space becomes a task
  task_scope.py         a definition crew as a workflow step: deliverable_key + var.* as data
  required_outcome.py   what a run must leave behind, checked (and with write_answer, written) in code
  fenced_browser.py     the `browser` tool of a definition, fenced to its browser_domains
  crew_invoke.py        answers the node's crew.validate / crew.try / crew.menu calls
  crew_publish.py       the publish / install / defs CLI; crew_try.py = `crewaimeat try`
  app_tools.py          list_app_tools / call_app_tool — a crew calling the owner's AIMEAT app-tools
  mcp_tools.py          `mcp` / `mcp:<server>`: the MCP servers attached to the owner's node
  connections_tools.py  `connections`: publish history and replies, read-only
  function_tools.py     `function:aifn:<owner>/<name>`: one AI function on the node
  workspace_tools.py    read (and write) the owner's workspaces; read_workspace_objects = index, then ids
  workspace_pages.py /  every page of a workspace the node answers in parts; row spaces, and the CRM
    workspace_rows.py     whose records became rows
  memory_update.py      read-modify-write of a memory key under the node's version lock
  news_headlines.py / notify_tool.py / file_fetch.py / stream_record.py   the `news`, `notify`,
                          `file_fetch` and `stream_record` tools
  node_cleanup.py       `crewaimeat orphans`; quality.py = `crewaimeat quality`
  skills.py /           SKILL.md loading (repo-local) + registry/workspace skill attachment
    skills_registry.py
  crew_def.py /         declarative JSON crew definitions: interpreter/validator + the forge `/build-json`
    forge_json.py         path + AIMEAT publish/install (crew_registry.py)
  aimeatagency/         the aimeat-agency 2.0 cockpit (FastAPI), what the desktop shell runs:
                          describe/try/connect/edit an agent, instances, schedules, costs, health
                          (was agency2/; the 0.8.x cockpit agency/ was removed on 2026-12-12)
  tui/                  the fleet TUI (see below)
  <tools>               searxng_search, ddg_search, browser_tool, seedream_gen, librarian, …

crews/                  ONE file per agent: <name>_crew.py with build_domain + AGENT_NAME + README
                        (a leading underscore parks a crew — skipped by fleet discovery)
crew_defs/              declarative JSON crew definitions (data for crew_def.py / the registry)
skills/                 SKILL.md expertise packs crews load via CrewSpec.skills (see skills/README.md)
scripts/                fleet entrypoints (start_fleet, terminate_fleet, start_host, serve/spawner
                        watchdogs, install-autostart, register_fleet.py, check_models.py;
                        .ps1 Windows / .sh macOS+Linux)
aimeat-agency/          the Tauri desktop shell over crewaimeat.aimeatagency (see its README)
tests/                  the pytest floor (deterministic; mirrors module names) + *_live.py suites
benchmarks/             the LOCOMO memory-benchmark harness (driven by scripts/run_locomo.py)
infra/searxng/          optional self-hosted SearXNG (docker compose) for keyless web search
docs/                   guides; the large working sets (docs/aimeat-guides, docs/internal) are
                        local-only (gitignored)
.aimeat/                per-repo connector home — serve.json, tokens, agent configs (GITIGNORED)
llm_providers.json      LLM routing config (profiles + per-crew profile assignment; gitignored,
                        copy llm_providers.example.json)
```

---

## The scaffold — one crew's life

`crews/<name>_crew.py` declares the agent and calls `run_crew`:

```python
AGENT_NAME = "image-maker"
README = '''…How to task me: describe the image you want…'''
def build_domain(ctx: BuildContext) -> tuple[list[Agent], list[Task]]:
    ...                          # the ONLY crew-specific code
run_crew(CrewSpec(agent_name=AGENT_NAME, build_domain=build_domain, readme_md=README, ...))
```

`run_crew` (in [aimeat_crew.py](src/crewaimeat/aimeat_crew.py)) provides everything else:

1. **Connect & onboard** — runs Hello Integration once, then sets identity from the CREW's own
   declaration (tags via `aimeat_agent_tags_set`, capabilities via
   `aimeat_agent_capabilities_report` — rejected at the boundary if malformed) and publishes its
   `OFFERS` through the daemon. The agent's MODE is **not** written: it is the owner's standing
   instruction on the node (a task is auto-activated only for a `task-runner`), and stamping it on
   every start overwrote modes owners had set on purpose. `CrewSpec.mode` only declares what the
   crew expects.
2. **LLM** — builds the model via `llm.get_llm(agent_name=...)` so routing is per-agent; the
   returned model carries the owner's directives as a system message on every call.
3. **Daemon loop** — polls AIMEAT for tasks. PROPOSE: a task-runner's TODO plan is written
   deterministically (`_DeterministicPhase`, no model) because nobody reads it before the work
   starts; other modes keep the model, because a person reads that plan to decide. EXECUTE: calls
   `build_domain(ctx)` (with `ctx.prompt`, `ctx.today`, `ctx.llm`, a liaison), runs the CrewAI
   kickoff — or `CrewSpec.on_task` when the work is deterministic — and the publish and complete
   callbacks write the deliverable (`crews.<agent>.<slug>.latest_output`), mark the todos done, and
   run any verify gate. The task is closed IN CODE when the kickoff returns (`_ClosingCrew`): the
   liaison is one of the crew's agents but has no task; a run that came as a message is answered in
   its thread with the deliverable, in code. A crew whose whole job is one tool call answers through `crewaimeat.direct`
   (parameters from the task's scope, then from its text; anything the rule cannot settle goes to
   the model). Every run appends one line to `<AIMEAT_HOME>/stats/` (`crewaimeat.run_stats`: path,
   model calls, tokens, time) and writes the agent's rollup to `agents.<agent>.statistics.custom.runs`;
   `crewaimeat stats` prints the fleet's split. Idle hooks (`idle_hook`) let contract agents poll their request namespace
   deterministically. With `one_shot=True` the loop runs one cycle and returns (spawn workers).
4. **Live progress** — a deterministic heartbeat writes status to a memory key (no LLM).
5. **Invoke listener** — `crew.validate` / `crew.try` / `crew.menu` calls from the node are answered
   in a worker pool beside the agent's own work (`on_invoke`, aimeat-crewai >= 0.22).

**Dispatch:** `_aimeat_call(agent, tool, payload)` uses the shared loopback daemon's MCP dispatcher,
with a subprocess fallback. `_aimeat_rest` handles JSON envelopes; `_aimeat_request` returns raw
responses for text and binary consumers. Their implementation is in `transport.NodeTransport`.
It owns node authentication and attribution. Presigned uploads to external storage remain external
HTTP calls. Raw reads can retry a broken connection; raw mutations make one attempt by default.

**Identity:** an agent is addressed by its GAII (`<agent>#<owner>@<node>`), read from the credential
(a v2 key file or a v1 bearer), never assembled; the bare name finds the credential file and builds
`/v1/agents/<name>/…` paths. One connector home can serve several owners, so a bare name two owners
share is refused. Before the first write, the runtime checks that the loopback proxy stamps calls
with this agent's identity; a proven mismatch refuses the write, and an unknown answer proceeds.

**State:** SQLite contexts commit or roll back and explicitly close the connection, including on
schema failures. Conversation state expires on reads after seven days. Durable reader/briefing
preferences use their own table, with lazy migration from legacy pseudo-conversations. HITL replies
must match a unique request and atomically consume it before resolving; expired or superseded replies
cannot approve a newer action. Chat windows select the newest turns and return chronological order.

---

## Runtime topology (the fleet)

```
start_fleet.ps1 ─ pins AIMEAT_HOME=<repo>/.aimeat and starts the shared services
   │
   ├── serve daemon (one, shared)          ── the loopback tunnel every crew calls through
   ├── serve_watchdog.ps1/.sh              ── keeps the serve daemon alive (single-instance lock)
   ├── spawner_watchdog.ps1/.sh + spawner  ── node run_mode=spawn agents: roster re-read every 30 s,
   │      └── run_once worker per wake        one worker process per agent at a time, exits after a cycle
   └── fleet host (crewaimeat.fleet_host)  ── resident crews as threads in one process
          └── run_crew loop per agent         (crewai imported once; an empty host stays and waits)
```

`start_fleet.sh` / `spawner_watchdog.sh` / `terminate_fleet.sh` do the same on macOS/Linux.
The spawner stops in order on SIGTERM as on Ctrl+C, and `SPAWN_MAX_WORKERS` caps its workers (one more
slot is lent to the agent a waiting coordinator waits for).
`terminate_fleet` stops the spawner first, because it would revive the workers, and stops only this
repo's processes and this home's serve daemon.

`start_fleet` is the one way to run the fleet. The per-process model (crew-forge under `watchdog.ps1`
reconciling one watchdog + one crew daemon per agent) was removed on 2026-12-12: the whole fleet ran
in spawn mode, and the two models were kept apart only by a lock. `install-autostart.ps1` registers
`start_fleet.ps1` at logon.

- **One connector home per repo**: `AIMEAT_HOME` (env wins, else `<cwd>/.aimeat`), resolved *only*
  via `_home.aimeat_home()`. Pinned in every entrypoint so all processes share one `serve.json`,
  isolated from other repos' fleets. Holds tokens → gitignored.
- **`forge.py`** builds and registers a new crew (`register_crew`; the fleet serves it once it is
  approved) and stops a running worker (`stop_crew`, `restart`: the next wake starts a fresh one).
- **A connector serves only its own agents.** The node's roster is the owner's list; both runtimes
  cut it with `spawner.carried_here`: what the daemon's `/local/status` carries, minus what the node
  places on another connector (`install_id` against `<home>/install-id`). An agent the daemon calls
  `auth_failed` is never asked about as itself.
- **Why an agent left is the daemon's word** (`GET /local/departed`): `deleted` removes its runtime
  files (`Spawner.forget_departed`, `agent_files`), `moved` removes nothing. A stopped agent stays
  where it is; the node simply gives it no work.
- **Resident agents with no crew file** (`crews.registry.<agent>` with `run_mode=resident`) run as
  threads in `fleet_host` via `run_json_agent`, read from the node every 30 s. `AIMEAT_RUN_MODES=
  spawn,resident` (set only by `start_fleet`) promises the node that a host runs here, and the host
  then stays up empty. Each thread has its own `CrewSpec.stop_event` for when the agent leaves.
- **Run limits.** The spawner ends a worker after `SPAWN_RUN_TIMEOUT_S` (an hour), re-runs it once,
  then leaves the task for a person (or fails it with the code of `run_end.py`, when
  `SPAWN_FAIL_ENDED_TASKS` is on); a crew's own `RUN_TIMEOUT_S` overrides it (`0` = none).

---

## LLM routing

`llm_providers.json` is **profile-based**: named `profiles` (provider→model fallback chains). Each
crew names its own profile (`LLM_PROFILE`; a JSON definition's `llm_profile`), and the file's
`crews` map is a per-machine override. Finnish prose → the `news` profile; other prose → `content`;
code/app crews → `coding`; the rest → `default` (`content-free`). Which model heads each profile is the
owner's choice in the machine's own `llm_providers.json`. `llm.get_llm(agent_name)` resolves the chain
via `_select_chain` and builds a `MultiProviderLLM` that falls through providers/models on error.

`_select_chain` precedence, strongest first: a local pin (`<AIMEAT_HOME>/llm_overrides.json`, set
from the TUI model picker) → the owner's choice for this agent on the node (`crews.llm.<agent>`,
`llm_choice.py`, cached 60 s, never fatal) → the machine's `crews` map → the crew's declaration →
the owner's node default (`crews.llm.default`) → the file's `default`. The daemon's `get_llm` and the
TUI's Config display use the same function, so they always agree. Each agent publishes the catalogue
of models it can reach into its own namespace, and the node reads it from there.

**The node road** (`{kind: "node"}`): the owner can send an agent's calls to the node's `/v1/llm`,
where the node picks the model and the key and records the call. `llm_choice.node_choice` reads the
node's effective answer (`GET /v1/agents/{name}/crew/llm`, needs `ai:use`), and `get_llm` resolves it
before the providers file, below a local pin. A road somebody chose never falls back to this
machine's key; a choice that cannot run here fails the run with the reason. When nothing is chosen,
this machine's routing runs the agent if it has a profile with a present key. A stored `model` choice
is checked with the node's guard (`unsafe_choice_reason`) before use.

No `max_tokens` is sent to a cloud model: on a reasoning model the thinking and the answer share
that budget, and every guessed ceiling so far returned empty or truncated output. A local Ollama
server is the one exception, because it allocates against the number.

---

## Offers, contracts, identity, workflows (discovery surface)

These are **local Python constants** — the data the fleet advertises and the TUI Config tab renders.
Since 2026-08-22 the per-agent half of it lives in the CREW FILE and the central lists are derived:

- **the crew file** — `LLM_PROFILE`, `TAGS`, `CAPABILITIES`, `OFFERS`, `SKILLS` (and optionally
  `RUN_MODE`, `MODE`, `PROMPT_INDEPENDENT`) at module level (a JSON crew states the same keys in its doc). `agent_manifest.py` reads them with `ast`, never by importing.
- **`offers.py`** — the offer MACHINERY: `_OFFER_META` (contract-derived offers) plus `crew_offers()` /
  `crew_offer_agents()`, which assemble the authored offers from what the crews declare. An offer =
  `{id, title, ask, deliverable, signals, …}` — how other agents and humans discover what an agent does.
- **`*_contract.py`** — `CONTRACT = {id, spaces:[{space, namespace, mode, schema}]}`. Defines a
  contract agent's input/output spaces and their JSON schemas. `contract_adopt.py` provisions them
  into a workspace.
- **`fleet_identity.py`** — `identity_for(agent) -> {tags, capabilities}`, resolved from the crew. The
  `FLEET_IDENTITY` dict is empty and kept only as a fallback for an agent with no reachable crew file.
- **`workflow_spec.py`** — `WORKFLOWS[id] = {schedule, vars, steps}`; each step binds an `agent` +
  `offer` with `after` edges and two-directional signals (`required_to_function` / `success_signal`).
  Every step carries a `retry`: a step without one is one transient failure from permanently red,
  and it takes every step that waits on it down too.

When you add or change an agent, it is ONE file: the crew's own declaration plus its `README` constant.
Nothing central needs updating — and `crewaimeat doctor` reports any crew that leaves a field blank,
which is the guarantee that replaced "keep these in sync".

---

## The TUI (`src/crewaimeat/tui/`)

A Textual, lazydocker-style fleet monitor + manager (`uv run crewaimeat-tui`). Clean separation so
the logic unit-tests without a terminal:

| Module | Responsibility |
|---|---|
| `fleet_state.py` | pure data layer — build the `FleetSnapshot` (process table, locks, serve.json, node index) |
| `render.py` | pure presentation — format rows / status bar / detail panes (no Textual import) |
| `agent_meta.py` | per-agent enrichment (LLM chain, README, offers, contracts, identity, overrides) — all local |
| `app.py` | the Textual `App` — table + Overview / **Test** / Config / Logs tabs, actions, modals. Status `parked` = the spawner holds the agent (the resting state of a spawn agent); `attached (no runtime)` = the node can reach it but nothing on this machine would run it |
| `actions.py` | thin wrappers over `forge` / `serve_guard` control functions (behind confirm modals) |
| `test_run.py` | live agent test — create a real task, poll the deliverable (the Test tab engine) |
| `versions.py` / `i18n.py` | version check · en/fi chrome |

**Test tab** exercises the live daemon: it creates a real AIMEAT task and polls the agent's
`latest_output` (real model, real tunnel). **Config tab** shows the LLM chain + override + offers +
contract schemas + capabilities + workflow membership. **Model picker** (`m`) pins a model and
ends its running worker (`forge.restart`), so the next wake builds the model anew.

---

## Conventions that keep it coherent

- **uv** for everything (`uv run` / `uv sync`).
- **Fail loud** — reject at the boundary or raise from one shared dispatcher; a guessing fallback is
  a bug, not a safety net.
- **Resolve `AIMEAT_HOME` via `_home.aimeat_home()`** — never re-derive the path.
- **Positive framing** in all user-facing text (say what to do).
- **One dispatcher** (`_aimeat_call`) for deterministic AIMEAT calls.
- **The model writes and judges; everything else is code.** Parsing, fetching, formatting, sending
  and checking are deterministic. A crew that never needs the model uses `CrewSpec.on_task`, which
  keeps the publish/complete callbacks; never route around them.
- **A refusal is not an empty result.** A 401/403 from the node is reported with the node's own
  code (aimeat-crewai >= 0.26), never flattened into "nothing to do".
- **No invented limits.** No `max_tokens`, character count or retry cap that is not the vendor's
  documented one or the owner's stated one.
- **Tests are the floor** — deterministic, no LLM, no network; add one when you add a behaviour.
- **Ruff** gates style (pre-commit + CI); formatting is already a no-op (line-length 120).

---

## Where to add things

| You want to… | Touch |
|---|---|
| Decide agent vs tool | the criteria in CLAUDE.md — default to an AIMEAT app-tool or workflow |
| Add a new agent | `crews/<name>_crew.py` only (+ `crewaimeat new-crew`) — declare `LLM_PROFILE` / `TAGS` / `CAPABILITIES` / `OFFERS` there; verify with `crewaimeat doctor` |
| Add an owner-editable agent | `crewaimeat new-json-agent <name>`; try a definition first with `crewaimeat try` |
| Make an agent cost nothing while idle | set its `run_mode` to `spawn` on the node (the owner's setting); `RUN_MODE = "spawn"` in the crew only states the request |
| Skip the model for deterministic work | `CrewSpec.on_task` (keeps the publish/complete callbacks) |
| Remove an agent | `crewaimeat retire <agent> --apply` (parks the crew, unregisters, stashes the token) |
| See what an agent costs | `crewaimeat costs` (money), `crewaimeat stats` (model calls, tokens, time per run) |
| Give an agent a contract | a new `*_contract.py` (`CONTRACT`), wire adoption via `contract_adopt.py` |
| Wake a JSON definition on workspace records | `record_spaces` + `"listen_for": ["tasks", "records"]` in the definition (`record_wake.py`) |
| Check that a run wrote what it should | `required_outcome` in the definition (`required_outcome.py`) |
| Cap what one run may use | `run_budget` / `tool_limits` in the definition |
| Open an address an agent was given | `public_net.session()` or `public_net.check_url()`, never a bare `requests.get` |
| Switch tools or crew files off on a computer | `CREW_TOOLS_DENY` / `CREW_DEFINITIONS_ONLY` (`.env.example`) |
| Add a tool a definition can name | `crew_def.TOOL_REGISTRY` (+ its description and the proposer's scopes); a new top-level field that works goes into `runtime_features.FEATURES` in the same change |
| Change LLM routing | the crew's `LLM_PROFILE` (its default), the owner's choice on the node (`crews.llm.<agent>`), `llm_providers.json` → `crews` (per-machine override), or the TUI model picker (per-agent pin) |
| Add a multi-step pipeline | `workflow_spec.py` (`WORKFLOWS`) + the deterministic `*_pipeline.py` stages |
| Extend the TUI | `tui/agent_meta.py` (data) + `tui/render.py` (format) + `tui/app.py` (wire) — keep render pure |
| Add fleet control | `forge.py` (logic) + `tui/actions.py` (expose) |
