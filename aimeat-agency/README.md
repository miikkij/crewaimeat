# aimeat-agency — the desktop app

A downloadable desktop app for people who **describe agents instead of coding them**: describe an agent
in your own words, approve it in AIMEAT, and watch it run on your computer. No terminal and no JSON.
Current version **2.3.1**.

It is a **thin Tauri shell over a local Python cockpit**, `crewaimeat.aimeatagency` (FastAPI). The agent's
definition lives on the AIMEAT node (`crews.registry.<agent>`); the app does only what needs the
person's own machine: it connects the computer to one or more AIMEAT instances, runs the agents that
arrive there, keeps an OpenRouter key if the person uses one, and shows whether everything is healthy. (Contrast aimeat-desktop, which runs a full local
*node*; this app does not.)

```
┌────────────────────────── Tauri shell (Rust) ──────────────────────────┐
│  • first run / new version: copies the bundled source, runs uv sync      │
│  • spawns the cockpit with a per-launch token, port 8753, AIMEAT_HOME    │
│    pinned, and the bundled Node + connector                              │
│    (without a window; what it writes goes to a log file)                 │
│  • opens a webview window at the cockpit; "Shut down" stops everything   │
└────────────────────────────────────────────────────────────────────────┘
         │ http (127.0.0.1, token-gated)
┌────────▼──────────── cockpit  (crewaimeat.aimeatagency, FastAPI) ────────────┐
│  this computer · model · agents (make, try, edit, schedule, costs) · health  │
└────────────────────────────────────────────────────────────────────────┘
         │ runs
   one serve daemon + one spawner (agents cost nothing while they wait)
         │
   one or more AIMEAT instances (aimeat.io or your own)
```

## What it does

- **This computer first.** One approval in the browser gives the computer a connection of its own
  (`agency-<computer>-<four characters>`, `computer.py`), and AIMEAT lists the computer at once. That
  connection does no work: it is what AIMEAT hands the keys of approved agents to, and what the app reads
  and proposes with. Its key lasts 90 days; Health offers a new sign-in two weeks before the end.
- **The connection keeps itself open.** One thread owns it from the app's start to its end (`link.py`): it
  waits for a slow start, tries a failed one again by itself, opens a broken one again, and the line under
  the header says where it stands. Until it is open the app asks AIMEAT nothing and calls nothing a fault.
- **It works in the background.** The app's own process (`python -m crewaimeat.aimeatagency`) has no window.
  Closing the app's window leaves it running, with an icon beside the clock; "Shut down" (in the app and in
  the icon's menu) ends everything. Neither program outlives the other (`shell.py`): when the shell is gone the
  cockpit closes the agents and itself, and when the cockpit falls the shell closes what it left and says so.
  What the process writes goes to `.agency2/logs/app.log` (512 KB and one older file, keys taken out,
  `applog.py`); "Open the log" on the Health page shows it.
- **It starts with the computer.** One entry of the person's own in Windows (HKCU Run, no administrator), which
  starts the app into the tray. A new installation has it on, an installation that updates is asked once, and
  the switch is on the This computer page (`winstart.py`). A second start brings the running app forward.
- **Help and the look.** Help opens beside the page (`HELP` in `static/index.html`, one text per thing, both
  languages), and a "?" beside a heading opens its entry. A new word on a page gets an entry there. The switch
  in the header changes between light and dark; until it is used, the app looks as the computer does.
- **Agents arrive.** An agent approved for this computer comes to it without a restart, wherever it was
  made: here, in AIMEAT's own pages, or by the person's AI. The list on the page is AIMEAT's list.
- **The model.** After the sign-in the app asks AIMEAT whether the person has a key there. If not, they add
  one there, or sign in at OpenRouter and the key comes to this computer by itself. The Model page shows
  who pays and which model runs. Who pays never changes without the person (`modelkey.py`). A person who
  has not chosen a model gets the app's default, `deepseek/deepseek-v4.1-flash`.
- **Create.** You describe the agent; the model writes a crew definition, which is validated (errors
  are fed back and the best attempt is kept). You can try it once locally, in a child process. Then it is
  proposed to AIMEAT, you approve it in the browser, and it is ready in seconds.
- **What is happening is always on the page.** Everything slow is a job with named steps, a running time
  and a cancel button (`jobs.py`).
- **Edit.** Describe the change, try it, and publish it through the node's route; the agent's own
  runtime validates it. An agent made on the node's own pages can be run here and given its first
  definition.
- **Instances.** One serve daemon carries agents on several AIMEAT instances.
- **Run.** One spawner instead of a process per agent: an idle agent costs nothing, and each wake
  starts one worker.
