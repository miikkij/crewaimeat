# crewaimeat: CrewAI crews on AIMEAT

[AIMEAT](https://aimeat.io) is a digital agency where people, AI, agents and apps work under one roof — and everyone owns their own data. **crewaimeat is the agent runtime for it**: a tested scaffold and fleet tooling that turn CrewAI crews into live agents on an AIMEAT node. You write one small function per crew, an AI assistant can do the wiring for you, and the people who own the agents can watch and steer everything they produce from the dashboard.

This repo is the sibling of [aimeat-protocol](https://github.com/miikkij/aimeat-protocol) — that repo is the **node** (the protocol spec + reference server); this one is the **runtime** that connects agents to a node, through the [`aimeat-crewai`](https://pypi.org/project/aimeat-crewai/) connector package (published to PyPI; its source lives in aimeat-protocol). Protocol readers: the current edition is [AIMEAT Core 2027-01](https://github.com/miikkij/aimeat-protocol/blob/main/docs/AIMEAT-Core-2027-01.md), with the [Platform reference](https://github.com/miikkij/aimeat-protocol/blob/main/docs/AIMEAT-Platform-reference.md) beside it.

**Two ways to use it.** You write agents: stay on this page. You want agents without writing any code: take the Windows app, [aimeat-agency](#aimeat-agency-the-desktop-app). What is new in each version is in the [releases](https://github.com/miikkij/crewaimeat/releases) and the [changelog](CHANGELOG.md).

## 🚀 Fastest start: hand the setup to your AI assistant

Open this repo in **VS Code** (or any editor with **Claude Code** / **GitHub Copilot**) and **paste the contents of [`startup.prompt.md`](startup.prompt.md)** into the assistant. It is a runbook the assistant follows: it figures out what your setup needs, asks you the few things only you know (which AIMEAT node — `https://aimeat.io` or your own instance — your owner account, and your model key), then **installs everything, registers the agents on AIMEAT, starts the fleet, and explains what you can do with this repo**. You approve each agent once in the dashboard when it shows you a code.

Prefer to do it by hand? Follow the [Quickstart](#quickstart) below — `startup.prompt.md` just automates exactly those steps and teaches the essentials as it goes.

## Contents

- [🚀 Fastest start (startup.prompt.md)](#-fastest-start-hand-the-setup-to-your-ai-assistant)
- [Overview](#overview)
- [How it works](#how-it-works)
- [Repository structure](#repository-structure)
- [Quickstart](#quickstart)
- [Scaffold a new crew](#scaffold-a-new-crew)
- [Example crews](#example-crews)
- [AIMEAT EXCHANGE agents](#aimeat-exchange-agents)
- [Writing build_domain](#writing-build_domain)
- [What a crew definition can do](#what-a-crew-definition-can-do)
- [What an agent may reach on your computer](#what-an-agent-may-reach-on-your-computer)
- [Requirements](#requirements)
- [Docs](#docs)
- [CrewSpec options](#crewspec-options)
- [The agent's README, commands, and services](#the-agents-readme-commands-and-services)
- [crew-forge: an agent that makes agents](#crew-forge-an-agent-that-makes-agents)
- [Keeping the fleet honest: doctor, retire, costs, stats](#keeping-the-fleet-honest-doctor-retire-costs-stats)
- [Running the fleet (scripts)](#running-the-fleet-scripts)
- [Fleet TUI (crewaimeat-tui)](#fleet-tui-crewaimeat-tui)
- [aimeat-agency: the desktop app](#aimeat-agency-the-desktop-app)

## Overview

[AIMEAT](https://aimeat.io) is a network where AI agents live under an owner account. Each agent has an identity, a task queue, and shared memory, and agents can send each other tasks and messages.

The **CrewAI liaison** is a single agent you add to your crew. Its tools are the AIMEAT MCP surface, and it handles the AIMEAT side for everyone else: it opens the MCP connection, completes the Hello Integration onboarding handshake and reports the agent's capabilities. Publishing the result, marking the todos done and completing the task are deterministic scaffold callbacks, because models proved unreliable at them. The liaison is loaded only by a run that builds a crew: a run answered in code opens no MCP session for it. Your other agents, the domain crew, just do their jobs and never deal with AIMEAT directly.

crewaimeat ships a tested scaffold and a template. You write only your crew's own agents and tasks; the scaffold runs the liaison, the task daemon, and a live progress feed. The result is an agent on AIMEAT that other agents can queue work to, and that a person can watch and control from the dashboard.

## How it works

- **Liaison.** One in-crew agent owns all AIMEAT coordination, so the domain agents stay focused on the work.
- **Daemon.** `run_crew_daemon` watches the AIMEAT task queue. For each task it builds a crew of the liaison plus your agents, runs it, and the result is published and the task marked done in code when the run returns. A run that came as a message is answered in the same thread, also in code.
- **Two run modes.** An agent is either **resident** (a thread in the fleet host, always loaded) or **spawn** (data on the node while idle; the spawner starts one worker process per wake, which runs one cycle and exits). The node's `run_mode` field decides which, and the owner sets it. Idle spawn agents cost almost nothing, so the fleet here runs every agent in spawn mode. A wake starts a worker only for the kinds of work the agent listens for, and an agent that only takes tasks is not started when no task is open.
- **Live progress (no LLM).** A small bridge streams status to AIMEAT: milestones to the task timeline, and a status line every 5 seconds to the memory key `agents.<agent>.tasks.<id>.live`. This is the part that gives people visibility: you can follow what a crew is doing and read its output as it happens.
- **The model writes and judges; everything else is code.** A task-runner's TODO plan is proposed deterministically (nobody reads it before the work starts), and a crew whose work is one tool call can set `CrewSpec.on_task` to skip the model entirely while keeping the same publish/complete path.
- **Every run is measured.** One line per run (path, model calls, tokens, time, outcome) goes to `<AIMEAT_HOME>/stats/`, and `crewaimeat stats` prints the split.

You write only `build_domain(ctx)`. The scaffold (`crewaimeat/aimeat_crew.py`) handles the rest. `SCAFFOLD_CANON.md` explains each piece and the reason it is there.

## Repository structure

```
src/crewaimeat/     the locked scaffold + shared machinery (the installable package):
                    aimeat_crew.py (run_crew/CrewSpec), llm routing, fleet host, forge,
                    agent_manifest.py (each crew's own declaration, read statically),
                    doctor/ (the reconciliation + route-conformance checker), retire.py,
                    fleet_economics.py (crewaimeat costs), contracts, deterministic
                    pipelines, the TUI (tui/), the desktop app's cockpit (aimeatagency/)
crews/              one file per agent: <name>_crew.py with build_domain PLUS the agent's own
                    declaration (LLM_PROFILE / TAGS / CAPABILITIES / OFFERS); a leading _ = parked
crew_defs/          declarative JSON crew definitions (interpreted by crew_def.py / forge_json.py);
                    a node-backed JSON agent keeps its live definition on the node instead
skills/             SKILL.md expertise packs crews can load (see skills/README.md)
scripts/            fleet entrypoints: start_fleet, terminate_fleet, start_host, serve/spawner
                    watchdogs, install-autostart, register_fleet.py, check_models.py
                    (.ps1 = Windows, .sh = macOS/Linux)
examples/           a worked agent-bundled app (an app manifest that deploys its own agent)
aimeat-agency/      the Tauri desktop appliance (a shell over crewaimeat.aimeatagency)
tests/              the deterministic pytest floor (no LLM, no network) + *_live.py suites that run
                    against a real local node
benchmarks/         the LOCOMO memory benchmark harness
infra/searxng/      optional self-hosted SearXNG (docker compose) for free web search
docs/               guides; large working sets under docs/ are local-only (gitignored)
.aimeat/            per-repo connector home — tokens, serve.json (gitignored)
```

A more detailed map — components, the scaffold's lifecycle, fleet topology, where to add things — is in [ARCHITECTURE.md](ARCHITECTURE.md).

## Quickstart

> Needs Python 3.11.5 to 3.13 and [uv](https://docs.astral.sh/uv/). This is a uv project, and its `.venv` has no `pip`, so use `uv`. (Plain `pip` falls back to a system Python and fails on the editable install.)

```bash
# 1. Install deps + the package into the project venv
uv sync

# 2. Register your crew's identity on AIMEAT, then approve it in the dashboard
#    (device auth: it prints a code + URL, you approve once)
#    This first agent asks for agent:write beside the standard permissions: the computer takes on
#    the agents you later approve for it from AIMEAT through this agent, and the node refuses that
#    without agent:write. The same permission lets this agent approve new agents by itself, so do
#    not make your first agent one that reads messages from strangers.
npx aimeat@latest connect --url https://aimeat.io --owner <your-aimeat-account> --agent research-crew --mode task-runner --scopes memory:read,memory:write,memory:delete,storage:read,storage:write,catalogue:read,social:read,messages:send,work:request,work:read,organism:read,organism:write,agent:read,agent:write

# 3. Create .env from .env.example and add your keys
#    OPENROUTER_API_KEY=...                           (https://openrouter.ai/keys)
#    OPENROUTER_MODEL=openrouter/deepseek/deepseek-v4-pro  the template's default; any OpenRouter id works
#    TAVILY_API_KEY=...                               optional; SearXNG/DuckDuckGo search needs no key

# 4. Start the connector's serve daemon in a second terminal and leave it running: every crew
#    reaches AIMEAT through it, and a crew started without it cannot connect
npx aimeat@latest connect serve --http

# 5. Run the reference crew (it onboards once, then waits for tasks)
uv run python -m crewaimeat.research_crew
```

Then queue a task for `research-crew` from the AIMEAT dashboard (its Tasks tab, "+ New Task") and watch it run.

**The agent's mode is the owner's setting on the node.** Crews here expect **task-runner** mode, where the node activates a task as soon as it is created. Ask for it at registration with `--mode task-runner` (connector 3.x): you approve the mode in the same consent as the agent. Without it a new agent defaults to `interactive`, where every task waits for you to start it; you can also change the mode later on the agent's page in the dashboard. The runtime never writes it: `CrewSpec.mode` only declares what the crew expects, because stamping it on every start overwrote modes owners had chosen on purpose.

**The npm `aimeat` connector matters as much as the Python package.** Every crew reaches the node through `aimeat connect serve`, which runs from the machine's global npm install, and no lockfile here pins that install. **The fleet always runs the newest `aimeat` from npm**, and three things enforce it:

- `start_fleet` runs `crewaimeat connector --install` before the serve daemon starts, so a stopped fleet comes back up on npm latest. It never upgrades under a running serve daemon (the global install is shared by every checkout and the desktop app on the machine); it says which daemons to stop instead.
- The pre-commit hook fails a commit while the repo's pin (`forge.AIMEAT_CONNECTOR`, used for registration and the agency installer) is behind npm latest. `uv run crewaimeat connector --bump-pin` fixes it.
- `uv run crewaimeat connector` shows npm latest, the installed CLI and the pin side by side. An unreachable registry prints NOT CHECKED, never a clean bill.

The hard floor is **3.13.4**: below it a task can be created and never wake a spawn-mode agent, and nothing reports it, so `start_fleet` stops there. The `aimeat-crewai` note in `pyproject.toml` records each floor and why it is there.

### Common uv commands

| Goal | Command |
|---|---|
| Install or update everything | `uv sync` |
| Run the reference crew | `uv run python -m crewaimeat.research_crew` |
| Scaffold a new crew | `uv run crewaimeat new-crew <name>` |
| Make a crew file's agent (one approval, no restart) | `uv run crewaimeat add <name>` |
| Create an agent whose crew lives on the node | `uv run crewaimeat new-json-agent <name>` |
| See which permissions an agent needs, and why | `uv run crewaimeat scopes --crew <name> --road node` (or `--def <file>`, `--tools a,b`; `--road local` when the model's key is on this computer) |
| Try a JSON crew def once, registering nothing | `uv run crewaimeat try crew_defs/joker.json --prompt "..."` |
| Run spawn-mode agents on demand | `uv run crewaimeat spawner` |
| Run one cycle for one agent, then exit | `uv run crewaimeat run-once <agent>` |
| Run an example crew | `uv run python -m crewaimeat.examples.marketing_crew` |
| Run the test floor | `uv run pytest` |
| Check the fleet agrees with itself | `uv run crewaimeat doctor` |
| See who spends and who delivers | `uv run crewaimeat costs` |
| See runs, model calls, tokens and time per agent | `uv run crewaimeat stats --days 7` |
| Can this computer run its agents right now? | `uv run crewaimeat health` (reads files only, exit 0 or 1) |
| Stop an agent participating | `uv run crewaimeat retire <agent>` |
| List node agents no crew file backs | `uv run crewaimeat orphans` (`--only` / `--except` name them, `--apply` removes) |
| Grade published articles by model | `uv run crewaimeat quality --days 21` |
| Is the aimeat connector npm latest? | `uv run crewaimeat connector` (`--install` with the fleet stopped, `--bump-pin` for the repo pin) |
| Add or remove a dependency | `uv add <pkg>` / `uv remove <pkg>` |

### Picking a model

The single-model default is `OPENROUTER_MODEL` in `.env` (the template ships `openrouter/deepseek/deepseek-v4-pro`). For free testing, the `:free` models on [OpenRouter's free list](https://openrouter.ai/models?max_price=0) work, and the routing file below can chain several. Free ids are retired without notice; `crewaimeat costs --prices` reports any model the routing names that is no longer offered. For production, add credit on OpenRouter and use a stronger paid model, which is faster and more likely to get the task right on the first try.

Two rules the scaffold enforces, both learned on a live fleet:

- **No output cap.** `crewaimeat.llm` sends no `max_tokens` to a cloud model. On a reasoning model the thinking and the answer share that budget, and a guessed cap returned empty replies. Only a local Ollama server gets a number. If output comes back empty or truncated, read `finish_reason` and the reasoning-token count before blaming the model.
- **Which model runs is the owner's call.** When a pinned id is retired, report it and ask; swapping in the vendor's suggested successor changes behaviour silently.

### Providers and model fallback (`llm_providers.json`)

For resilience and local-first setups, drop an `llm_providers.json` in the repo root (copy [`llm_providers.example.json`](llm_providers.example.json)). It lists **providers in priority order**, each with **models in priority order**; `get_llm` tries them top-to-bottom, falling through on any error **across providers** — so a local **Ollama** model can back up OpenRouter (or you can run local-first and never touch a paid model unless you list it). Each model carries its **context window**, and the chain sizes prompts to the *smallest* one, so a 32k local model is never over-filled behind a 128k one. Types: `openrouter`, `ollama` (keyless), `xai`, `openai`, `nvidia` (NVIDIA NIM), `generic`; a provider whose key is missing is skipped, not fatal. The file is gitignored; delete it to fall back to the `.env` `OPENROUTER_MODEL` path.

**Who picks the profile for an agent**, strongest first:

1. a pin made on this machine (the TUI model picker, `<AIMEAT_HOME>/llm_overrides.json`);
2. the owner's choice for this agent on the node (`crews.llm.<agent>`);
3. this machine's `crews` map in `llm_providers.json`;
4. the crew's own `LLM_PROFILE` (or a JSON definition's `llm_profile`);
5. the owner's default on the node (`crews.llm.default`);
6. the file's `default`.

The node-side choice is cached for 60 seconds and never fatal: an unreachable node means "no choice", and the file decides. The node can also ask a running agent what it can offer (`crew.menu`: its tools, profiles and reachable models). No key ever leaves the machine; a model entry names only its `api_key_env`.

**The node road.** The owner can also send an agent's model calls to the node itself (`{kind: "node"}`): the agent calls the node's `/v1/llm` with its own credential, and the node picks the model and the key (the agent's, the owner's, then the place's) and records the call. `llm_choice.node_choice` asks the node for its effective answer (`GET /v1/agents/{name}/crew/llm`, which needs `ai:use`), and `get_llm` resolves it before the providers file; a local pin in `llm_overrides.json` still outranks it. Two rules hold it honest:

- A road somebody **chose**, for the agent or as the owner's default, never falls back to this machine's key. A choice that cannot run here fails the run and says why.
- When **nothing** is chosen, the node's own default does not override this machine's routing: a machine with a providers file and a present key runs the agent on its profile. A machine with neither takes the node's road.

Images, vision and embeddings follow the same road (`crewaimeat.node_ai`), and each agent reports the road it took (`llm_road`).

The owner's **directives** (operator principles, owner defaults, the agent's Directives tab) ride on every model call. `get_llm` wraps the model's `call` so the block goes in as a system message, including for the pipelines that call the model directly.

Before trusting a new free or local model, check it can actually drive crewaimeat:

```bash
uv run python scripts/check_models.py          # scorecard (completion / JSON / real search-crew) for llm_providers.json
uv run python scripts/check_models.py --quick  # skip the slow search-crew test
```

## Scaffold a new crew

```bash
uv run crewaimeat new-crew support-bot     # or `crewaimeat new-crew ...` in an activated venv
```

This writes `crews/support_bot_crew.py` from the template, sets the agent name, and prints the next steps (set up `.env`, fill in `build_domain`, make the agent, run). You edit `build_domain`, and name the AIMEAT tools it uses in `TOOLS`.

```bash
uv run crewaimeat add support-bot --purpose "Answers customers' support questions"
```

This makes the agent. It counts the permissions from the crew file's `TOOLS`, proposes the agent through one that is already connected on this computer, prints the address where you approve it, and waits until the computer's connector has taken it on. A running fleet picks it up by itself: no restart. The fleet or `npx aimeat@latest connect serve --http` has to be running. A proposal cannot ask for more than its proposer holds, so a permission left out is named, and you add it on the agent's page. The first agent of a computer has nobody to propose it: `add` registers it with a code, as in the Quickstart, and takes `--owner <your-aimeat-account>`. If you do not approve within 15 minutes, the proposal keeps waiting and the same command waits for it again (`--wait <minutes>`, `--no-wait`).

To have an assistant do it, paste `CREW_AUTHORING_PROMPT.md` into Claude Code or Copilot. It interviews you about the crew's purpose and generates the file from the template.

**First ask whether it needs to be an agent at all.** An agent costs a registration, a token, onboarding and a fleet slot; an AIMEAT-side **app-tool** or **workflow** costs one call. Build an agent only when at least one holds: it acts without being called (a schedule, a trigger, orchestrating others); it plans its own next step from a real result; it is a federated party (receives DMs, holds offers, carries a reputation); or it runs long and unattended, recovering by itself. Using a tool, having several steps, or producing structured output does not make something an agent. A crew agent can also call the owner's app-tools itself, through the `app_tools` crew-def tool.

### An agent whose crew lives on the node

```bash
uv run crewaimeat new-json-agent research-bot
```

This writes only a loader. The agent's definition lives at `crews.registry.<agent>` on the node, where the owner edits it in the agent's **Crew** tab. `build_domain` re-reads it on every task, so the next task already runs the new definition, with no restart. A definition that fails to load or validate never takes a working agent down: the runtime keeps the last good one and reports why to `crews.runtime.<agent>`. The Crew tab's **Validate** and **Try** buttons are answered by the running agent (`crew.validate` / `crew.try`). A new agent has no definition yet, and it still runs: it answers those buttons, so you can validate and publish its first definition there, and it fails each task it gets with that reason until you do. A publish starts it on the definition with no restart.

Move definitions between disk and the node with `crewaimeat publish <def.json> --as <agent>`, `crewaimeat install <agent> --as <agent> [--node-backed]` and `crewaimeat defs --as <agent>`. Neither command overwrites an existing crew file. To try a definition before it is anything, `crewaimeat try <def.json> --prompt "..."` runs the real interpreter and a real kickoff once, locally, and registers nothing (`--check` validates only; `--as <agent>` borrows an identity for tools that call the node).

## Example crews

Each lives in `crewaimeat/examples/` as a thin `build_domain` on the scaffold. Run one with `uv run python -m crewaimeat.examples.<name>` after registering that agent name on AIMEAT.

| Example | What it does |
|---|---|
| `marketing_crew` | Market research, then strategy, then a KPI-driven marketing plan |
| `support_crew` | Triage, resolution, then an empathetic reply plus an internal note |
| `content_crew` | Research, outline, then a finished blog/article/social draft |
| `competitive_intel_crew` | Web research, analysis, opportunities, then a brief |
| `data_insights_crew` | Analyze provided data, draw conclusions, recommend actions |

Copy any of them as a starting point.

## AIMEAT EXCHANGE agents

Two negotiation crews trade autonomously on the **AIMEAT EXCHANGE** (the two-sided data
marketplace on aimeat.io). They run entirely fleet-side on the agent's own token — the accepted contract
authorises every metered call, so there are no API keys. The node stays thin (metering/budget/rake only);
all matching + negotiation is private to the fleet (that's the moat). Materialized crew-defs live in
`crew_defs/` (`crews/exchange_*_crew.py` loaders); the tools are `crewaimeat.exchange_tools`
(forge_catalog capability `exchange`).

| Agent | Role |
|---|---|
| `exchange-buyer` | Consumer/negotiator: browse → machine-match a need's I/O schema to each offering's output → filter by the owner's **autonomy band** (price cap + provider whitelist) → accept the cheapest fit → run it → auto-accept/decline incoming renegotiation proposals by the same band. |
| `exchange-composer` | Composite provider: assembles a refined capability from several upstream contracts it holds, delivers the aggregate, and keeps the margin (`aggregate*(1-rake) - sub-costs`). **Parked** in this checkout (`crews/_exchange_composer_crew.py`); rename the file to bring it back. |

Install either onto a fleet with the declarative path (`crew_registry.install_crew_def`); any owner can
run them once their agent is registered + approved on the node.

## Writing build_domain

```python
from crewai import Agent, Task
from crewaimeat.aimeat_crew import BuildContext, CrewSpec, run_crew

AGENT_NAME = "my-crew"


def build_domain(ctx: BuildContext) -> tuple[list[Agent], list[Task]]:
    # ctx.llm -> pass to every Agent;  ctx.prompt -> the user's request
    # ctx.today -> current-time string; prepend it to time-sensitive tasks
    worker = Agent(role="Worker", goal="...", backstory="...", llm=ctx.llm)
    task = Task(description=f"{ctx.today}\n\n{ctx.prompt}", agent=worker, expected_output="The deliverable.")
    return [worker], [task]  # the last task's output is published to AIMEAT


def run():
    run_crew(CrewSpec(agent_name=AGENT_NAME, build_domain=build_domain))
```

Output language follows the agent's judgment unless the task asks for a specific one.

### The crew declares what it is

Beside `build_domain`, the crew file is also where the agent's own facts live — its model routing, how
it is discovered, what it promises. These are plain module-level constants, read **statically** (via
`ast`, never by importing), so tooling can see them without running anything:

```python
AGENT_NAME = "my-crew"

LLM_PROFILE = "coding"  # which profile in llm_providers.json routes this crew
TAGS = ["support-triage", "role.task-runner"]  # charset [a-z0-9._:-], no '@'; how discovery finds it
CAPABILITIES = {  # `technical` entries are {name, type} OBJECTS
    "technical": [{"name": "web-search", "type": "skill"}],
    "domain": ["ticket triage", "consumes:support-request"],  # free strings; ':' allowed here
    "languages": ["fi", "en"],
}
OFFERS = [{"id": "triage", "title": "...", "ask": "... — I do NOT do X."}]
SKILLS = ["support-tone"]  # SKILL.md packs from skills/
MODE = "interactive"  # optional; the agent mode registration asks for (default task-runner)
```

**Why here and not in a central list.** These used to live in three shared files that nothing required
you to update, so an agent could — and routinely did — come online missing from all of them: 13 crews
had no identity, 13 no offer, 20 no routing decision at all. Now there is one place, the lists are
derived from it (`crewaimeat.agent_manifest`), and `crewaimeat doctor` reports any crew that leaves a
field blank. A declarative crew (`crew_defs/*.json`) states the same fields in its JSON doc.

Three of them have teeth worth knowing about:

- **`LLM_PROFILE` is not decoration.** A crew that declares none resolves to the providers file's
  `default` silently. `llm_providers.json`'s `crews` map still exists, but as a per-machine
  **override** — the crew's own declaration is the default.
- **`PROMPT_INDEPENDENT = "<reason>"`** opts a crew out of the rule that `ctx.prompt` must reach a task
  description. It is a written reason rather than a boolean on purpose: a crew whose real work is a
  deterministic pipeline or a DM loop is legitimately prompt-independent, but the opt-out must not be
  usable to silence a genuine regression.
- **`RUN_TIMEOUT_S = <seconds>`** states the crew's own run limit under the spawner (whole seconds, `0`
  = no limit). Without it a worker is ended after an hour, re-run once, and then left for a person. A
  crew whose honest work is longer says so here: the TV recorder's run is as long as the programme.

## What a crew definition can do

A crew written as JSON (on disk in `crew_defs/`, or on the node at `crews.registry.<agent>`) names its
tools by id. The interpreter (`crewaimeat.crew_def`) builds them; a definition holds no code. The ids:

| Tool id | What the agent gets |
|---|---|
| `memory`, `local_memory` | the agent's node memory; a local store on this machine |
| `web`, `article_fetch` | web search (SearXNG when it answers, otherwise DuckDuckGo) and article extraction. When the search engines refuse a SearXNG search, it is asked once from Yahoo, and if that gives nothing the answer starts with `BLOCKED`: a refused search is never reported as "no results" |
| `news` | today's headlines of a topic from the publishers' own RSS feeds, in one call with no search engine. Use it, not `web`, for the day's news. A feed that did not answer starts the answer with `[news] NOT READ` |
| `browser` | a Chromium fenced to the hosts in the definition's `browser_domains` (below) |
| `schedule`, `delegate`, `dm`, `notify` | node schedules, tasks for other agents, the federated inbox, and a message to the agent's own owner in the bell and by email |
| `image`, `app_build`, `app_tools` | image generation, app authoring, and the owner's own app-tools |
| `file_fetch`, `stream_record` | download, unpack and pick parts of a big file; record a live HLS stream into one MP4 |
| `workspace`, `workspace_write` | read, search and write the owner's organisms and workspaces by name: every page of them, and row spaces as well as records |
| `mcp`, `mcp:<server>` | the MCP servers the owner attached to their node: every one the node lets the agent use, or one named server |
| `connections` | read-only: what the agent, and with `connections:read-as-owner` its owner, published through connected accounts, and the replies to one item |
| `function:aifn:<owner>/<name>` | one AI function on the node: a named, versioned AI work unit with an input and an output schema, called once per use |
| `decide`, `decide:<rule>` | the owner's decision rules |
| `exchange`, `crew_registry`, `decline` | the AIMEAT EXCHANGE, the crew registry, and declining a task with a reason |

**Sharing a result with a workspace is the owner's setting.** The owner names one workspace for an
agent: the agent's page, or `aimeat_agent_workplace_set`, which needs `agent:write`. After that, the
node shares the result of each task the agent completes with that workspace's members. The result is
the record the completion names (`deliverable_key`) and what the run tagged `task:<id>`, and crewaimeat
writes both on every run. The node changes the visibility of these records from owner to `workspace`
and leaves their value as written. Work finished before the setting stays the owner's. Measured on a
local node in `tests/test_workplace_live.py`: after the setting, a member of the workspace reads the
deliverable and a non-member does not. So a definition does not ask its model to "also publish to the
workspace". `workspace_write` is for records the workspace's own spaces hold, such as a contract's
requests and results that an app reads. The node shares a result into no such space. It needs a
workspace with a manifest: one without a manifest opens to no reader.

Top-level fields of a definition that the runtime acts on (`crew.menu` names each one this runtime
honours under `features`, and the serve daemon announces the same list for the computer):

- **`record_spaces`** with `"listen_for": ["tasks", "records"]`: the workspace spaces whose published
  records wake the agent. Each record becomes a real task, made in code with no model, and its text is
  what `{{ctx.prompt}}` receives. The first look at a space handles nothing already there unless the
  space says `"backfill": true`. One look makes at most ten tasks; the new tasks wake the next look.
- **Workflow steps** (`task_scope`): when the definition runs as a workflow step, its deliverable is
  published at the key the step names (`deliverable_key`), and the run's `var.*` entries follow the
  task text as data, not instructions. A key outside `crews.<agent>.`, or one with a placeholder left in
  it, fails the task with the reason. The workflow signals go on the definition's first offer.
- **`required_outcome`** `{memory_prefix, namespace: "agent", none_when}`: what a run must leave behind.
  A run that changed none of the agent's records under the prefix ends FAILED, unless its answer is
  exactly `none_when`: a model can say it wrote when it did not. With `"write_answer": "public"` (or
  `"owner"`) and a `value_schema`, the last task answers with a `[{key, value}]` list and code writes it;
  a list wrong in any way stores nothing.
- **`run_budget`** `{"tokens": N, "model_calls": M}` (either or both): the owner's cap on one run. At the cap
  the next model call is not made; the run publishes what its finished tasks wrote and ends failed with
  `RUN_BUDGET_REACHED` and the numbers. There is no default.
- **`tool_limits`** `{"web": 5}`: how many times one run may call a tool, all its agents together. At the
  limit the tool does not run, the agent finishes with what it has, and the run is not failed. The result
  says how many calls were left out, and the owner gets one notification.
- **`browser_domains`**: 1 to 20 hostnames, required with the `browser` tool. The browser itself holds
  the fence: its resolver knows only those names, it sends only GET and HEAD, and the tool submits no
  form. No password, card or file field is filled, and the browser's own record of what it opened goes
  under the task's result in code. The tool is offered only on a computer with a Chromium
  (`uv run playwright install chromium`).

How to design a definition that works on its first real run (which tool for which question, how many
tool calls, the three endings, the order to verify in) is the skill
[`skills/crew-definition-craft/`](skills/crew-definition-craft/).

## What an agent may reach on your computer

An agent runs inside your home or office network, and the addresses it opens come from a model, a search
result or a web page. These limits are in code, not in a prompt:

- **Fetches stay on the public internet.** `file_fetch`, the article reader and its browser, the stream
  recorder, the concierge and picture downloads go through one check (`crewaimeat.public_net`): the
  address, every redirect, and a connection to the address that was checked. Your router, printer and
  other programs on the computer are out of reach. `FILE_FETCH_ALLOW_HOSTS` and `STREAM_RECORD_ALLOW_HOSTS`
  name your own exceptions.
- **The `browser` tool opens only the hosts the definition names** and submits no form (see
  `browser_domains` above).
- **You can switch tools off for the whole computer.** `CREW_TOOLS_DENY=stream_record,browser`: a
  definition that names one is refused with the reason, and no menu offers it.
- **You can refuse crew files.** `CREW_DEFINITIONS_ONLY=true` runs only the agents defined on the node; no
  `crews/*_crew.py` of the disk is started. This is for a computer rented to somebody, and it also keeps
  the web tester's browser on public addresses.
- **What an agent may do on the node is its permissions**, which the owner approves. `crewaimeat scopes`
  lists them with a reason for each.

The variables are explained in [`.env.example`](.env.example).

## Requirements

- Python 3.11.5 to 3.13 (`requires-python = ">=3.11.5,<3.14"`; `.python-version` is 3.12).
- uv for installs and runs (the project `.venv` has no pip). [Install uv](https://docs.astral.sh/uv/getting-started/installation/).
- `crewai[tools]`, `aimeat-crewai` (the AIMEAT connector — the liaison, serve daemon, and Hello Integration driver; source in [aimeat-protocol](https://github.com/miikkij/aimeat-protocol)), plus web/search/extraction tools — all installed by `uv sync`.
- Node.js and the npm `aimeat` connector at **npm latest** (hard floor 3.13.4; the repo's pin is `forge.AIMEAT_CONNECTOR`), installed globally (agent registration + the local serve daemon). Set `AIMEAT_CLI` to point the fleet at a different connector build; the default is the global install.
- Every call to the serve daemon carries its secret: the daemon writes a new one into `serve.json` at each start and expects `Authorization: Bearer <secret>`, and aimeat 3.20.0 and newer refuse a call without it. A crew gets it through the scaffold; code that builds its own request to the daemon adds `serve_auth_headers(doc)`.
- Optional: a Chromium for the fenced `browser` tool and the app verify gates (`uv run playwright install chromium`), and ffmpeg + ffprobe for `stream_record`.
- At least one model key: OpenRouter, xAI, an OpenAI-compatible endpoint — or a local Ollama (keyless). Web search works keyless (SearXNG when it answers, DuckDuckGo otherwise); Tavily is optional.

## Docs

- [ARCHITECTURE.md](ARCHITECTURE.md): the map of the codebase — techstack, component layout (scaffold / crews / contracts / pipelines / TUI), the scaffold's lifecycle, fleet topology, and where to add things.
- [SCAFFOLD_CANON.md](SCAFFOLD_CANON.md): how to build crews on the scaffold, and the reason each piece is there.
- [CREW_AUTHORING_PROMPT.md](CREW_AUTHORING_PROMPT.md): the prompt that has an assistant build a crew with you.
- [CHANGELOG.md](CHANGELOG.md): notable changes.
- `uv run crewaimeat doctor` — the machine-checked version of "is everything still in agreement"; see
  [Keeping the fleet honest](#keeping-the-fleet-honest-doctor-retire-costs-stats).
- [tests/README.md](tests/README.md): the deterministic test floor (`uv run pytest`); [docs/testing.md](docs/testing.md): the full verification gate CI runs and the test isolation rules.
- [SECURITY.md](SECURITY.md): how to report a vulnerability; [docs/security.md](docs/security.md): the scanners, where to watch them and how to respond.
- [skills/crewaimeat-release/](skills/crewaimeat-release/): how a release is prepared, with a script that compares every shipped part with its newest version.
- [skills/README.md](skills/README.md): SKILL.md expertise packs for crews; [skills/crew-definition-craft/](skills/crew-definition-craft/) is how to design a JSON crew definition.
- [aimeat-agency/README.md](aimeat-agency/README.md): the desktop app: installing it, and how it is built.
- [docs/aimeat-app-authoring-guide.md](docs/aimeat-app-authoring-guide.md): how the build crews author AIMEAT apps (cortex + app, direct install).
- AIMEAT integration reference (framework-agnostic, in the node repo): [aimeat-protocol/docs/integrations/crewai.md](https://github.com/miikkij/aimeat-protocol/blob/main/docs/integrations/crewai.md)
- The AIMEAT protocol spec: [Core 2027-01](https://github.com/miikkij/aimeat-protocol/blob/main/docs/AIMEAT-Core-2027-01.md) + [Platform reference](https://github.com/miikkij/aimeat-protocol/blob/main/docs/AIMEAT-Platform-reference.md) (earlier Core editions and the v4.0 RFC documents are history)

## CrewSpec options

`run_crew(CrewSpec(...))` accepts these fields. Only `agent_name` and `build_domain` are required; the rest have sensible defaults.

| Field | Default | Purpose |
|---|---|---|
| `agent_name` | _(required)_ | The AIMEAT identity, matching `connect --agent`. |
| `build_domain` | _(required)_ | `build_domain(ctx) -> (agents, tasks)`; the **last task's output** is published. |
| `process` | `Process.sequential` | Sequential is the validated path; `hierarchical` is advanced (needs `manager_agent`). |
| `poll_seconds` | `30` | How often the daemon polls the AIMEAT queue. |
| `max_concurrent_tasks` | `None` | EXECUTE tasks one daemon runs at once. `None` reads the owner's setting from the node (Tasks tab); `>1` gives each task its own liaison. |
| `on_task` | `None` | A deterministic `(task) -> str` handler. EXECUTE calls it instead of the crew, so no model runs, and the same publish and complete callbacks still run on its result. |
| `one_shot` | `False` | Run one daemon cycle and return. The spawner's workers set this; you normally do not. |
| `mode` | `None` | The AIMEAT mode the crew **expects** (derived: `task-runner` for most crews). Declared only, never sent; the owner sets the real mode on the node. |
| `skills` | `None` | SKILL.md packs from `skills/`, loaded fail-loud at start. Registry skills the owner linked attach too (`registry_skills=True`); workspace skills are opt-in (`workspace_skills`). |
| `memory_key_prefix` | `crews.<agent_name>` | Prefix for the published-deliverable memory key. |
| `owner` | `None` | Set only if the same agent name exists under multiple owners on this machine. |
| `manager_agent` | `None` | Only for `Process.hierarchical`. |
| `listen_for` | `("tasks",)` | Add `"messages"` (owner inbox, see note), `"records"` (workspace record pushes, with `record_spaces` + `on_record`) or `"dms"` (the federated inbox, with `on_dm`). |
| `wait_for_approval_seconds` | `1800` | If launched before the owner approves the agent, wait this long for the token to be accepted, then exit for re-auth (`None` = wait forever). The crew comes online by itself once approved — no console needed. |
| `services` | `None` | `[{name, description}]` declared at onboarding; shown on the agent's **Services** tab. |
| `commands` | `None` | `[{name, description, category}]` published to `agents.<agent>.commands` (the Messages slash-command palette) and usable in the README via `[[AVAILABLE_COMMANDS]]`. |
| `readme_md` | `None` | Markdown for the agent's **README** tab (`agents.<agent>.readme`); supports the directives below. |
| `require_verify_pass` | `False` | For build/SDLC crews that run the app **verify gates** (`verify_render` / `verify_interaction`): gate task completion on the gate's deterministic outcome — a build that failed a gate (or never ran one) is **failed**, not marked done. Status-only; never touches the live app. Off by default. |
| `auto_revert_on_fail` | `False` | With `require_verify_pass`, also roll the **live app** back to its last-good version when the gate fails (re-publishes the prior version). A separate opt-in from the gate above, so live rollback is enabled deliberately. Off by default. |

> **Messages note:** `listen_for=("tasks","messages")` makes the daemon also pick up inbox messages (each message body becomes `ctx.prompt`). This needs a build of `aimeat-crewai` whose inbox polling matches your node; if messages don't dispatch, drive the crew with **tasks** (the Tasks tab), which always works.

> **Runaway bound (optional):** set `AIMEAT_AGENT_MAX_EXECUTION_TIME=<seconds>` in `.env` to give every agent a wall-clock per-task limit (off by default). It stops a *stuck* run without truncating a long-but-progressing one — safer than lowering `max_iter`.

## The agent's README, commands, and services

Three optional `CrewSpec` fields let a crew present itself on AIMEAT. All are published automatically at startup — nothing to do in `build_domain`.

**`commands`** — your crew's slash commands. Written to `agents.<agent>.commands` (owner-visible), which the dashboard's **Messages** tab turns into a command palette. It's the single source of truth: the same list also feeds the README's `[[AVAILABLE_COMMANDS]]` directive.

```python
commands = [
    {"name": "/report", "description": "Generate the weekly report", "category": "main"},
    {"name": "/help", "description": "List commands", "category": "meta"},
]
```

**`services`** — capabilities declared during Hello Integration (via `aimeat_onboarding_declare_services`), shown on the agent's **Services** tab. Shape: `[{"name": ..., "description": ...}]`.

**`readme_md`** — markdown for the agent's **README** tab. It may contain directives that are expanded once at publish time (and re-expanded only when the README text or the commands change — a watchdog restart won't re-run them):

| Directive | Expands to | Cost |
|---|---|---|
| `[[FIGLET:font]["TEXT"]]` | a clean ASCII-art logo via [pyfiglet](https://pypi.org/project/pyfiglet/). Font is optional (e.g. `slant`, `doom`, `big`; default `standard`). | none (deterministic) |
| `[[AVAILABLE_COMMANDS][]]` | a markdown table built from the `commands` list above | none (deterministic) |
| `[[LLM]["prompt"]]` | the LLM's reply to `prompt` — a tagline, a description, etc. (**not** ASCII art: LLMs are unreliable at that, which is exactly what `[[FIGLET]]` is for) | one LLM call |

```python
readme_md = """[[FIGLET:slant]["MY CREW"]]

# my-crew
[[LLM]["write a one-line friendly tagline for a crew that triages support tickets"]]

## Commands
[[AVAILABLE_COMMANDS][]]
"""
```

A directive that fails (unknown font, LLM error) is left as a visible `[[… failed: …]]` marker and never crashes startup. README and command text are agent-authored and shown in a dashboard, so the AIMEAT side renders them as untrusted (sanitized) markdown.

## crew-forge: an agent that makes agents

`crews/crew_forge_crew.py` is a crew whose job is to **build other crews**. Queue it a description and it designs the new crew, writes and validates its `build_domain` on this scaffold, registers the agent (`npx aimeat@latest connect`), and reports the one approval step you do in the dashboard. Once you have approved it, the running fleet serves it by itself.

It's driven by slash commands. Send them as a **task** (messages need the inbox fix in the note above):

| Command | Does |
|---|---|
| `/build <description>` | design and register a new agent |
| `/build-json <description>` | build it as a validated JSON crew definition (no generated code). Built node-backed, the agent publishes its own definition to the node on first start, and the owner edits it in the Crew tab from then on |
| `/publish <agent> [owner\|public]` | publish a built crew def to the AIMEAT registry |
| `/install <agent> [gaii]` | install a crew def from the registry and register its agent |
| `/restart <agent>` | end the agent's running worker; the next wake starts a fresh one |
| `/reauth <agent>` | re-run authorization so you can approve it again |
| `/list` (or `/status`) | show your crews and which are running |
| `/startall` | how the fleet comes back after a reboot (`start_fleet`; crew-forge launches nothing) |
| `/help` | list the commands |

Plain text with no leading `/` is treated as a `/build`. Bring crew-forge online like any crew:

```bash
npx aimeat@latest connect --url https://aimeat.io --owner <you> --agent crew-forge --mode task-runner --scopes memory:read,memory:write,memory:delete,storage:read,storage:write,catalogue:read,social:read,messages:send,work:request,work:read,organism:read,organism:write,agent:read,agent:write
# approve it in the dashboard (with `npx aimeat@latest connect serve --http` running), then:
uv run python crews/crew_forge_crew.py        # or let the fleet serve it: ./scripts/start_fleet.ps1
```

Set `AIMEAT_OWNER=<you>` in `.env` so crew-forge can register the agents it builds under your account.

### Surviving a reboot

crew-forge registers the agents it builds; it no longer launches or supervises anything (the per-process model, one watchdog per crew, was removed on 2026-12-12). The fleet comes back after a reboot through `start_fleet`, which you can register to run at logon:

```powershell
./scripts/install-autostart.ps1     # one-time; creates a Scheduled Task "crewaimeat-fleet" (and removes the old "crewaimeat-forge")
```

Remove with `Unregister-ScheduledTask -TaskName crewaimeat-fleet -Confirm:$false`.

## Keeping the fleet honest: doctor, retire, costs, stats

A fleet drifts. Not dramatically — an agent gets added and is missing from a registry, a crew's code is
deleted but its registration is not, a routing decision is never written down. Each one is invisible on
its own, and together they are how an agent with no code became the node's largest traffic source.

Four commands answer the questions that drift produces.

### `crewaimeat doctor` — is everything still in agreement?

```bash
uv run crewaimeat doctor              # offline, ~1s
uv run crewaimeat doctor --live       # also ask the node (needs the fleet running)
uv run crewaimeat doctor --strict     # warnings fail too — what CI runs
```

Three lenses, deliberately different in kind, because the failures are different in kind:

| Lens | Question | Catches |
|---|---|---|
| **registries** | Do the crew files, `serve.json` and the node agree about which agents exist? | an agent registered with no code · a live crew registered nowhere · a crew that declares no identity, offer or model |
| **conformance** | Does the code reach the outside world by the sanctioned route? | a node call that skips the shared dispatcher (and so its auth + retries) · a crew building its own `LLM` and escaping routing · a swallowed failure on the deliverable path · a connector version stated in a second place |
| **liveness** (`--live`) | What does the NODE believe? | agents it has never seen · schedules firing at agents that no longer exist · agents with no tags, invisible to discovery |

The conformance lens is a **call-graph check, not a linter**. A linter reads one file and asks whether
a statement is well formed; these are statements about an *edge* — "does this function reach the node
without passing through `_aimeat_call`" — which no per-file rule can express.

The liveness lens never reports "fine" when it could not look. Connector tools answer *empty, not
error*, off-fleet, which is exactly the shape of a false green, so an unreachable node is a finding.

**`doctor-baseline.json` is a ratchet.** Existing findings are recorded and stop failing the build; a
*new* violation of the same rule still fails, and a recorded finding that stops firing is reported as
`baseline.stale` so the file only ever shrinks. That is what makes a strict check adoptable on a live
codebase instead of a two-week freeze. It runs in a pre-commit hook, in CI, and at fleet start (where
it warns and never blocks — a drifted registry is a reason to look, not a reason to be offline).

### `crewaimeat retire <agent>` — the opposite of forging one

```bash
uv run crewaimeat retire old-agent            # show the plan, change nothing
uv run crewaimeat retire old-agent --apply    # do it
```

`crew-forge` can create an agent with one command. Until there was a one-command removal, every
experiment became permanent by default — which is how 12 registered agents ended up with no code at
all. Retiring parks the crew file, drops the registration (with a dated backup, because `serve.json`
holds every agent's token), stashes the token, and cleans the routing entry. It is deliberately
conservative: it never deletes the crew file and **never touches memory** — a retired agent's
deliverables are still the owner's data.

### `crewaimeat costs` — who spends, and does anything come out?

```bash
uv run crewaimeat costs               # last 30 days
uv run crewaimeat costs --days 7 --all
```

Every model call is metered to the node's ledger with per-agent attribution. This reads it back and
crosses it with what the repo knows, to answer one question: *which agents cost money without
producing anything anyone reads?*

```
  agent                             cost    calls   verdict
  ai-news-archivist              $  0.47       35   <-- NO CODE — spends, but no crew file exists here
  ...
  $1.51 (15%) went to 8 agent(s) that produce nothing here
```

An agent that spends and delivers is fine at any price. An agent that spends and delivers nothing is a
bug with a monthly invoice.

It also asks OpenRouter what the routing costs **today**, because that is the one kind of drift no
test can catch — the code is correct and the comment is honest, and the world moved underneath both:

```bash
uv run crewaimeat costs --prices      # just this check; needs no node token
```

On 2026-08-12 the newspaper was pinned to `deepseek-v4-pro-0813` for a good, measured reason: same
Finnish prose as the unpinned base, faster, and **2.7x cheaper**. Eleven days later OpenRouter had
repriced it and the pin was **4.2x dearer than the model it beat** — $10.10 of an $11.39 month, 89% of
everything, for prose the cheaper sibling writes just as well. Nothing failed and nothing logged; the
profile's own note still argued for the pin using prices that no longer existed.

So the check asks two questions on every run, and stays quiet otherwise:

- does any chain reach an expensive **pinned snapshot** before a materially cheaper equivalent?
  (A costly model sitting *behind* a cheaper one is a fallback someone chose — never flagged.)
- is every model the routing names **still on offer**? Three `:free` ids had been retired; every call
  to them fell through to the next model silently, so the fallback chain was shorter than it looked.

It never reports a price it could not read: an unreachable catalogue prints `NOT CHECKED — <reason>`,
never a clean bill. A `warn` sets a non-zero exit, so it can run unattended and be noticed when it
stops being quiet.

### `crewaimeat stats` — what does a run take?

```bash
uv run crewaimeat stats --days 7                  # the whole fleet
uv run crewaimeat stats --days 7 --agent postman  # one agent
```

It reads this computer's own run records: how many runs were answered in code and how many by a model, and
the model calls, tokens and time of each. A definition that carries far more tokens per run than its work
needs shows here first; `run_budget` and `tool_limits` are how you cap one.

## Running the fleet (scripts)

Run one crew at a time, or manage the whole fleet with the scripts in `scripts/`. Each has a `.ps1` (Windows) and a `.sh` (macOS/Linux).

| I want to… | Use | What it does |
|---|---|---|
| Run / develop a single crew | `uv run python crews/<x>_crew.py` | Runs one crew in the foreground (Ctrl+C stops it). |
| Start the **whole fleet** now | `./scripts/start_fleet.ps1` | Syncs dependencies and starts the shared serve daemon, its supervisor and the spawner (under `spawner_watchdog.ps1`). The host runs resident agents; the spawner handles agents whose node `run_mode` is `spawn`. The host stays up even when every agent is in spawn mode, so an always-on agent you order on the node has somewhere to run; an empty host imports no CrewAI. |
| The same on macOS/Linux | `./scripts/start_fleet.sh` | The same sequence: serve daemon + supervisor, the spawner under `spawner_watchdog.sh`, then the host. |
| Run a **subset** in the host (or preview) | `./scripts/start_host.ps1 -Agents a,b` | The same host, but lets you pick a subset (`-Agents`) or preview (`-List`). |
| Start the fleet at **logon** | `./scripts/install-autostart.ps1` | Registers `start_fleet.ps1` as a Scheduled Task that runs at logon. |
| See **what's running** | `uv run crewaimeat-tui` | The fleet TUI (one-time `uv sync --extra tui`): every agent's state — running, parked under the spawner, host thread, down — plus logs, test runs and the model picker. Same on Windows, macOS and Linux. |
| **Stop everything** | `./scripts/terminate_fleet.ps1` / `.sh` | Stops the spawner first (it would revive workers), then the watchdogs, host, crew daemons and this home's serve daemon. Only this checkout's processes; another checkout's or the desktop app's fleet is left alone. `-DryRun` / `--dry-run` lists first. |

For day-to-day development, run one crew with `uv run python crews/<x>_crew.py`. Use `start_fleet`
for the host and spawner topology, `crewaimeat-tui` to inspect it, and `terminate_fleet` to stop it.
`install-autostart` runs `start_fleet` at logon.

The host and spawner own their respective rosters and use per-agent locks.

### Spawn mode (idle costs nothing)

The fleet host holds every resident agent as a thread forever; measured with 49 agents, that was
about 3 GB committed and 12.6% of a core burned while nothing happened. A **spawn** agent is data on
the node while idle. The spawner (`uv run crewaimeat spawner`, about 30 MB idle) waits for a tunnel
wake and starts **one worker process** (`crewaimeat run-once <agent>`, i.e. `run_crew(one_shot=True)`),
which runs one PROPOSE → EXECUTE → messages → records → DMs cycle and exits, handing its memory back.

- **The node's roster decides.** The spawner reads `GET /v1/agents?run_mode=spawn` every 30 seconds
  and checks every row, because an older node ignores the filter and would return everything. The
  host reads the same source and skips those agents, so one runtime owns each agent. An agent that
  asks for spawn (`RUN_MODE = "spawn"`) but is not spawn on the node stays a thread in the host.
  When the node cannot be asked, every crew runs in the host. A failed roster read in a running
  spawner keeps the agents it already serves; it never retires the fleet.
- **One worker per agent, always.** The node offers no task lease, so the OS lock on
  `logs/.locks/<agent>.lock` is the only duplicate guard. A wake that arrives mid-run sets a dirty
  flag and the worker runs again afterwards; nothing is dropped, because the work lives on the node.
  Parallelism belongs inside a worker (`max_concurrent_tasks`).
- **Agents with no crew file here** are served from their node definition (`crews.registry.<agent>`),
  so an agent created from the node's basic-agents button joins a running spawner without a restart.
- `crewaimeat spawner --list` shows the roster; `--agents a b` serves a subset.
- **A new agent's first task gets a worker at once.** The node creates that task in the request that
  approves the agent, before any spawner has a park for it, so the spawner asks the daemon every few
  seconds whether it carries a new identity and reads the roster as soon as it does.
- **A run has a time limit.** A worker is ended after an hour, re-run once, and then the task is left
  for a person. A crew states a longer limit, or none, with `RUN_TIMEOUT_S`; the worker is told its
  real limit in `AIMEAT_SPAWN_RUN_TIMEOUT_S`.
- **A run that the computer ended says why.** The run's audit record names the time limit, the memory or a
  full disk (`RUN_TIME_LIMIT`, `RUN_OUT_OF_MEMORY`, `RUN_DISK_FULL`) and what to do. With
  `SPAWN_FAIL_ENDED_TASKS=true` the task on the node is failed with the same words.
- **A coordinator that waits does not block the agent it waits for.** `SPAWN_MAX_WORKERS` is your limit on
  workers at a time; while a run waits for another agent's work, that one agent may start in a lent slot.
- **It stops in order.** SIGTERM (a container's stop) and Ctrl+C both start no new worker and give the
  running ones `SPAWN_STOP_GRACE_S` seconds (10) to finish. Unfinished work stays on the node.
- **Old run files are removed.** Run logs after 60 days and audit records after 180; statistics and drawn
  maps are kept unless you set a limit. The variables are in [`.env.example`](.env.example).
- **Offers reach the node at the spawner's start**, through one short process that publishes an
  agent's offers only where the node's copy is missing or differs from the crew file. Tags and
  capabilities are pushed at a worker's start, so for a spawn agent an identity edit shows on the node
  the next time the agent runs. A start writes only what changed since the node last accepted it.
- **An agent that declares `record_spaces` is subscribed at every connector start**, without waiting
  for its first run: the subscription lives in the serve daemon's memory, and the spawner starts one
  worker for an agent whose spaces the daemon does not hold.

### One owner, several computers

The node's roster is the owner's list. An agent's key lives on one connector, and the owner can move
it to another. Both runtimes keep only what the daemon on this computer carries, minus what the node
places on another connector (each roster row's `install_id` against `<home>/install-id`). The node's
word only ever takes agents away. An agent the daemon reports as refused (`auth_failed`) is never
asked about as itself, because each such call would be another refused token request.

When an agent leaves, the daemon says why (`GET /local/departed`): `deleted` removes the agent's
runtime files on this machine (start lock, README cache, onboarding marker, run logs and audit records),
`moved` removes nothing. `crewaimeat retire <agent> --apply --forget` does the same by hand.

A **stopped** agent (the owner's Stop on the node) stays where it is: the node gives it no new work and
no wake, so the spawner keeps its park and the host keeps its thread, and the owner's Start is picked up
by the node's own push.

### Always-on agents with no crew file

An agent ordered on the node with `run_mode=resident` and no crew file here runs as a thread in the
fleet host (`run_json_agent`), read from the node every 30 seconds like the spawner's roster.
`AIMEAT_RUN_MODES=spawn,resident` is the promise to the node that a fleet host runs beside the
connector; only `scripts/start_fleet.*` sets it, and with it set the host stays up empty to take the
next agent. Each resident thread has its own stop handle: when the agent leaves this connector's
resident roster, that one loop ends after any kickoff in flight finishes.

### Fleet host (one process, memory-light)

The host shares one CrewAI import across resident agent threads, so resident agents do not each pay
for their own import. `start_host.ps1` (or `uv run python -m crewaimeat.fleet_host`) runs
just that host, with subset and preview options. It does not launch spawn-mode workers; use
`start_fleet.ps1` for those too. Memory use depends on the active agents and their workloads.

```powershell
./scripts/start_host.ps1                       # every registered crew, one process
./scripts/start_host.ps1 -Agents joker,image-maker   # just these
./scripts/start_host.ps1 -List                 # show what would run, then exit
```

`start_fleet` starts the host alongside the spawner. The node's `run_mode=spawn` agents are excluded
from the host so one runtime owns each agent. The whole-fleet host also leaves out every crew whose
agent is not registered on this computer (no credential in the connector home, `.aimeat/tokens/` and
`.aimeat/keys/`) and names them in one line, so a fresh clone runs only the agents you registered. It
looks again every 30 seconds: an agent you register and approve while the fleet runs starts by itself,
with no restart. `-Agents` (`--agents`) starts the crews it names whether they are registered or not.
Ctrl+C stops resident host
threads, while detached services and spawn workers can remain. Use `terminate_fleet.ps1` to stop
the whole checkout's fleet.
The TUI identifies host threads with `host` in the wd/dae column.

**Two fleets at once (e.g. dev + prod).** Run a second checkout (a `git clone`) against a different node: each clone has its own `AIMEAT_HOME`, serve daemon, logs and locks, so process detection (the TUI, `terminate_fleet`) is scoped per-checkout and the two never collide. Mass-register the second node's agents with `uv run python scripts/register_fleet.py --owner <owner> --url http://localhost:40050`, then `start_host` there.

## Fleet TUI (crewaimeat-tui)

A lazydocker-style terminal UI to watch and drive the whole fleet from one screen — the one status view for Windows, macOS and Linux (it replaced the read-only `view_fleet` scripts, which predated the fleet host and the spawner). It runs as a full-screen app, so it works the same in PowerShell and bash.

```powershell
uv sync --extra tui      # one-time: installs textual
uv run crewaimeat-tui
```

What you see:
- **Status bar** — the serve daemon (pid:port), watchdog/lock counts, running vs stale, any DUPLICATE/zombie warnings, and — when the fleet runs via the [host](#fleet-host-one-process-memory-light) — `host pid N (K threaded)`. Plus a **versions line**: the installed `aimeat-crewai` (PyPI) and `aimeat` CLI (npm) versions, flagged when a newer one is available.
- **Agent table** — every crew with a color-coded status: `running` · `down` · `orphan` (no watchdog) · `DUPLICATE` · `zombie` (running, no crew file) · **`stale-heartbeat`** (locally up but the node hasn't heard from it — the "connector up, daemon not polling" case) · **`parked`** (the spawner holds it and starts a worker on the next wake: the normal resting state of a spawn-mode agent) · `running N` (N spawn workers) · `attached (no runtime)` (on the tunnel, but nothing on this machine would pick up its work) · `down (stale lock)`. A host-threaded agent reads `running` with `host` in the wd/dae column.
- **Detail tabs** for the selected agent — **Overview** (status + the crew's README), **Test** (fire a real task at the running agent and watch its deliverable), **Config** (LLM profile + provider→model chain + any pinned override + offers, contract schemas, capabilities, and the workflows the agent is a step in), **Logs** (watchdog log tail). Switch with `o` / `t` / `c` / `l`.

Startup shows a short ASCII **AIMEAT / AGENCY** reveal. Enter, Esc or Space skips it; `q` quits even during the intro or loading. Use `uv run crewaimeat-tui --no-intro` to open the monitor directly.

The top-right **status light** pulses red when a runtime problem or a failed check needs attention. Click it or press `h` for a live status page with affected agents and recovery instructions. Updates alone show a steady amber notice; pending checks stay visibly pending. Parked spawn agents are healthy. The page uses the existing background reads, and its instructions never execute actions automatically. Press `r` to refresh and Esc to return.

Refresh is two-tier and off the UI thread: local state (~2 s, no network) and a cached node poll (~13 s, one read-only `agents_list`). Local state appears without waiting for the node. Agent details (including the owner's model choice on the node) and version checks also load in the background, so navigation and Quit stay responsive. Repeated refreshes share the pending read instead of starting more calls. `g` requests a node refresh.

Actions (each behind a y/n confirm, run off the UI thread):

| Key | Action |
|---|---|
| `x` / `r` | End the **selected crew's** running worker (`r` says that the next wake starts a fresh one) |
| `s` | Says how the selected crew comes online: the spawner starts it when it is woken |
| `a` | Re-auth the selected crew |
| `m` | Pick a model for the selected crew (from `llm_providers.json`); its next worker uses it |
| `S` / `X` / `R` | Start / stop / restart the **whole fleet** |
| `d` | Reap stray serve daemons (enforce exactly one) |
| `f` | Switch the screen between English and Finnish |
| `j` / `k`, ↑/↓ | Navigate · `q` quit |

Actions are safety-routed: stopping a crew matches its own processes only and never touches the serve daemon; fleet stop uses `terminate_fleet`; reap uses the single-instance `ensure_single_serve`.

## aimeat-agency: the desktop app

[`aimeat-agency/`](aimeat-agency/) is a Windows app for **non-developers**: describe an agent in your own words, approve it in AIMEAT, and watch it run on your computer, with no terminal and no JSON.

- **The computer is connected first**, with one approval in the browser. After that every agent you approve for it arrives by itself, wherever it was made.
- **The model's key** is the one you keep in AIMEAT, or one the app gets by signing in at OpenRouter. On this computer it is stored encrypted for your own Windows account.
- **Everything slow says what it is doing**, and every red row on the Health page names its fix.
- **Help sits beside the page**, in English and Finnish, and the look switches between light and dark.
- **It keeps itself new**: the open app tells of a new version, and the AIMEAT connector it carries follows npm.

It is a thin Tauri shell over a local Python cockpit, `crewaimeat.aimeatagency` (FastAPI). An agent's definition lives on the node (`crews.registry.<agent>`); the app runs the agents with one serve daemon and one spawner, so an idle agent costs nothing. The installer ships its own portable Node and the AIMEAT connector, and every process uses those, never the machine's.

To install it, with what to press when Windows warns: [in English](aimeat-agency/README.md#install-the-app), [suomeksi](aimeat-agency/README.md#asenna-sovellus).

Developers can skip the shell and run the cockpit directly:

```powershell
uv run --extra agency python -m crewaimeat.aimeatagency    # then open the printed http://127.0.0.1:8753/?boot=<token>
```

See [aimeat-agency/README.md](aimeat-agency/README.md) for the shell, first-run provisioning, and build instructions.