- **Schedules** ("every weekday at 8:00, do this"), kept on the node's clock.
- **Costs.** What each agent spent, from the node's ledger.
- **Health.** The engine, the OpenRouter key and its balance, each instance (including a missing live
  tunnel) and, per agent, its key, permissions, mode, whether it runs and its definition. Every red
  row names its fix, and a failure shows one sentence with a reference; the whole cause is one click
  away.
- **Its own engine, kept new.** The installer ships a portable Node and the AIMEAT connector (npm latest at
  build time), and every process uses those, never the machine's. The connector then follows npm by itself
  (`connector_update.py`): fetched beside the old one into `%LOCALAPPDATA%\aimeat-agency\engine`, tried,
  taken into use when no agent is working, and taken back if the computer does not come online with it.
- **Its own environment.** OpenRouter only. A stray `.env` that a library loads is taken back out, so
  a developer checkout's keys never reach the app.
- **The OpenRouter key is encrypted on disk** (`keystore.py`, Windows DPAPI): only the same Windows user on
  the same computer can open `.agency2/openrouter.sealed`. A key an older version left in `.env` is moved
  there at the first start and its line is removed. After going back to 2.2.2 or older the key has to be
  given again. A dev run never touches the checkout's `.env`.
- **From 0.8.x.** A one-time notice lists the old brains and prefills "make again" with the person's
  own words; the old `brains.db` is only read. The 0.8.x cockpit (`crewaimeat.agency`) was removed from the
  package on 2026-12-12, and the cockpit package was renamed `crewaimeat.aimeatagency` (was `agency2`).

## Run / build

**Dev (fastest loop):** run the cockpit directly and open it in a browser, no Tauri needed:

```powershell
# from the crewaimeat repo root
uv run --extra agency python -m crewaimeat.aimeatagency
# open the printed http://127.0.0.1:8753/?boot=<token>
```

`AIMEAT_AGENCY_PORT` picks another port. Started without the shell, the cockpit makes its own token
and prints it in the address.

**The app (Tauri shell):**

```powershell
cd aimeat-agency
pnpm install
pnpm tauri dev       # spawns the cockpit + opens the window
pnpm tauri build     # NSIS/MSI installer under src-tauri/target/release/bundle/
```

The shell builds with the MSVC toolchain; CI builds it on Windows.

## First-run provisioning (self-contained: no git, no dev setup)

The installer **bundles** the crewaimeat source snapshot, the `uv` binary, a portable Node and the
AIMEAT connector (staged in CI; Node is SHA256-checked). On the first launch, and after each new
version, `src-tauri/src/main.rs`:

1. removes the app's own package of the earlier version and copies the bundled source to `%LOCALAPPDATA%\aimeat-agency\runtime` (keeping its `.aimeat` and
   `.venv`),
2. runs `uv sync --extra agency` with the bundled `uv` (uv fetches Python and the dependencies, so that
   run needs the internet),
3. spawns the cockpit from that checkout's virtual environment (`python -m crewaimeat.aimeatagency`) and
   points the window at it.

The splash says which step is running and for how long, and an update shows its download in percent.

A new version of the app is offered on the splash and, while the app is open, in a line under its header
(`app_update.py` asks the updater's own address at the start and every three hours). "Update now" closes the
agents and leaves with exit code 75; the shell opens itself again with `AIMEAT_AGENCY_UPDATE_NOW` and updates
from the splash, before anything holds a file. An installation file older than the installed version says so
and ends (`src-tauri/windows/hooks.nsh`).

## Version and release

The version lives in five places: `package.json`, `src-tauri/tauri.conf.json`, `src-tauri/Cargo.toml`,
`src-tauri/Cargo.lock` and the cockpit's `VERSION`. A test holds them together, and the release tag
must match `tauri.conf.json`. How a release is prepared, and the check that nothing in it is old:
[skills/crewaimeat-release](../skills/crewaimeat-release/SKILL.md). `.github/workflows/release-agency.yml` builds the installer; only a
release tag signs and publishes it.

## Installer verification

Relevant pull requests and manual workflow runs build unsigned Windows bundles and run
`scripts/smoke_agency_installer.ps1`. It installs NSIS, runs the installed `aimeat-agency.exe --self-check`
(set up as on a first start, then start the connection program once in a home of its own) and verifies the
packaged backend in a temporary home. A person whose app does not connect can run the same check; its answer
is in `%LOCALAPPDATA%\aimeat-agency\runtime\crewaimeat\.agency2\self-check.json`. Tag releases run
the same gate before publication. WebView interaction and updater UI still require manual checks.
See [verification](../docs/testing.md).
