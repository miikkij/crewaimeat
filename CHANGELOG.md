# Changelog

Notable changes to crewaimeat. Format loosely follows [Keep a Changelog](https://keepachangelog.com/).
Dates are the working dates. A change reaches a running fleet only on its next restart, because the
daemons import the modules at start. `git log` has the measurement behind each entry.

## [0.11.0] — 2026-12-30 — one command makes an agent, a run has a limit, and a fetch stays off your home network

In short:

- **New agents take one command.** `crewaimeat add <name>` counts the permissions, asks for one approval, and the
  running fleet takes the agent on.
- **The owner can cap a run**, in tokens, model calls or calls of one tool.
- **An agent's fetch does not reach the home network**, and a computer's owner can switch tools off.
- **Runs start faster and only for real work.**
- **Lists are whole.** Workspaces are read to the last page, and a blocked search says that it was blocked.

**After updating:** `uv sync`, and `uv run playwright install chromium` once on a computer that uses the browser
tool. A running fleet takes the change at its next start.

### Added
- **`crewaimeat add <name>` makes a crew file's agent** (2026-12-22), with one approval and no restart. It counts
  the permissions from the crew file's `TOOLS`, proposes the agent through one that is already connected on this
  computer, prints the address where the owner approves it and waits until the connector has taken it on. A crew
  file that names no `TOOLS` is refused with what to write, and a permission the proposer does not hold is named.
- **A definition can cap one run: `run_budget`** (2026-12-20, the owner's approval). `{"tokens": N,
  "model_calls": M}` stops the run before the next model call once it is at the cap. The finished tasks' answers
  are published, and the task ends failed with `RUN_BUDGET_REACHED` and the numbers. There is no default.
  Measured why: two agents had used 0.1 to 2 million tokens a run without anyone seeing it.
- **`crewaimeat scopes` says which permissions an agent needs, and why** (2026-12-20). One module
  (`agent_scopes`) answers it for registration, `crew.menu`, the concierge's proposals and crew-forge, which each
  kept a list of their own.
- **A new agent takes the node's capability test at its first start** (2026-12-13, node 4.6.0): the node grades
  eight things it does for real and shows the owner a capability map. Once per agent, never at a restart.
- **`crewaimeat health`** (2026-12-21) says from files alone, in about 120 ms, whether a home can run its agents:
  a container's health check. `doctor --runtime` checks an image.
- **The node is told which crewaimeat commit runs an agent** (2026-12-21), and the sha256 of its crew file.
- **`read_workspace` finds a record by what is in it** (2026-12-22): `find` opens every record and answers those
  that hold all the words, and the tool says when a list it shows is cut.
- **A blocked web search is asked once from Yahoo** (2026-12-22), and the answer says when its results came from
  there.
- **postman mails its owner through the node when no SMTP is set** (2026-12-21). With SMTP set it works as before,
  and a half-filled SMTP configuration fails by name.
- **The morning report reads two data products** (2026-12-23): the travel warnings that changed, and what the
  competitor watch saved since the last report.
- **SIGTERM stops the spawner in order** (2026-12-29). A container is stopped with SIGTERM, and that ended the
  spawner on the spot with its workers left behind; only Ctrl+C stopped it in order. Now both do the same: no
  new worker, the running ones get `SPAWN_STOP_GRACE_S` seconds to finish (10, as before), what is left is
  ended, exit 0. The status file says `stopping: true` meanwhile. A wake that comes after the stop, or was
  held during a run, starts nothing: the work stays on the node and the next start takes it.
- **The health check knows a rented computer** (2026-12-29). A computer that is connected to its owner's
  account and has no agent yet holds only the connector anchor. `python -m crewaimeat.health --not-sold` said
  "idle" for it even when the connector or the spawner was down; now both must run there. A sold place without
  an agent stays unhealthy. On Linux a connector that ended and was not reaped (state Z) no longer counts as
  alive.
- **The owner of a computer can switch tools and crew files off** (2026-12-29). `CREW_TOOLS_DENY` names tools
  of the definition menu: a definition with one of them is refused at the check with the reason, and the menu,
  the concierge's proposals and the features the computer reports leave it out. `CREW_DEFINITIONS_ONLY=true`
  runs only crews that are defined on the node: the spawner, its workers and the fleet host start no crew file
  of the disk, and the task of an agent that has only such a file fails with that reason. Both are empty by
  default, and then nothing changes.
- **A run that the computer ended says why** (2026-12-29). The run's audit record has `end_code`
  (`RUN_TIME_LIMIT`, `RUN_OUT_OF_MEMORY`, `RUN_DISK_FULL`) and `end_reason`, one sentence that says what to do.
  A full disk now also stands on the task the worker fails, in place of "No space left on device", and the
  worker exits 4. The spawner never closed the task of a run it ended, and still does not by default; with
  `SPAWN_FAIL_ENDED_TASKS=true` it fails the tasks that run had started, after the last re-run. A full disk no
  longer ends the spawner itself. Memory is recognised on Linux only (SIGKILL and the cgroup's `oom_kill`).
- **The rest of the connector home can have a limit too** (2026-12-29). The spawner's daily cleanup removes the
  run statistics and the maps in `media/` that are older than `SPAWN_STATS_RETENTION_DAYS` and
  `SPAWN_MEDIA_RETENTION_DAYS`; both are 0 by default, and then nothing is removed. On Linux and macOS a
  `serve.log` over 100 MB (`SERVE_LOG_MAX_MB`, looked at every hour, 0 = no limit) is copied to `serve.log.1`
  and emptied; on Windows it cannot be emptied while the connector writes to it, so the cleanup only says that
  it is too large. The agents' memory (`local_memory.db`, `brains.db`, `crew_memory/`) is never touched.
- **The concierge's fetches stay on the public internet too** (2026-12-29). The concierge checked an address
  once and then followed redirects unchecked, and a picture from a search was fetched with no check. Both now
  use `public_net.py`.
- **The web tester's browser on a rented computer opens public addresses only** (2026-12-29). With
  `CREW_DEFINITIONS_ONLY=true` every request of the browser is checked, redirects and the parts of a page
  included, and `BROWSER_ALLOWED_DOMAINS` cannot name an exception. Without the setting the browser opens
  `localhost` and the home network as before. The address where a cloud machine serves its own credentials
  (169.254.169.254 and its IPv6 forms) is refused on every computer.
- **The serve watchdog uses 22 MB, not 208** (2026-12-29, measured on Windows). It held crewai in memory all
  day to look at one process every 20 seconds. It now asks the daemon itself, and the package runs in a child
  that ends, only when there is a daemon to start or a duplicate to stop.
- **An agent's fetch does not reach devices in the home network** (2026-12-29). `file_fetch` checked its
  address; the article reader, its browser and the stream recorder did not. One module (`public_net.py`) now
  checks the address, every redirect and every request of the page, and connects to the address it checked.
  `FILE_FETCH_ALLOW_HOSTS` still names the owner's exceptions, and `STREAM_RECORD_ALLOW_HOSTS` those of the
  stream recorder.
- **A late morning report still goes out the same day** (2026-12-24). postman sent it only from 07:00 to
  07:30, so when the fleet was started later the day had no report and its 07:00 task was closed as done.
  It is now sent once at postman's first run of the day after 07:00, and the task's answer says what became
  of the report. A late report is not sent when today's record cannot be read.
- **The Sanomat writers name no victim, minor, private person or suspect** (2026-12-23). The article prompt
  and the editorial skill (1.1.0) say the rule, and `naming_rule.clear_names` checks every article and the
  editorial before it is published. A text that names one is rewritten without the name and checked again;
  a text that still names one, or that the check could not read, is not published, and the step is marked
  failed. A holder of public office or a public figure is named when the story is about their public role.
  Pieces already published are not touched.
- **The news quiz leaves out violent and sexual crimes, and the corrections index names no sender**
  (2026-12-23). An article that tells of such a crime no longer reaches the quiz prompt, the prompt says the
  rule, and a question that still breaks it is dropped. At their next start the two agents clean the quizzes
  of the last seven days and the corrections index they have already published.
- **A CRM that keeps its records as rows is read and written as rows** (2026-12-23). Sales Pipeline moved
  the owner's CRM into row spaces on 2026-11-26, and six agents went on with the old copy that nobody
  opens. `read_workspace` now lists, opens and searches rows, `write_workspace_record` changes a row
  without losing the fields it does not name, and the old copy is refused with the name of the new space.
  cadence-followup and kauppa-crm follow the CRM; kauppa-crm needs the permission `ext:invoke` to hand a
  sale to Sales Pipeline. A CRM that has not moved works as before.
- **A definition can cap how many times a run calls a tool: `tool_limits`** (2026-12-22, the owner's
  approval; spec doc-mxjmoayizfx0 section 12). `"tool_limits": {"web": 5}` counts every call of that tool id
  in the run, whichever agent makes it. At the limit the tool does not run, the agent finishes with what it
  has, and the run is not failed. The result says under itself how many calls were made and how many were
  left out, a message's reply says the same, and the owner gets one notification, without email. A node
  that says it sends the notification itself (`tool_limit_notice` in `node_features`, aimeat-protocol
  3dc0d6c233) sends it once for each published revision, and the agent needs no permission for it: the run's
  statistics carry `tool_limits_notice` with the revision, and the runtime sends nothing. With an older
  node, or a definition without a revision, the runtime sends it once for a definition, when the agent holds
  `notifications:send`. The run's statistics carry `tool_limits`. The runtime announces the feature
  `tool_limits`, and the Crew tab of a node from that commit on has a field for it. A definition without
  the field runs as before.
- **An agent follows its definition's revision when the same document is published again** (2026-12-22).
  The node gives every publish a new number, and a running agent kept the old one until the document
  changed, so the Crew tab showed an older revision as loaded.
- **The connector anchor is known here, and reads the roster first** (2026-12-21, recommendation 09).
  An anchor (`aimeat connect anchor`, aimeat-protocol 2026-12-21) holds the computer's connection,
  takes on the agents the owner approves and reads the owner's agent list, and does no work. Its
  per-agent config and its serve.json row say `anchor: true` (`crewaimeat._home.anchor_names`). The
  spawner asks the node as the owner's anchor first, so a roster read no longer depends on an agent
  holding `agent:read` or on the anchor sorting among the first three. Doctor lists it beside the
  served agents and never calls it a ghost; `retire` refuses it, with or without `--forget`, because
  the node leaves an anchor out of every agent list and "not listed" is no proof it is gone;
  `node_still_lists` answers "could not say" for it; `health` does not count it as an agent. Measured
  on a local node with the anchor last in serve.json behind three spawn agents without `agent:read`:
  one roster call, as the anchor, 200. A home without an anchor reads exactly as before.
- **A market scan reports each round to a watch** (2026-12-19, owner 2026-12-12: the result of a run
  belongs where the work is followed, not only in a mail). A `market-scan-request` that names one,
  `watch_report: {"tool": "<the app tool's sku>", "watch": "<watch id>"}`, gets one `watch_report` per
  scan, called in code through the owner's own app tool: green when the analysis was published, amber
  when it was published but the analyst gave no verdict on the sources, red when nothing was. The
  reading says what the scan read and what came of it, within the 500 characters the tool takes. A
  report the node refuses does not undo the scan; it is said in the log and kept in the request's
  `report_error`. The agent needs `exchange:invoke` and `ext:invoke`, and a call refused for a missing
  one fails the run's task at its close. Not `exchange:write`: it is on the node's task start floor
  and makes every task of the agent wait for the owner.

### Changed
- **A run takes less time and fewer calls around the work itself** (2026-12-20 and 21, measured on a local node).
  A worker's start writes identity, offers and README only when they changed (14 node calls before the first task
  line became 8), a run answered in code loads neither the liaison nor a model (first task line 9.7 s, then
  5.5 s, then 2.8 s), and a worker ends when its task is done instead of 30 s later.
- **A wake starts a worker only when there is work for it** (2026-12-20). The spawner reads what woke the agent
  (connector 4.8.0 and newer) and starts a worker only for a kind the agent listens for; for an agent that only
  takes tasks it asks first whether one is open. Two agents had been started 370 times each in two weeks for
  nothing.
- **A contract agent subscribes and looks for work only where its contract lives** (2026-12-21), not in every
  workspace of its owner: a start took up to eight minutes in the largest account.
- **A run lists the owner's workspaces once, side by side** (2026-12-22): about 2 s in place of 9 to 10 s before
  every read by name.
- **Run logs are kept 60 days and audit records 180** (2026-12-21, the owner's numbers). The spawner removes older
  ones at its start and once a day; `SPAWN_LOG_RETENTION_DAYS` and `SPAWN_AUDIT_RETENTION_DAYS` change it, 0 keeps
  all.
- **A task an agent turns down ends as declined** (2026-12-21), in the node's own state with the reason, and no
  longer counts as the agent's failure.
- **The packages at their newest** (2026-12-30): crewai 1.15.56, litellm 1.116.0, fastapi 0.170.6, sse-starlette
  5.0.1, numpy 2.6.0, boto3 1.45.10 and the rest of the lock. crewai no longer brings appdirs, aiofiles, aiosqlite
  or five OpenTelemetry export packages; nothing here imports them. The requests that reach the model are the same
  as on 1.15.54 (native and litellm client, with and without a tool, against a local fake endpoint).
  aimeat-crewai's floor is 0.45.3 and the connector pin is `aimeat@4.9.0`, npm latest.
- **The documents say what is true today** (2026-12-30): README, ARCHITECTURE, SCAFFOLD_CANON, the two assistant
  prompts and the security pages were read against the code. They had described the closing task of the liaison,
  the watchdog per crew, a host that exits when it has nothing to run, the v4.0 protocol documents and version 2.0
  of the desktop app.
- **Python packages brought up to date, crewai 1.15.54** (2026-12-22): crewai 1.15.50 -> 1.15.54,
  litellm 1.114.2, pydantic 2.14.4, python-dateutil 4.0.0, playwright 1.66.1, pypdf 7.4.2, fastapi
  0.168.4 and the rest of the lock. crewai no longer installs pdfplumber, openpyxl or instructor, and
  Pillow came in through pdfplumber, so `map_snapshot` would have lost it: Pillow is now a declared
  dependency with a test that draws a map. crewai and litellm lifted their caps on uv and filelock, so
  the two `override-dependencies` are plain `constraint-dependencies` now, with the same security
  floors. The requests that reach the model are the same as on 1.15.50 on the providers chain and on
  the single OpenRouter model (compared against a local fake endpoint); only the native client
  (`USE_XAI`) now sends crewai's `\nObservation:` stop word. **A computer that uses the browser tool
  needs the Chromium of playwright 1.66: `uv run playwright install chromium` once.**
- **A release has a skill and a check** (2026-12-22): `skills/crewaimeat-release`. Its script compares
  every shipped part with its newest release in five seconds: the connector, the Python lock, the Rust
  crates, Tauri, the installer's Node, the GitHub actions, the version places, CI and the open advisories.
- **`llm_providers.example.json` names the models of 2026-12-10** (2026-12-19): `news` is headed by
  `deepseek/deepseek-v4.1-flash`, `content`, `coding`, `content-free` and `image` by
  `qwen/qwen4-35b-a3b`, and each profile keeps the head it had as its first fallback. The example had
  stayed on the September heads after the owner's choice.

### Fixed
- **The package can be built and installed** (2026-12-30). pyproject added the desktop cockpit's page to the wheel a
  second time, and hatchling refuses that, so `uv build` and a plain `pip install` of the repository failed. Only
  an editable install (`uv sync`) worked.
- **Every page of a workspace is read** (2026-12-22). The node answers a workspace 50 entries at a time, and the
  readers here took the first page for the whole: one agent saw 50 of 266 contacts and none of 21 published tasks
  for four weeks, with no error. A list that is not whole is now an answer of its own, and a draft that is
  already there is left alone.
- **A blocked web search is not "no results found"** (2026-12-22). When the engines behind SearXNG refuse a search
  the answer starts with `BLOCKED` and names them. 23 of 27 searches of one run had been told there was nothing.
  Unrelated pages from Bing are left out.
- **The agent a waiting coordinator waits for gets a slot** (2026-12-22). With one worker allowed, the coordinator
  held the only place and its helper waited behind it until the wait ran out. One slot is now lent, to that agent
  only.
- **The fleet host asks again for a roster it could not read** (2026-12-23), for up to two minutes. A 502 at the
  first read had put every spawn-mode agent in a host thread until the next restart.
- **The fleet host starts only the crews registered on this computer** (2026-12-20), so a fresh clone does not wait
  for the approval of forty agents nobody asked for.
- **A new node-defined agent waits for its definition** (2026-12-20): it answers Validate, so its first definition
  can be published, and a publish wakes it.
- **Two editions finished at once both stay on the front page** (2026-12-21): the index is updated under the node's
  version lock (`memory_update`).
- **`workflow-inspector` names a write the node refused** in its result (2026-12-21); for two weeks it had been in a
  log only.
- **The quick start and `new-crew` give an agent that takes work** (2026-12-21, recommendation 08). Measured
  on a fresh local node with an empty home: the quick start's crew could not connect, because no step
  started the connector's serve daemon; it is step 4 now. `new-crew` printed a registration with no
  `--mode` and no `--scopes`, so the agent was interactive and each task waited for the owner; it now
  asks `--mode task-runner` and the same list `forge.register_agent` asks, and says how to add what the
  crew's TOOLS need. `new-crew` no longer fails on a Windows pipe after writing the file. The crew-forge
  command in the README asks the first agent's permissions too.
- **A run whose tool writes with a model names that model and counts its tokens** (2026-12-19): a crew
  on the `on_task` path was closed with no model and its statistics line said zero requests, on the
  assumption that code does no model work. The newspaper's five writers do: their tool calls
  `get_llm()` itself. Measured on the evening edition of 2026-12-16: every step of the workflow log said
  the model was not reported, and six stats lines read `llm_requests` 0. While such a run's tool works,
  `get_llm` hands each LLM it builds to the run (`run_stats.CodeCalls`); the close sends the model that
  answered the last call and the line carries the requests and tokens. A tool that calls no model
  still names none.
- **The weekly market scan reads every query, researches only competitors, and refuses an off-topic
  run** (2026-12-19, owner 2026-12-12: `aimeat-weekly` researched travel agencies and news sites). The
  sweep stopped at twelve pages and took four per search, so the first two queries filled the sample;
  every query is asked now and the pages are taken one per query in turn. The analyst listed every
  company a source mentioned and each became a company research; it now lists a company that competes
  in the segment or sells to its buyers, with its source, and one from an off-topic source is not
  queued. And the analyst says of each source whether it is on the topic: when more than half are not,
  nothing is published and the request's `error` holds the count and each query with what it brought,
  whole (it was cut at 300 characters).
- **A task closes on a connector that does not take the run's model** (2026-12-14): connector 4.4.0
  refuses `model` and `provider` on `aimeat_task_complete` (UNKNOWN_PARAMETER) instead of dropping them,
  so from 2026-12-09 16:00 to 2026-12-13 17:20, when the fleet start installed 4.7.0, every model run on
  the fleet did its work and failed at the close: 84 tasks of 16 agents. When the connector names exactly
  those fields, the completion says so in the log and completes once more without them, and the process
  leaves them out from then on. Any other refusal fails the close as before.
- **A one-tool crew takes a call of its tool written in the request** (2026-12-14): `Call scan_hn(hours=48)
  ONCE ...` and `Call draft_opportunities(limit=5) ONCE ...` went to the model, because the rule left a
  number it does not read. Where the rule gives up, the one written call with literal arguments the tool
  declares is taken; a request the rule already settles is read as before.

### The desktop app, aimeat-agency
The app has releases of its own (`agency-v*`); 2.1.0 to 2.3.1 came out between crewaimeat 0.10.1 and this version.

- **aimeat-agency keeps the OpenRouter key encrypted on disk** (2026-12-23, CodeQL #55). It was plain text in
  the app's `.env`. Windows now encrypts it for the person's own account (`aimeatagency/keystore.py`), the
  app's processes get it in their environment, and the installed app moves an older version's key at its
  first start. When the key cannot be encrypted it is not saved, and the page says so.
- **aimeat-agency 2.3.1** (2026-12-23, the owner's report that a fresh installation asked to be updated at
  once): an older installation file no longer goes over a newer version. It says which version the computer
  has and ends; Tauri's own setting only offered to remove the newer one first. And the open app tells of a
  new version by itself, at its start and every three hours, in a line with "Update now" and "Later". Until
  now only the first screen asked, so an app left running in the tray never heard of one. The button closes
  the agents, opens the app again and updates it there, before anything holds a file; when work is under way
  it asks first, and a failed update says what to do and lets the person go on with the version they have.
- **aimeat-agency 2.3.0** (2026-12-23, the owner's wishes on 2.2.2): a switch between the light and the dark
  look, and help. The look follows the computer until the person chooses, and the state colours are readable
  in both (the old green, yellow and red were under 4.5:1 on dark). Help opens beside the page, so a form
  being filled in stays as it is: first steps with what is already done, what each thing is, what to do when
  something fails, and what leaves the computer. A "?" beside a heading opens its own entry. The empty agents
  page says what an agent is and offers examples, each written and run with the default model. A trial no
  longer sends CrewAI's own telemetry, as a worker has not since 2026-12-20. The writer of new agents, here and
  in crew-forge, now has `news` in its tool menu: "today's news" was given a web search.
  The default model is `deepseek/deepseek-v4.1-flash` (the owner's choice): `qwen/qwen4-35b-a3b` wrote words
  that do not exist into four of four Finnish customer messages, and this one wrote three of three clean. It
  costs more ($0.13 in and $0.59 out per million tokens, from $0.02 and $0.15). Someone who has chosen a
  model keeps it; someone who has not moves to the new default with the update.
- **aimeat-agency 2.2.2** (2026-12-23, the owner's first start of 2.2.1): the app says where the connection
  stands and keeps at it. On a computer busy with other work the connection program needed over a minute,
  the app gave it one and gave up for good, the reason went to the black window, and the page showed "the
  connection service does not answer" and "there are no agents" from its first second. One thread now owns
  the connection (`aimeatagency/link.py`): a program that is alive is waited for up to five minutes, one that
  did not start is tried again by itself after 10 s, 30 s and so on, and one that breaks later is opened
  again. A line under the header says so on every page, with the seconds, what to expect on a busy computer,
  "Try now" and the reason; a sign-in that AIMEAT no longer accepts gets its own words and button. While it
  opens, nothing is asked, called a fault or claimed empty. Error texts are whole sentences with a next step,
  and the technical reason can be copied. The black window is explained with a warning triangle at every
  start and once in the app, and its own title and text say to leave it open. The app no longer reads the
  connector's files twice beside the real start, and closing it during a start ends that start too.
- **aimeat-agency 2.2.1** (2026-12-22, the owner's first run of 2.2.0): the installed app connects. The
  desktop shell named its own folders in a form (`\\?\C:\...`) that `cmd.exe` cannot open, so "Starting the
  connection" failed on every computer after the approval was already given; the tests had given the app
  plain paths and never saw it. The shell sends plain paths, the connector is started by Node without
  `cmd.exe`, and the installer is now tested by starting the installed program itself
  (`aimeat-agency.exe --self-check`, which anyone can run). Connecting shows the approval page's preparation
  as a step of its own, each step says what happens and how long it usually takes, the connector's files are
  read while the app still sets itself up, the spinner turns evenly, a connection that did not start says so
  in words, and "Try again" goes on from the approval already given.
- **aimeat-agency 2.2.0** (2026-12-22, after the owner's own trial of 2.1.0): the computer is connected
  to AIMEAT first, with one approval in the browser, and is listed there at once. Agents approved for it
  arrive by themselves, whether they were made in the app or anywhere else (7 s on a local node). The
  model's key is looked for in AIMEAT after the sign-in; without one the person picks AIMEAT's key page or
  gets a key from OpenRouter by signing in there, and the model in use is shown and can be changed. With a
  key on this computer the default is `qwen/qwen4-35b-a3b` (the owner's choice: an agent is written in about
  14 s instead of 37 s with `deepseek/deepseek-v4-pro`), and every new agent is told in code to give
  finished text without blanks or claims nobody gave it. Who pays never changes by itself. Every slow step
  shows what is happening, its running time and how long the model usually takes, and can be cancelled. An agent's name is corrected while it is typed. The engine
  (the AIMEAT connector and what it needs) follows npm by itself, once a day and when no agent is working,
  and a version that does not connect is taken back. Stopping and starting an agent restarts nothing. An
  agent's cost no longer shows the sum of all agents, and times are the computer's own. An update replaces
  the app's own code instead of only adding to it, and 0.8.x agent files step aside to `crews-from-0.8`.
  Tauri 2.13.1 and Node 24.24.0 in the installer.
- **aimeat-agency 2.1.0** (2026-12-19): the installer of main as it stands. Since 2.0.1 (built from
  the tree of 2026-12-07): the cockpit package is `crewaimeat.aimeatagency` and the 0.8.x cockpit is
  out of the package; a task run is closed in code and a message is answered in code; a crew can call
  a node AI function; a new agent takes the node's capability test at its first start; a stopped agent
  starts nothing; and the fixes of 2026-12-14 and 2026-12-19 listed below. An update from 2.0.1 keeps
  the person's `.aimeat` and `.venv`; the old `agency` and `agency2` folders stay in the runtime
  directory unused, because the copy adds and overwrites and removes nothing.

On `main`, and in the app's next version:

- **aimeat-agency works in the background and starts with the computer** (2026-12-29). The app has no console
  window any more; its output is in a bounded log without secrets that the Health page opens. A new
  installation starts into the tray when the person signs in to Windows, an existing one is asked once, and the
  switch is on the This computer page. A second start brings the open app forward, and when the window's program
  or the app's own process ends unexpectedly, the other closes what is left.
- **Uninstalling aimeat-agency can take the data and the keys too** (2026-12-29). With "Delete the application
  data" ticked, the uninstaller ends the app's programs, deletes the app's two data folders and opens the AIMEAT
  page where the person removes the computer. Without the box it says where the data is. An update never deletes.
- **The desktop app's install guide says why Windows warns and what to press** (2026-12-29), in English and
  Finnish, with how to check the downloaded file (`aimeat-agency/README.md`).

## [0.10.1] — 2026-12-13 — a coordinator stops waiting for a subtask that has ended

### Fixed
- **A coordinator stops waiting for a subtask the node has ended** (2026-12-13): `delegate_and_wait` and
  `collect_results` read each pending subtask's own status, which the node now lets the agent that
  ordered it read (aimeat-protocol 21110f9b1). `failed` or `declined` ends the wait at once and the
  answer names the status and the node's reason (the outcome message of the task's end event); `done`
  reads the answer once more. A subtask that ended is not cancelled. A node without the fix refuses the
  read (403), and the wait goes on as before.

## [0.10.0] — 2026-12-13 — a run closes in code, a crew calls AI functions, a stopped agent stays stopped, and the lock has no known vulnerability

### Added
- **A task run closes in code** (2026-12-12): it no longer ends with the liaison's "reply with the single
  word: done" task, one model call per run that carried the liaison's whole tool list. Complete, the
  required outcome and self-monitoring run when the kickoff returns. A run that came as an owner-chat
  message replies in its own thread with the deliverable itself, in code, cut only at the node's limit
  for one message and naming the memory key that holds all of it; an undelivered reply fails the run.
  The liaison has no task in any run any more.
- **Eleven one-tool crews answer in code** (`crewaimeat.direct`, 2026-12-12): the six Sanomat steps,
  some-listener, some-analyst, activity-reporter, cadence-followup and image-scout take their arguments
  from the workflow scope, then from the text by the prompt's own rule; what the rule cannot settle runs
  the agent as before.
- **Every run is measured** (`crewaimeat.run_stats`, 2026-12-12): one line per run under
  `<AIMEAT_HOME>/stats/` (path, model calls, tokens, time, outcome) and the agent's rollup in
  `agents.<agent>.statistics.custom.runs`; `crewaimeat stats` prints the split. A multi-provider model
  now reports its endpoints' usage, so run token counts are no longer zero.
- **A crew calls a node AI function** (2026-12-12): the definition tool id `function:aifn:<owner>/<name>`
  is ONE tool for ONE function the owner approves, called once (paid model work is not repeated), with
  three endings: the result, `THE FUNCTION SAID NO.`, or nothing ran. It needs `work:request` and
  `ai:use`, which a proposal asks for; `direct.function()` serves a crew whose whole job is one call, and
  the run counts function calls and their time. The runtime announces the feature `ai_functions`.
- **`required_outcome` in a crew definition** (2026-11-02): `{memory_prefix, namespace, none_when}`
  names what a run must write. The agent's own records under the prefix are read before the crew is
  built and again at the close; a run that changed none of them is FAILED unless its answer is exactly
  `none_when`. The first case: an agent ended done three times with nothing written, because the model
  narrated the write. With `"write_answer": "public"` or `"owner"` the last task answers with a
  `[{key, value}]` list and code writes it, each value held to the definition's `value_schema`; a list
  wrong in any way stores nothing. `crew.menu` names the features `required_outcome` and
  `required_outcome_write`.
- **Tool id `notify`** (2026-10-31): the agent's result to its own owner, in the bell and by email
  (`aimeat_notify`, at most 10 a day per sender, never anyone else). The answer says what happened to
  the mail (sent, no_address, mail_off, limit, failed, muted).
- **A completed task names its model** (aimeat-crewai 0.42.0, 2026-12-09): the completion sends the
  model that answered the deliverable's last call, so a workflow run's log names it and a workspace
  that requires it does not fail the step with `AGENT_MODEL_REQUIRED`.
- **CI runs the live suites** (2026-11-01): a `live` job checks out aimeat-protocol's main and runs
  `tests/*_live.py` against a real node on SQLite. The quality job installs Chromium and ffmpeg so the
  browser and media tests run, a skip that `tests/skip-allowlist.json` does not name fails the run
  (`CREWAIMEAT_SKIP_LOCK`), and every failure is a line in `logs/test-failures.jsonl`, uploaded as an
  artifact. Before this, a green run skipped 76 tests.

### Fixed
- **The spawner starts nothing for an agent the owner has stopped** (2026-12-13): a wake that arrives,
  a wake held behind a running worker, a killed run's re-run and a place in the worker queue are all
  dropped once the node marks the agent stopped. On an organisation node a wake queued before the stop
  ran fifteen minutes after it.
- **A killed run gets one re-run, whatever woke the agent meanwhile** (2026-12-13): the second kill kept
  the `dirty` a wake had set during the re-run, so the runs went on.
- **A coordinator gives a subtask once** (2026-12-13). Its waits end before its run limit (the spawner
  now tells the worker when its run ends, `AIMEAT_SPAWN_RUN_DEADLINE`); a wait that runs out cancels its
  subtask; a run of the same task again waits for the subtask already given under the same publish key,
  or reads its answer, and never gives a new one; and it stops giving and waiting once the node has ended
  its own task (a goal that expired, stopped or is done). Before this, one status-report task was given
  76 times, 22 of them after the goal had expired.
- **A run counts the refusals it met itself** (2026-11-02), not only the node's refusal list, so a task
  no longer ends done over a real 403.
- **A new agent asks for the node's eight default permissions**, `agent:read` among them (2026-11-01).
  The list still had the four words of the node before 4.0.0, and a request replaces the node's default.
  A start now reads its own tags off its public profile, which needs no permission.
- **A crew starts without the package's optional tools the connector does not offer** (2026-10-31):
  from one fleet restart every crew stopped at start on two tools connector 4.1.2 did not serve.
- **`crewaimeat connector --install` installs a connector that is missing** instead of reporting
  "installed UNKNOWN" and exiting 0 (2026-10-31).
- **`crew.validate` refuses a capabilities field that is not a list** (2026-10-30); a string there passed
  validation and then stopped every spawn before its first model call.
- **A contract agent does not serve an archived workspace** (2026-11-06).
- **A DM the agent may not read starts no crew run** (aimeat-crewai 0.41.0, 2026-11-09).
- **A waiting task is planned once**, not at every worker start (aimeat-crewai 0.41.2, 2026-12-03).
- **The serve watchdog starts no daemon on a place with no agent**, and backs off a start that keeps
  failing: 20 s, doubling to 5 minutes (2026-11-14).
- **A serve.json that names somebody else's process no longer blocks the daemon** (2026-12-04):
  `serve_guard` reads the recorded pid's command line before trusting it.
- **A Finnish web search answers** instead of failing for ten minutes (2026-12-01): a bare language maps
  to DuckDuckGo's region (`fi` → `fi-fi`).
- **`stream_record` ends a live capture on the clock**, so ffmpeg 9.1 records it (2026-12-03).
- **`workflow-inspector` pays for no re-write of a run that never started**, and re-runs an edition at
  most once (2026-10-29).
- **The Morning Brief agent face keeps the app's new name** (2026-12-03): the morning pass rewrote it
  as "Aamukatsaus".
- **The TUI drops a fleet read that finishes after the app closed** instead of failing on the way out
  (2026-11-01).
- **The agency installer carries the connector again** (2026-12-05): since aimeat 4.2.0 its tree passed
  the Windows path limit in CI.

### Security and dependencies
- **The lock has no known vulnerability** (pip-audit, 2026-12-05). crewai 1.15.50 no longer installs
  chromadb (an optional extra since 1.15.42), which removes its four advisories with no fixed version;
  filelock 4.3.3 closes 30 Dependabot alerts.
- **Python 3.11.5 is the floor** (`requires-python >=3.11.5,<3.14`, 2026-11-14): soupsieve 4.x needs it,
  and with 3.11.0 allowed the lock kept the vulnerable soupsieve 2.10 for it.
- litellm 1.106.6 and crewai 1.15.33 for their security fixes (the litellm cap of 2026-09-20 is lifted),
  oauthlib 4.0.1, virtualenv 21.15.1, lxml-html-clean 0.4.7, and zip 9.1.3 in the agency's crates.
- **`email-validator` is a dependency** (2026-12-07): crewai turns a tool field of format `email` into
  pydantic's `EmailStr`, and without it the liaison's MCP adapter does not start.
- **A `uv.lock` change that reaches main is also told to the Security register** (2026-12-11), because
  the daily CVE watch matches advisories against that register and not against the lock.

### Changed
- **One way to run the fleet** (the owner's decision, 2026-12-12): `start_fleet` (serve daemon, spawner,
  host). The per-process model is gone: `scripts/watchdog.ps1` and `watchdog.sh` are deleted,
  `install-autostart.ps1` registers `start_fleet.ps1` at logon as `crewaimeat-fleet`, and crew-forge's
  launch, reconcile and start-all tools are removed (`register_crew` registers and says how the agent
  comes online). The demos json-demo, spawn-demo and joker-v2 are retired.
- **The 0.8.x agency cockpit `crewaimeat.agency` is removed** (2026-12-12), with `brain_json` and its
  templates; `crewaimeat.agency2` is renamed `crewaimeat.aimeatagency`. Its data folder keeps the name
  `.agency2`, so an update finds what the person already has.
- **aimeat-crewai floor 0.42.0**, crewai floor 1.15.50, the aimeat connector pin `aimeat@4.4.0` (npm latest
  on 2026-12-03; the hard floor stays 3.13.4).
- **aimeat-agency 2.0.1** (2026-12-07): the installer of main as it stands, with the connector at npm
  latest at build time.
- **The nine `julkaisu-*` agents are gone** (2026-11-01): the node deleted them, and their crew files and
  the five modules only they used left with them.
- **The default model routing** (the owner's decision, 2026-12-10, in the machine's `llm_providers.json`):
  `news` is headed by `deepseek/deepseek-v4.1-flash`; `content`, `coding`, `content-free` and `image` by
  `qwen/qwen4-35b-a3b`, each with its previous head as the first fallback.

## [0.9.0] — 2026-10-22 — definition agents grow up, and every open security alert is closed

### Security
- **Every open Dependabot alert is closed** (a1ba666, 90bc43b): Pillow 13.0.0, certifi 2026.10.19,
  uv 0.13.5, virtualenv 21.14.12, pypdf 6.21.2 and OpenTelemetry 1.45.1 in `uv.lock`, rustls 0.23.46 in
  aimeat-agency's `Cargo.lock`. The mcp advisory is dismissed as not used: it is in the SDK's server
  transport, and mcp is only a client here (crewai pins `mcp~=1.28.1`).
- **Python 3.11 is the floor** (`requires-python >=3.11,<3.14`): Pillow 13 supports nothing older, and
  with 3.10 allowed the lock kept the vulnerable Pillow for it. Nothing here ran 3.10.
- **uv over crewai's cap**: `[tool.uv] override-dependencies = ["uv>=0.13.4"]` (crewai 1.15.26 caps uv
  below 0.12 for its own command line, which nothing here runs). Drop it when crewai lifts its cap.

### Added
- **Definition agents (a crew written as JSON on the node) can do far more without a crew file:**
  - `news`: today's headlines of a topic straight from the publishers' RSS feeds (Yle, HS, IS, IL), with
    no search engine; `[news] NOT READ` is a fault, never "no news today".
  - `record_spaces`: the workspace spaces whose published records wake the agent; each record becomes a
    real task, `backfill` asks for what is already there, ten tasks a look.
  - `task_scope`: as a workflow step, the deliverable lands at the key the step names and the run's
    variables reach the task as data.
  - `browser` with `browser_domains`: a browser fenced to the named hosts by the browser itself (resolver
    rules, GET and HEAD only, no form is sent).
  - `mcp` / `mcp:<server>`: the MCP servers the owner attached to their node; the liaison also sees
    `aimeat_discover`, `aimeat_invoke` and the three `aimeat_mcp_*` tools.
  - `connections` (read-only): what the agent and, with `connections:read-as-owner`, its owner published
    through connected accounts, and the replies to one item.
- **Crew tools**: `file_fetch` (download, unpack and pick a big file while streaming, and pipe the
  records on), `stream_record` (record a live HLS stream into one MP4 in the owner's storage), and
  `app_tools` sees the owner's own unpriced app tools.
- **Skill `crew-definition-craft`**: how to design a definition that works on its first real run.
- **Machines**: a connector serves only its own agents, the spawner reads from the daemon why an agent
  left (`/local/departed`), a crew states its own run limit (`RUN_TIMEOUT_S`), the owner's stop is
  honoured (aimeat-crewai 0.33.0), and offers reach the node at the spawner's start.
- **Products**: TV-opas recorder agent; julkaisupöytä's approved posts become LÄHETIN drafts; a paid sale
  in the AIMEAT store becomes a CADENCE contact and a won deal; social radar reads Bluesky and Mastodon.

### Fixed
- **An agent's identity travels in the transport and its name spells its keys and routes**: 47 sites had
  built keys and paths from the full identity, and a credential is found by name and never sent as a
  bearer.
- **Workspace reads follow the connector**: since aimeat-protocol 6fc3ef4d5 a read without ids answers
  titles only; the contract modules open records by id through one reader, and an update reads its
  record by id instead of writing one field over it.
- **Spawner**: a new agent's first task gets a worker at once, a burst of wakes starts one process, an
  owner that cannot be asked does not bring in agents another connector carries, and a deleted agent's
  runtime files are removed.
- **`doctor --live`** reads the schedule list as an agent that holds `workflow:read` (aimeat 4.0.0
  enforces REST scope words).

### Changed
- **The aimeat connector pin is 4.1.2** (npm latest); aimeat 4.0.0 changed the node's REST scope checks
  and removed the old morsel price fields, which no offer here uses.

## [0.8.1] — 2026-10-04 — the node's own road does not override this machine's routing

### Changed
- **aimeat-crewai floor 0.32.1** (aimeat-protocol 792414179): an expired stored v1 token counts as no
  token and is never sent; `node_llm` goes through the serve daemon first when it serves the agent, and
  `decide()`, `capabilities()`, `effective_llm_choice()` and `publish_offers()` use the daemon or stop
  before sending. Checked on this machine: news-writer's expired token is named and skipped, and its
  node calls resolve to the loopback daemon.

### Fixed
- **With nothing chosen, this machine's `llm_providers.json` runs the agent again.** Since 2026-10-02
  crewaimeat asks the node which model road applies (`GET /v1/agents/{name}/crew/llm`). With nothing
  chosen the node answers every agent holding ai:use with its own road ("Nothing is chosen, the agent
  holds ai:use and this node has a key"), and the fleet's agents hold `*`, so the whole fleet left its
  profiles: the crew's declared `LLM_PROFILE`, the Finnish-prose routing, all of it, without anyone
  deciding so. On the node road every call then failed 401 (aimeat-crewai 0.32.0 sends the agent's
  stored v1 token, and those expired in September), and the Sanomat editions of 2026-10-03 and
  2026-10-04 did not finish. `llm_choice.node_choice` now reports that answer as scope `node`, apart
  from the owner's default, and `llm._node_road_choice` lets this machine's own routing run the agent
  over it when a profile with a present key exists (`_machine_routes`); the log says so once per agent.
  A node road somebody CHOSE, for the agent or as the owner's default (what a hosted place writes for
  every new owner), still decides and still never falls back to this machine's key. A machine with no
  providers file or no key takes the node's road as before.

## [0.8.0] — 2026-10-02 — a basic agent's run needs no agent:write

Follows aimeat-protocol bcd4027ed (an agent sets its OWN tags with no scope; another agent's still
need agent:write) and the coordination-board decision
`decision-an-agent-sets-its-own-tags-without-agent-write-the-basic-age`. The basic agents (concierge,
workflow-manager) hold no agent:write and will not get it: that word also lets an agent approve a new
agent by itself, and the concierge reads messages from strangers.

### Changed
- **`agent_scopes.REQUIRED_SCOPES` is empty.** A run of every agent needs nothing beyond the node's four
  defaults, measured against the routes it calls: the deliverable, README and runtime record are memory
  writes (a default); its own tags, capabilities, runtime report and tasks take no permission word. Each
  word that left says which call wanted it: `agent:write` (the tags push, no longer), `task:write` (an
  `agent_task` schedule, asked for by a crew that wires `schedule`), `workflow:read` (listing schedules),
  `wallet:read` (`crewaimeat costs`, pulse). Agency 2.0 keeps the last three as `connect.AGENCY_SCOPES`,
  because its own schedule and costs features call them as every agent it manages.
- **The identity push writes the agent's tags only when they differ** from what the node holds
  (`aimeat_crew._set_tags_if_changed` reads the agent's own row of `aimeat_agents_list` first). A hosted
  node not yet at bcd4027ed still refuses the push without agent:write, and since aimeat-crewai 0.31.0 one
  refusal fails the run; the basic-agents button seeds the tags the definition declares, so on those
  nodes the skip is what lets the run finish. Not knowing (no list, no row) is not "unchanged": the write
  goes out, and a node that refuses it says so.
- **`crew.menu` answers `required_scopes` as the scope words the runtime writes with for itself**, today
  `["memory:write"]` (plus `ai:use` when the owner's default road is the node). The node reads it from
  there and keeps its own copy (`data/crew-runtime-scopes.ts`) only as the fallback for an agent with no
  runtime yet. The concierge's proposals carry the same list beside what the job's tools need; no
  proposable tool needs agent:write.

### Tests
- Offline: `test_identity_push.py` holds the skip at its seam. Live (`test_run_refusals_live.py`,
  `AIMEAT_PROTOCOL_DIR` at a checkout of each node commit): an agent holding memory:read, memory:write,
  task:read and task:write runs a task to `done` with `GET /v1/agents/<name>/refusals?since=<run start>`
  empty, on a node at bcd4027ed with its tags differing (written, no word needed) and on a node at
  082689e72 with its tags already equal (skipped). On the older node, differing tags are still refused
  and the run ends failed naming the call. The "own write refused" cases now use the agent's mode, which
  wants agent:write on every node.

## [Unreleased] — 2026-09-21 — feedback-wisdom pays the model only for new statistics

### Changed
- **`CrewSpec.on_task` may answer `None`**, meaning "this one needs the model": the crew then runs as it
  would with no handler. Any string is still the deterministic deliverable. This is how a crew pays for
  the model only when there is something for it to do.
- **feedback-wisdom asks the model only for new statistics.** Its handler answers in code when there
  are no statistics or when the current ones were already written up, and hands over to the analyst
  once per new statistics signature. Measured 2026-09-21: the schedule woke it every hour, every wake
  paid DeepSeek for a full crew (~$0.20/day on the ledger), and the tool's answer each time was
  `NO STATS` — the Feedback Desk has not published any statistics yet. Its schedule is now daily at
  09:00 Europe/Helsinki (was hourly), changed on the node.

### Fixed
- **The feedback-statistics signature persists on disk** (`local_marks`), not only in process memory.
  Under the spawner every run is a fresh process, so the in-memory check never saw "unchanged": every
  wake re-derived the advisories and overwrote the analyst's polished wording with the rules' raw text.

## [Unreleased] — 2026-09-20 — dependency refresh, minus the AWS SDK

### Changed
- **89 packages upgraded in `uv.lock`**, crewai 1.15.22, aimeat-crewai 0.27.0, pydantic and chromadb
  unchanged. What our own work touches: ddgs 9.14.4 → 9.16.0 (keyless search), trafilatura 2.0 → 2.2
  (article extraction), tavily-python 0.7.24 → 0.8.4, pypdf 6.16.2 → 6.19.0, playwright 1.60 → 1.63
  (the verify gates' browser), openai 2.38 → 2.54, fastapi 0.138 → 0.141 and uvicorn 0.48 → 0.53 (the
  agency cockpit), ruff 0.15 → 0.16, pytest 9.0 → 9.1. No open Dependabot alert prompted this; it is
  drift, cleared while it is cheap.
- **litellm is bounded at `<1.88`** and moved 1.87.1 → 1.87.5 instead of 1.102. 1.102 makes boto3 +
  botocore hard dependencies — ~27 MB of AWS SDK for Bedrock, and our calls never reach litellm at all:
  crewai picks its native OpenAI-compatible provider for an `openrouter/` model. The bound carries the
  reason, so raising it means naming the provider that needs it.

### Verified
- Full floor, `doctor --strict`, ruff check and format: green. Live, on the upgraded set: one real model
  call through our routing (gpt-oss-120b, answered in 5.6 s), a keyless web search, an article
  extraction, and a Chromium launch. Install size stays at ~978 MB (a full upgrade would be ~1030 MB).

## [Unreleased] — 2026-09-20 — the runaway that cost $5.12 in a day, and the morning email's real cause

### Fixed
- **A backlog-poll wake happens once per task, not every two minutes.** Yesterday's poll change woke an
  agent for a task that stayed open, and waking it did not move the task, so the wake repeated forever:
  postman 239 worker starts in 16 h, and workflow-inspector re-running the Sanomat writing on each one
  — $5.12 and 1 149 model calls in one day (measured on the node's ledger). The poll is a net for work
  nobody announced; a task it has already woken for is somebody else's to finish.
- **postman takes tasks.** It listened for `dms` only, so the 07:00 schedule's task could never be
  executed by any worker: it sat stalled from 2026-09-07 and the morning email stopped after
  2026-09-05. That, not the poll, is why the mail went quiet. It now listens for tasks and answers one
  with `idle_pass()` deterministically — the same pass the idle hook runs, no model, and the task
  finishes, which is what lets the schedule keep its cadence.
- **A red workflow step is re-run at most once per 6 h**, per (date, edition, step), recorded in the
  machine's own marks. Re-running a write step writes the articles again: worth it for a transient
  miss, worth nothing while the step stays red — and it was being paid for on every hourly inspection.
  The inspection still reports the step as red and says a person is needed.

## [Unreleased] — 2026-09-19 — the morning email, and three other scheduled jobs, come back

### Fixed
- **The spawner's backlog poll sees `stalled` tasks, not only `active` ones.** Its safety net for work
  no wake announced asked the node for `active` tasks alone, while a worker's EXECUTE takes both. The
  tasks the schedules created the night of 2026-09-06/07 (the connector still lost wakes) went
  `stalled`, nothing could see them, and each schedule then stopped producing: postman's 07:00 morning
  email (last sent 2026-09-05), activity-reporter and feedback-wisdom since 09-07, workflow-inspector
  with five stalled inspections since 09-16. On the next fleet start the spawner finds those tasks and
  wakes the four agents; postman sends that day's email (it sends only the current day's).

## [Unreleased] — 2026-09-19 — registration asks for the mode; workers get no stdin

### Changed
- **Registration asks for the crew's own agent mode.** `forge.register_agent` (crew-forge, `/build`,
  `register_fleet`) now runs `aimeat connect … --mode <mode>`. Connector 3.x accepts the flag again
  and the node shows it in the consent, so the owner approves agent and mode together. Before, every
  new agent landed in `interactive` and its tasks waited for a Start click nobody knew to give. The
  mode comes from the crew file: `MODE = "..."` (JSON: `"mode"`), default `task-runner`, which every
  crew here is (dm_serviceable and self_monitor included, owner 2026-07-26). The runtime plans from
  the same value, so what the owner approved and what the daemon assumes cannot drift. It still
  never WRITES the mode. An unknown value is refused at the argv and flagged by doctor (`mode.unknown`).
- **Spawn workers start with no stdin** (`stdin=DEVNULL`). An inherited console made crewai's
  first-run trace-consent prompt think it was interactive and hold a run up to 20 s for an answer
  nobody could give.

## [Unreleased] — 2026-09-18 — soupsieve CVEs, example config

### Security
- anyio 4.13.0 → 4.14.2 in `uv.lock`, closing Dependabot #51 (critical: TLSStream IDNA 2003 host-name
  encoding, a TLS certificate-check weakness) and #50 (process-pool workers blocking on undrained stderr).
- soupsieve 2.8.4 → 2.9.2 in `uv.lock`, closing Dependabot #48 and #49 (GHSA-j934-xhv5-fg8f,
  GHSA-gjv8-xp57-g29c: polynomial-time ReDoS in selector parsing; fixed in 2.9.0).

### Changed
- `llm_providers.example.json` carries every profile a crew here declares — `content`, `news`,
  `coding`, `content-free`, `image` — mirroring the live routing (default `content-free`). It had
  only `content` and `coding`, so three of five declared profiles fell silently to the default on
  a fresh checkout. NVIDIA NIM is no longer in it (removed from routing 2026-07-23; the `nvidia`
  type still works). `crews` is an override-only map, as in the live file.
- `.env.example` is in English, drops the NVIDIA NIM block, and no longer ships `XAI_MODEL=xai/grok-4-fast`:
  xAI's own model list no longer offers it (checked 2026-09-18), so the value was dead on arrival.

### Verified
- crewai 1.15.22 on the live routing, run locally (nothing on any node): a coding-profile crew
  (deepseek-v4-pro) and a content-free crew (gpt-oss-120b), each two model calls. `reasoning_effort`
  was sent on none of them — 1.15.22 sends it only to o-series and gpt-5+ names, and only when set
  — no `max_tokens` either, every call `finish_reason=stop` with full content.

## [Unreleased] — 2026-09-18 — crewai 1.15.22

### Changed
- **crewai 1.15.18 → 1.15.22** (latest stable, 2026-09-16; crewai-core, -cli and -tools move with it). What
  it brings here: CRLF accepted in inline skill definitions, SQLite connections closed in kickoff
  task-output storage, gateway errors inside an HTTP 200 detected (the empty-choices case the scaffold
  already guards), streamed tool-call arguments preserved, memory `read_only` honoured, and the
  security floors pypdf 6.16.2 / nltk 3.10.3. **One behaviour change to watch:** `reasoning_effort` is now
  sent to every OpenAI reasoning model and the forced final answer is asked as a user turn, which
  reaches `gpt-oss-120b` on the coding profile. The test floor cannot see a model's behaviour, so
  measure one coding-profile run after the next fleet restart. The full floor and doctor pass.

## [Unreleased] — 2026-09-18 — the connector is always npm latest

### Added
- **`crewaimeat connector`** — npm latest vs the installed `aimeat` CLI vs the repo pin, side by side.
  `--install` upgrades the global CLI (refused while ANY serve daemon on the machine runs, because
  every home loads from that one directory; `AIMEAT_CLI` is left alone), then reads the version back.
  `--bump-pin` rewrites `forge.AIMEAT_CONNECTOR`. An unreachable registry is NOT CHECKED, never "fine".
- `start_fleet.ps1` / `.sh` run `connector --install` before the serve daemon starts, and stop when
  the installed connector is below the floor.
- A pre-commit hook (`aimeat-connector-latest`) fails a commit while the pin is behind npm latest.

- **macOS/Linux fleet scripts at the Windows level.** `start_fleet.sh` now starts the spawner (new
  `spawner_watchdog.sh`, which stops on exit 2 like its `.ps1` twin) and follows its log after the host
  returns. `terminate_fleet.sh` is rewritten after `terminate_fleet.ps1`: spawner first, repo-scoped
  matching, and only THIS home's serve daemon. The old one killed every `connect serve` on the machine,
  another checkout's and the desktop app's included. Verified in WSL Ubuntu 22.04 against a fake repo,
  a sibling clone and another home's daemon: the six own processes stopped, the other two survived.

### Removed
- Finished one-off scripts (git history keeps them): `_fix_chat.py`, `_test_chat_interaction.py` and
  `_smoke_template.py` (one chat app's fix and its test), `backfill_sanomat_memory.py` (a July backfill),
  `ec_image_gen.py`, `lingua_image_gen.py` and the seven `ec-image-prompts*.txt` (content-pack image
  generation, not fleet tooling). `verify_edition_consolidation.py` stays: `rerun_edition.py` points to it.
- `scripts/view_fleet.ps1` / `.sh`, in favour of `crewaimeat-tui`. They predated the fleet host and the
  spawner, so they could not show how the fleet actually runs.

### Changed
- `skills/aimeat-agent-modes` (published to the node registry as v1.0.2): an agent in the wrong mode
  asks its owner; it does not call `aimeat_agent_mode_set` on itself.
- Pin `aimeat@3.10.0` → `aimeat@3.17.0` (npm latest; the machine had 3.15.0). The comment above the pin
  claimed doctor compared it with npm; nothing did.
- `AIMEAT_CONNECTOR_FLOOR` 2.6.1 → 3.13.4, the floor `pyproject.toml` already documented (task wakes).

## [Unreleased] — 2026-08-26 → 2026-09-16 — spawn mode, node-backed agents, multi-owner

### Added
- **Spawn run mode: an agent that costs nothing until it has work.** A spawn agent is data on the
  node while idle; `crewaimeat spawner` starts one worker process per wake (`crewaimeat run-once`,
  i.e. `run_crew(one_shot=True)`, the same execution path as the resident daemon), which runs one
  cycle and exits. Measured: 49 resident agents held ~3 GB and 12.6% of a core while idle; the idle
  spawner holds ~30 MB, a run peaks at 225–270 MB and returns all of it, cold start ~2.6 s. One
  worker per agent, always (the OS lock is the only duplicate guard, since the node has no task
  lease); a wake mid-run sets a dirty flag and re-runs. **The node's `run_mode` decides** — the
  spawner reads `GET /v1/agents?run_mode=spawn` every 30 s and the host skips the same set, so one
  runtime owns each agent. `start_fleet.ps1` starts the spawner under `spawner_watchdog.ps1`, and
  after an all-spawn host returns, the window follows the spawner log. The whole fleet here now runs
  in spawn mode.
- **Node-backed JSON agents.** `crewaimeat new-json-agent <name>` writes only a loader; the
  definition lives at `crews.registry.<agent>` and the owner edits it in the node's Crew tab.
  `build_domain` re-reads it per task (hot reload with no restart); a definition that fails to load
  or validate keeps the last good one and reports why to `crews.runtime.<agent>`. The running agent
  answers the tab's **Validate** / **Try** buttons (`crew.validate` / `crew.try`, via aimeat-crewai
  0.22's invoke listener) and **`crew.menu`** (its tools, profiles and reachable models; key NAMES
  only, never a key). `crewaimeat publish` / `install [--node-backed]` / `defs` move definitions
  between disk and the node; publish goes through `aimeat_crew_publish`, which validates, numbers the
  revision and wakes the runtime. crew-forge can build the node-backed kind; the agent publishes its
  own staged definition on its first start, and seeding only ever fills an empty key.
- **`crewaimeat try <def.json> --prompt "…"`** runs a JSON crew definition once with the real
  interpreter and a real kickoff, registering and writing nothing (`--check`, `--as <agent>`).
- **The owner chooses the model on the node.** `llm_choice.py` reads `crews.llm.<agent>` and
  `crews.llm.default` (cached 60 s, never fatal). Precedence: local pin → owner's choice for the
  agent → machine `crews` map → the crew's declaration (a JSON definition's `llm_profile` now routes
  too) → owner's default → file default. Each agent publishes its model catalogue into its own
  namespace.
- **The owner's directives ride on every model call**, not only on a crew task's text: `get_llm`
  wraps `call` and prepends them as a system message, reaching the 27 sites that call the model
  directly.
- **`CrewSpec.on_task`** — a deterministic EXECUTE handler. No model runs, and the publish/complete
  callbacks still run on its result. First user: `workflow-inspector`.
- **`app_tools` crew-def tool** — `list_app_tools` / `call_app_tool` let a crew agent find and call
  the owner's AIMEAT app-tools. Same-owner tools run free; another owner's priced tool is reported as
  "requires payment, did not run", never as a fabricated result.
- **Multi-owner connector homes.** One home can serve several owners: identity is the GAII (read from
  the credential, never assembled), the bare name finds the key. `serve.json` schema 2, Agent v2
  keys (`keys/`), and a per-owner config path are all read. `AIMEAT_CLI` points the fleet at a
  different connector build.
- **An identity check before the first write.** If the loopback proxy would record a write under
  another agent, the write is refused (a read proceeds and says so once).
- **`julkaisu-grok`**, a seventh agent for the julkaisupöytä: turns the video shot list into Grok
  Imagine clips with the settings to select, four prompt sizes per clip, and a machine-readable
  recording commission.
- **`crewaimeat orphans --only / --except`** — choose which orphans go, by name; a name that is not
  an orphan is refused.
- **`skills/aimeat-offer-authoring/`** — the offer contract, written down.

### Changed
- **The runtime no longer writes the agent's mode.** `aimeat_agent_mode_set` is gone from the start
  path: the mode is the owner's standing instruction on the node, and stamping `task-runner` on every
  start overwrote `coordinator` modes set on purpose. `CrewSpec.mode` stays as a declaration.
- **A task-runner's TODO plan is proposed deterministically** (`_DeterministicPhase`, no agent, no
  tokens). Nobody reads that plan before the work starts. Interactive and coordinator agents keep the
  model, because a person reads their plan to decide.
- **No `max_tokens` is sent to a cloud model.** A guessed cap returned empty output from a reasoning
  model; a cap derived from the context window made every call on every endpoint 400 and crash-looped
  the fleet. Only a local Ollama server gets a number.
- **Every Sanomat workflow step has a `retry`** (`fetch`, `space-weather`, `features` had none; one
  connection error took the front page down on 2026-08-28).
- **Reliability pass (#4):** HITL approvals are correlated and consumed atomically, sessions expire on
  read, durable preferences are migrated, SQLite connections always close; node transport,
  lifecycle callbacks and cockpit routes are extracted (`transport.py`, `lifecycle.py`); offline
  tests are enforced; the doctor baseline holds no accepted source findings; Windows and
  installed-bundle smoke gates run in CI. See `docs/testing.md`.
- Floors: **aimeat-crewai >= 0.26.0** (a 401/403 is reported with the node's code, never flattened
  into an empty result), **crewai >= 1.15.18**, and the npm **`aimeat` connector >= 3.13.4** (below
  it a task can produce no wake, so a spawn agent never runs).
- The TUI knows the spawner: a spawn agent at rest reads `parked`, not `down`.

### Fixed
- **Spawn:** a roster the node could not answer no longer retires every agent (nine fleet-wide
  retirements in 30 h, one mid-run); an agent kept four parks; a workflow step now wakes its worker;
  the deterministic idle pass (`idle_hook`) runs once per worker, or four clock-driven jobs stopped;
  the migration no longer launches the per-process fleet it replaced. The spawner heartbeat is
  deleted: node 3.13.0 reads reachability from the connection.
- **Memory:** listings carry no values since connector 3.13.0, so eight readers of `value` fell back
  to reads, and nine of those reads had lost `owner_scope` (the 2026-09-04 front page was built from
  category names). A failed listing now says why instead of reporting "no keys".
- **Stale credentials:** offers and four more node calls used a stored v1 token the v2 enrolment had
  replaced; they now go through the daemon.
- **doctor:** a node-defined agent the spawner serves is not a ghost; CI no longer fails on files that
  are per-machine by design; `serve-spare-agents.json` names chat clients that have no crew file.
- **retire** now moves `keys/` aside as well as `tokens/`, so a retired v2 agent stays retired.
- OpenRouter endpoints that drop `response_format` are refused for structured memory analysis.
- julkaisu: the order's own material reaches the writers; an empty image list is a finished run; a
  house-rule violation (a post over 280 characters) is a note for the person, not a reason to discard
  the run.

### Removed
- The M-ROOM pipeline (six crews, three modules, 2 643 lines; 0–1 deliverables each and 46 days
  silent). The live M-ROOM bridge (`some.radar`, `mail.morning`) is unaffected.

## [Unreleased] — 2026-08-25 — KANSI v3: the person directs

### Changed
- **The chain turns around. The desk no longer chooses the story.** v2 had an editor
  (`julkaisu-toimittaja`) that picked the changelog entry and dug out the angle. It chose well, and
  that was the problem: the owner wants to direct, not delegate. Now a person picks the entries, the
  director and the style in the app (`julkaisu.{ref}.tilaus`), and the agents work for them:

  ```
  person → tilaus → tutkija → tausta → ohjaaja → kulmat → PERSON PICKS → valinta
        → linkedin / x / video → kuva → PERSON APPROVES → portti
  ```

### Added
- **`julkaisu-tutkija`** searches the OPEN WEB — not the changelog, which the person has already
  read — for what others have said about the problem, what comparable products do by name, why this
  week, and the strongest case that none of it is interesting. Writes `julkaisu.{ref}.tausta`.

  **The check this step lives or dies by:** every finding's `lahde` must be one of the pages the
  search actually returned, verified against an allowlist built from the results. A researcher that
  can invent a citation is worse than no researcher at all. `ei_loytynyt` is not optional either —
  an empty search is a finding, and hiding it is what would make the step worse than useless.

  Web access is real and has no single point of failure: SearXNG when it is up (`localhost:21333`),
  keyless DuckDuckGo otherwise, both driven from code so the URLs stay data rather than becoming
  text for a model to read. If neither answers, the run writes NOTHING and says so.
- **`julkaisu-ohjaaja`** offers 1–5 genuinely different ways into the same material — not five
  wordings of one idea — each with its first line actually written and a probability of landing,
  with the reason for that number. The spread is checked: three or more angles within 15 points of
  each other is a tell that nothing was judged, and it is handed back. Writes `julkaisu.{ref}.kulmat`.

  **"Lisää kulmia" appends.** The angle gate takes two answers, `valittu` and `lisaa`; on `lisaa`
  the director runs again with the person's new instruction and numbers on from the highest existing
  angle, because the person is looking at the first batch in the app and replacing it would delete
  what they were reading.
- **The directors list is READ from the node** (`julkaisu.ohjaajat`), never copied into this repo —
  a test fails if a director's name appears here as data. `full` / `inspired-by` / `opposite-of` /
  `blend` each render a different instruction, and an order naming a director the node does not
  carry is surfaced rather than quietly written in no style at all.

### Changed (the four writers)
- They read `julkaisu.{ref}.valinta` (the chosen angle, director, style, picked extras) plus
  `julkaisu.{ref}.tausta`, and no longer an `aineisto`. Output keys are unchanged.
- **A writer refuses a gate that answered `lisaa`.** Asking for more angles is not permission to
  pick one; a writer that treated it as a green light would be choosing on the person's behalf,
  which is the exact thing v3 turned the chain around to stop.
- **The director shapes the writing, not only the video** — rhythm, sentence length, what is left
  unsaid. A Fincher LinkedIn post is not the same post as a Gondry one.
- The LinkedIn/X divergence survives the rewrite in its new form: LinkedIn opens on the angle's
  written first line, X opens on the tension (the counter-argument, or the angle's own risk).

## [Unreleased] — 2026-08-24 (fix)

### Fixed
- **The five julkaisu agents no longer invent the id in their output key — they are told it, and
  they read it.** Measured on prod: with no key in the dispatch each agent generated one
  (`p69c3e53`, `p6605be9`, `p55ff4e1` across three runs), wrote a perfectly good result there, and
  the engine — checking the key IT knows — recorded the step as having produced nothing. The work
  was done and thrown away, three times. The editor picked the right entry, dug out the before and
  after correctly, named its audience and listed what it was leaving out. Only the address was wrong.

  `crewaimeat.julkaisu_pipeline.run_address` is now the ONE place any of them learns where to write:
  1. the task scope's `deliverable_key`, used verbatim — never prefixed, extended or "improved", and
     the run id is read back OUT of it so the input key belongs to the same run;
  2. else the run's variables (`var.<name>`, or a `vars`/`params` object), built through the template;
  3. else today's date, `YYYY-MM-DD`, Europe/Helsinki.

  The same three rules decide the key each agent READS from, and the rule is stated in all five
  prompts (`KEY_RULE`) as well as enforced in code — the tools take no key argument at all, so the
  model cannot type one.
- **The two id-minting paths are deleted, not deprecated.** `julkaisu_desk.entry_ref` hashed
  (date, title) into `p…`, and `julkaisu_pipeline.newest_aineisto_ref` guessed the run from the most
  recent record. Both were *stable*; neither was **derivable by the other side**, which is the
  property that actually mattered. A test asserts they are gone.
- **The example id is gone from the published sample.** `julkaisu-mittari`'s offer showed
  `"ref": "p1a2b3c"` — an invented shape in a sample is a specification, and it is what taught five
  agents to make one up. It now shows a date, and a test fails if that shape reappears as data.

## [Unreleased] — 2026-08-24 (later)

### Added
- **The julkaisupöytä now has an editor, images and a memory — six agents, not three.** The three
  writers shipped earlier were handed a pre-written brief, which made the desk a rephrasing machine.
  Three agents close that:
  - **`julkaisu-toimittaja`** fetches `https://aimeat.io/changelog.json` ITSELF (verified public:
    200, `{_format, entries[]}` — a server-side fetch, which is the point, because the browser is
    blocked cross-origin and the agent is not), reads `julkaisu.kerrottu` to skip what has been told,
    picks the ONE entry after which a reader's own work changes — not the newest by default — and
    DIGS: what did this replace, who was stuck, what is possible now. Writes
    `julkaisu.{ref}.aineisto` (kulma / ennen / nyt / kenelle / todiste / ei_kerrota / varmuus). What
    it cannot verify goes in `varmuus`; it is never invented. The entry title is copied VERBATIM from
    the feed rather than retyped by a model.
  - **`julkaisu-kuva`** takes the script's `kuvapyynnot`, generates one image each and uploads them
    public, recording BOTH the URL and the `storage_key` — the app attaches by key, and a URL alone
    cannot be attached. No model runs in its work at all: the prompts came from the script.
  - **`julkaisu-mittari`** runs on its own daily schedule (07:00 Europe/Helsinki), reads
    `GET /v1/connections/attempts` + `/attempts/:id/metrics` (verified agent-readable: 200 with an
    agent token, so not an owner-only route), and folds the numbers plus one learned sentence into
    `julkaisu.kerrottu` — the record the editor reads when it picks the next story. Without it the
    desk is a text generator; with it the third run is better than the first and the reason is
    readable. It never records a zero it did not read: an attempt it cannot place on a run, or a
    metrics route that does not answer, is reported as unmeasured.

### Changed
- **The three writers now read the editor's angle, not a brief.** Their `required_to_function` points
  at `julkaisu.{ref}.aineisto`; they write from kulma / ennen / nyt / todiste and never restate the
  changelog entry (the entry title is deliberately not handed to them). A narrow leak check catches
  material the editor put under `ei_kerrota` reaching a piece anyway — one excluded NAME that the
  angle never mentions is the tell.
- **The Finnish post and the English thread are two pieces, by construction.** LinkedIn is handed the
  angle led by `nyt` (the fix); X is handed it led by `ennen` (the frustration). "Reads like a
  translation" is a judgement no check can make across two languages, so the divergence is structural
  rather than gated — `story_block(lead=…)` is the guarantee, and the test pins it.
- **`julkaisu-video` writes a SHOT LIST, not prose with `[ruutu: …]` glued on.** `kohtaukset` with
  framing / movement / spoken line / burned-in text / sound from fixed vocabularies, no shot over 6 s,
  a total of 45–75 s that must match `kesto_s`, `kuvassa` naming something that exists, and
  `kuvapyynnot` only where a shot cannot be a screen recording. Its success signal counts SCENES
  inside the record (`count_nonempty`, path `kohtaukset`, min 6) — a record that merely exists is not
  a script, and an existence check would have called a two-shot stub done.
- **`seedream_gen.generate_image` returns the storage key it uploaded under** (`key` + `gaii`). It
  computed both and threw them away, so every caller had to re-derive them or give up.
- **The offers floor asserts the 500-char `ask` cap** for crew offers, not just contract ones. The
  real instruction belongs in the agent's prompt; an ask that grows past the cap is an offer trying
  to be a brief.

## [Unreleased] — 2026-08-24

### Added
- **JULKAISUPÖYTÄ — three writer agents for the `julkaisupoyta` workflow.** `julkaisu-linkedin`
  (Finnish LinkedIn post), `julkaisu-x` (English X thread) and `julkaisu-video` (Finnish 9:16 script)
  each read the same brief at `julkaisu.{ref}.brief` and write one piece of their own —
  `julkaisu.{ref}.<channel>` = `{text, notes}`, owner-visible. **None of them posts anything or
  contacts anyone**; the workflow's human-input gate is where a person picks approve / rewrite /
  discard. The prose is the only part a model decides: `crewaimeat.julkaisu_pipeline` resolves the
  run's `ref` in code, requires the brief, checks the house rules (length, post count, hashtag pile,
  banned openers, emoji bullets, follow-bait, stock-footage directions), hands violations back for a
  rewrite, and after three attempts writes NOTHING and reports which rule failed — so a step that
  cannot meet the brief goes output-RED with a reason rather than shipping a bad post.
- **A crew can declare its OWN workflow signals** in its `OFFERS` entry
  (`required_to_function` / `success_signal` / `deliverable_location`), instead of the offer id
  having to appear in the central `workflow_spec.AGENT_SIGNALS` map. Same rule as the rest of the
  declaration: the crew file is the one source. A half-declared set is rejected at the boundary
  naming the agent and offer, because the node would otherwise reject the whole workflow at save.
  An offer may also add its own `tags` alongside `role.task-runner`.

### Fixed
- **A task now points at the deliverable, not at the wrapper's report.** A pipeline that writes a
  contract key (a workflow blueprint's key, e.g. `julkaisu.{ref}.linkedin`) records it with
  `aimeat_crew.record_deliverable_key`, and completion names THAT key as `deliverable_key`. Before,
  every task completed pointing at `crews.<agent>.<task>.latest_output` — for these crews, a status
  line — so the Inbox showed the report where the piece should be.
- **An offer's golden sample is fetched from where the offer says its work lands.** A crew whose
  deliverable key is templated (`julkaisu.{ref}.linkedin`) sampled `crews.<agent>.` and would have
  advertised "OK: … -> julkaisu.demo1.linkedin" as its sample. Structured deliverables come back as
  the object they are.
- **The negative-scope rule works in Finnish.** "En julkaise sitä mihinkään" is as clear a boundary
  as "I never post", but the offers floor kept its own English word list and would have failed every
  Finnish-facing agent. There is now one definition (`forge_catalog.has_negative_scope`), matched as
  whole words, used by both crew-forge and the floor.

## [Unreleased] — 2026-08-22

### Added
- **`crewaimeat costs --prices` — the routing is re-priced against OpenRouter on every run.**
  On 2026-08-12 the `news` profile was pinned to `deepseek/deepseek-v4-pro-0813` for a measured
  reason: same Finnish prose as the unpinned base, faster, and 2.7x cheaper ($0.435/$0.87 per M
  against $1.168/$2.336). Eleven days later the prices had swapped — the pin was $1.122/$3.366 and
  the base $0.397/$0.794, making the pin **4.2x more expensive than the model it beat**. It was 89%
  of a month's bill ($10.10 of $11.39) and nothing anywhere went red, because nothing was wrong: the
  code was correct and the comment was honest, and the vendor moved underneath both.

  `model_prices.py` asks the catalogue what things cost today and flags two things — a chain that
  reaches an expensive pinned snapshot **before** a materially cheaper equivalent (1.5x threshold, so
  ordinary price drift stays quiet), and a routed model the vendor **no longer lists**. An expensive
  model sitting *behind* a cheaper primary is a deliberate fallback and is never flagged; an
  unreachable catalogue prints `NOT CHECKED — <reason>` rather than a clean bill. A `warn` exits
  non-zero so it can run unattended.

### Fixed
- **The newspaper's model chain now leads with `deepseek/deepseek-v4-pro`** and keeps the `-0813`
  pin directly behind it (proven Finnish quality, one line away if the base disappoints). Same
  tokens, same measured grounding — **$10.10/30d becomes $4.08**. `llm_providers.json` is
  gitignored runtime config, so this takes effect on the next fleet restart.
- **Three retired `:free` model ids removed** from the `coding` and `content` fallback tiers
  (`qwen/qwen3-coder:free`, `meta-llama/llama-3.3-70b-instruct:free`, `openai/gpt-oss-120b:free`).
  OpenRouter had dropped all three; every call fell through to the next model silently, so both
  chains had fewer real fallbacks than they appeared to.

### Changed
- **An agent's facts live in ONE place: its own crew file.** Until now the same agent was described in
  four hand-kept lists — `fleet_identity.py` (what it can do), `offers.py` (what it promises),
  `llm_providers.json` (which model it runs on), `tests/crew_fixtures.py` (whether it is tested) — and
  nothing required an entry in any of them. An agent came online missing from all four, which is
  exactly what happened: 13 crews had no identity, 13 no offer, 20 no routing.

  A crew now declares `LLM_PROFILE`, `TAGS`, `CAPABILITIES`, `OFFERS` (and `SKILLS`) at module level;
  a JSON crew declares the same keys in its doc, which it already had. `crewaimeat.agent_manifest`
  reads them STATICALLY — via `ast`, never by importing, so `doctor` can run from a pre-commit hook on
  a broken tree and the routing resolver does not pay for 46 modules of imports to learn six literals.
  - `fleet_identity.py` 490 -> 69 lines; `FLEET_IDENTITY` is empty and stays a library fallback.
  - `offers.py` 1479 -> 658 lines; the 858-line authored dict is derived from the crews, served
    lazily through a module `__getattr__` so `CREW_AGENTS` / `_CREW_OFFERS` still read as attributes.
  - `llm_providers.json`'s `crews` map went 38 entries -> 0. It is now an OVERRIDES list: the crew's
    own `LLM_PROFILE` is the default and an entry there overrides it for one machine.
  - `llm_profile` in a JSON crew was previously DECLARATIVE ONLY — validated, never used to route — so
    it had quietly rotted: all three JSON crews said "content" while routing had run them "content-free"
    for weeks. It is authoritative now, and set to what has actually been live.
  - Proven, not assumed: every one of the 45 agents' tags, capabilities, offers and resolved model
    profile was snapshotted before the move and compared after, THROUGH the real consumers
    (`identity_for`, `crew_offers`, `_select_chain`). Zero differences.
- **crew-forge emits the same declaration language.** A forged crew wrote `_TAGS` / `_CAPABILITIES` /
  `_OFFER` — private by name, passed only through `CrewSpec` — so a forged agent's identity was
  invisible to every tool that does not actually run the crew. It now emits the public constants plus
  `LLM_PROFILE`, so a new agent is complete the moment it is written.
- 12 ghost agents retired (`crewaimeat retire`), serve.json 61 -> 49. `daily-brief` was a forge output
  that was never registered while `daily-briefing-crew` did the same job live; it is parked.
- `image-maker` had no identity and so carried no tags on the node. Its entry is deliberately distinct
  from `image-scout`'s: one MAKES an image, the other FINDS and curates existing ones, and without that
  in the tags the picker hands a generation request to the crew that only searches the web.

### Added
- **`crewaimeat orphans` — the agents the node still holds that no crew file backs, and a correction.**
  I reported that these could not be deleted from here. That was wrong in the way that matters: I had
  called `DELETE /v1/agents/:name` with an AGENT token. Reading the node's own route
  (`aimeat/src/routes/agents/management.ts`) gives the actual rule —
  `requireRoleOrScope('owner', 'agent:delete')`, and then TWO callers: an owner/operator session may
  delete any of that owner's agents, while an agent caller must ALSO be the principal named in
  `registeredBy`.
  - So **granting a fleet agent `agent:delete` does not unlock them**, and that is deliberate. The
    node's comment says why: same-owner on this door "would mean every agent an owner has may kill
    every sibling it has never seen", and the scope alone "would hand a single approved agent the
    whole fleet". 20 of the 27 leftovers name the node's hatchery as `registeredBy`.
  - What DOES work is an owner session — which is exactly what the dashboard's Delete button is. The
    command takes the same thing as `AIMEAT_OWNER_TOKEN` so the sweep is one command instead of 27
    clicks, and without it still LISTS and explains precisely why, rather than saying "no rights".
  - It never offers the owner's 15 interactive tool sessions (Claude Desktop, goose, VS Code…) — those
    are a person at a keyboard — and holds the hatchery back from any sweep, since it is the node
    feature that makes agents and the only thing that can still account for the rest.
  - Its own `requests.delete` trips `route.node.direct_http`. That is an allowance in the rule with the
    reason written down, not a baseline entry: the dispatcher authenticates as an agent and has no
    other mode, so routing this through it would send the one credential guaranteed to be refused.
- **`crewaimeat quality` — did the output get better when the model changed?** That question had no
  answer: the paper's prose was routed to DeepSeek V4 Pro on 2026-08-12 because the previous chain's
  Finnish was judged unusable, and the evidence for it working was an impression. This measures the
  properties a bad run actually degrades — grounding (how many sources a piece cites), completeness
  (articles per edition) and length — attributed per ARTICLE to the model that wrote it, from the
  node's provenance record. It does NOT judge prose, and says so: style is what a deterministic check
  cannot see, and an LLM scoring an LLM agrees with itself for reasons nobody can audit.

  It took three tries to stop it inventing findings, which is the point of the entry:
  1. A rate-limited provenance read returned the same shape as a missing one, so **40 well-sourced
     articles were reported as "100% ungrounded"**. Unknown is not zero: the three outcomes (read ok /
     no provenance record / read failed) are kept apart, and reads are paced under the node's limit.
  2. The per-model comparison then said DeepSeek was **five times worse at grounding than the free
     router**. It was an artifact: `koodaus`, `matikka` and `prompt-niksi` are generated feature
     sections with no news sources BY DESIGN, ~3 of every ~23 articles. A category that has never
     carried a source is now classified as generated and excluded — derived from the data, never a
     hardcoded list that would go stale and start hiding regressions.
  3. That classification needs evidence. Below a floor of 3 observations a category is JUDGED, not
     excused: wrongly calling one "generated" hides a failure silently, wrongly judging one produces a
     finding someone can check in a minute.

  With those fixed, the real answer over 20 editions: **every model, every sourced category, 0%
  ungrounded** — the switch neither helped nor hurt grounding. What it did surface is the fallback:
  `openai/gpt-oss-120b` wrote 28 articles at a median **813 characters and 2 sources**, against
  DeepSeek's **3,837 and 6**. When the chain falls through, the paper silently ships stubs.
- **`crewaimeat costs` — model spend per agent, and who spends without producing.** The fleet has
  metered every model call to the node's ledger since aimeat-crewai 0.16.1, with per-agent
  attribution. Nobody read it back, which is why `crypto-weekly-reporter` — an agent whose code had
  been deleted — went on burning calls until it became the node's largest traffic source and had to be
  found by hand. The report is built around one question, not around totals: *which agents cost money
  without producing anything anyone reads?* It crosses the ledger against what the repo knows (is
  there a crew file, is it registered, is it parked) and names the answer. First run on the live
  fleet: **$1.51 of $10.19 over 30 days — 15% — went to 8 agents with no crew file at all.**
  - Reads `GET /v1/ledger/usage?group_by=agent`, NOT the MCP tool: `aimeat_usage_report` is on the MCP
    surface but not in the connector's shell-callable set, so `_aimeat_call` answers "Unknown
    shell-callable tool". The REST route works off-fleet too, so the question is answerable without
    the fleet running.
  - The owner's own GHII appears in the ledger beside the agents; it is a person, not a broken agent,
    and is never accused of having no code.
- **`crewaimeat doctor` — continuous reconciliation of what this repo DECLARES against what it DOES.**
  The August audit took hours and almost every finding was a mechanical disagreement between six
  hand-kept lists. That is a program, not an afternoon. Three lenses, deliberately different in kind:
  - **registries** (set reconciliation): the crew file, `fleet_identity`, `offers`,
    `llm_providers.json`, `serve.json` and the node must agree about which agents exist. It found 12
    agents registered with no crew file, one live crew registered nowhere, 13 with no identity, 13 with
    no offer, and 20 resolving to a routing profile nobody chose.
  - **conformance** (a call-graph route check, not a lint): does a call reach the NODE through the
    shared dispatcher, does a crew get its model from routing rather than a constructor, is a failure
    on the deliverable path visible, does the connector version exist in exactly one place. A linter
    reads one file and asks whether the statement is well formed; these are statements about an EDGE.
    Precision was the whole design problem — the first draft matched any `.get(` and produced 95
    "findings" of which ~30 were real, so HTTP clients are now resolved from the imports.
  - **liveness** (opt-in `--live`): what the node believes — stale agents, orphaned schedules, agents
    the repo has never heard of. It NEVER reports "fine" when it could not look: connector tools answer
    empty (not an error) off-fleet, which is the exact shape of a false green, so an unreachable node
    is a finding and the lens is recorded as SKIPPED.
  Runs from the CLI, from CI (`--strict`), from a pre-commit hook, and at fleet start (warn, never
  block). `doctor-baseline.json` is a RATCHET: today's findings stop failing the build, nothing new may
  be added, and an entry that no longer fires is reported as `baseline.stale` so the file only shrinks.
  Findings are keyed by `rule::file::function`, never by LINE — a line number breaks the moment anyone
  inserts a line above it, so every refactor would churn the baseline and the ratchet would be switched
  off within a month. Rules that came out of using it: `registry.skill.missing` (a declared skill that
  is not on disk — the crew fails at start), `registry.routing.note_contradicts_order` (a profile whose
  `_note` claims a lead its provider array does not have), and `guard.removed_connect_command`.
- **`crewaimeat retire <agent>` — the missing half of an agent's lifecycle.** crew-forge could create an
  agent with one command and nothing could remove one, which is the direct cause of 12 ghost
  registrations, ~20 near-duplicate experiments on the node and 6 schedules nobody dares delete. Parks
  the crew file, drops the registration (with a dated backup — serve.json holds every agent's token),
  stashes the token, cleans the routing entry, and reports what must be removed from source by hand.
  Deliberately conservative: it never deletes the crew file and never touches memory.

### Fixed
- **The crew contract floor covered 17 of 46 crews and had been red for two months.** `CREW_MODULES`
  was hand-kept: it still named four crews that had been PARKED (16 permanently failing tests) while 29
  live crews had no `build_domain` test at all. It is now derived from disk using the same parking rule
  as the fleet host, so a new crew is contract-tested the day it lands. A crew that is not driven by the
  task prompt declares `PROMPT_INDEPENDENT = "<reason>"` — a written reason, not a boolean, so the
  opt-out cannot be used to silence a real regression. **846 tests / 21 red → 993 tests / 0 red.**
- **Malformed capabilities were reported to the node on every start, and accepted.** `datapkg-analyst`
  declared `technical` as bare strings where the contract is `{name, type}` objects; the node takes it
  without complaint and the agent silently stops matching in discovery. Fixed, and `run_crew` now
  REJECTS a malformed payload at the boundary instead of sending it.
- **A failed deliverable publish could report success.** The task callback chain (publish → library →
  verify-score → self-monitor) had each link wrapping the previous in a bare `except: pass`, so with two
  features enabled a failed publish vanished. One shared `_chain()` helper now LOGS every link and
  RE-RAISES the critical ones (the publish itself, and the finalize that closes the task).
- **The connector version existed in four places at once** — pinned `2.0.0` in code, documented as
  `>=2.6.1` in pyproject, `3.3.2` installed, `1.34.0` asserted in a test — and the registration pin sat
  BELOW the documented floor, so every agent crew-forge registered went through a connector that drops
  the provenance block silently. One constant now (`forge.AIMEAT_CONNECTOR`, raised to `3.5.0`), read by
  every docstring, message and test, and enforced by a doctor rule.
- **Two routing profiles described a chain that had not been live for weeks.** `content-free` and
  `coding` both claimed in their `_note` that the free meta-router LEADS while their provider arrays
  already led with the paid `openai/gpt-oss-120b`. The order was left as-is (it is the live quality
  decision); the prose was corrected, and doctor now fails a note that contradicts its own order.
- **20 crews had no routing entry** and resolved to `default` silently — including `sanomat-desk` (the
  paper's editor) and `workflow-manager` (which routes work to other crews). All 20 are now mapped
  explicitly; the fleet host names any unrouted crew at start-up, so the fallback can no longer be
  reached by accident.
- Four tests were pinned to a machine's own `llm_providers.json` / `AIMEAT_HOME` and to behaviour that
  had deliberately changed (task-runner default, the OpenRouter embedder tier, the connector pin). They
  now assert the RULE against a fixture, not one developer's model choices.
- **The editorial voice lived in two places, and only one of them ran.**
  `skills/sanomat-editorial-style/SKILL.md` — a versioned, shareable, registry-publishable pack — was a
  parallel copy of two prompt strings in `editorial_pipeline`, and nothing read it. The prompts now
  load the skill (new `skills.skill_body()`, for a prompt built in CODE rather than on a CrewAI Agent —
  the deterministic pipelines never build one, so `Agent(skills=...)` never reached them). Editing the
  house voice is now editing one file, and it travels through the skills registry. Loaded lazily, so a
  missing skill fails the editorial STEP loudly instead of taking the fleet down at import.
- **Every onboarding path taught a command the connector had removed.** `connect add` and its `--mode`
  flag went away in connector v1.33; 142 places still used them — including the first command in the
  README's Quickstart and the one `startup.prompt.md` hands to an AI assistant, so onboarding's very
  first step could not work. All rewritten to `aimeat connect --url <node> --owner <owner> --agent
  <name>`; the agent's MODE is set by the scaffold at start (`aimeat_agent_mode_set`), which is why the
  flag could be dropped. A doctor rule (`guard.removed_connect_command`) now fails on the old form —
  documentation had no test, which is exactly why this rotted for months.
- **doctor printed "PASS" above a non-zero exit.** A stale baseline entry fails under `--strict`, but
  the verdict line counted only errors and warnings. Found by the pre-commit hook itself, on a real
  event: retiring an agent made its finding stop firing. A gate that says one thing and does another is
  how people learn to ignore the gate.
- `embedder_cascade`'s module docstring contradicted its own function: "privacy" drops the free cloud
  tier but keeps OpenRouter as the universal last-resort fallback, i.e. it means "no FREE cloud", not
  "no cloud". Documented where the distinction is actually made.

## [Unreleased] — 2026-08-09

### Changed
- **Sanomat evening pipeline: 44 memory keys per edition → ~25, plus a shared status record.**
  Measured on aimeat.io 2026-08-09: `news.*` held 2,993 keys over 68 edition-days and grew 44 a run
  with nothing ageing it out. The shipped per-principal ceiling is 1000 (`AIMEAT_MEMORY_MAX_KEYS`);
  aimeat.io runs 100,000, which no other node does — so at 44 keys/run a default-configured node
  exhausted itself in 23 edition-days. One value holds 1024 kB and a day's whole raw measures 457 kB
  median / 515 kB at the worst observed day, so the 21-way split was a habit, not a requirement.
  - **One raw key.** `news.<date>.<edition>.raw.<category>` ×21 → `news.<date>.<edition>.raw` with
    `{fetchedAt, categories:{…}}`. Categories sit under a FIELD so the success signal can point at
    exactly the payload and metadata can live beside it. A single plain write (news-fetcher is the
    only writer of that key), guarded: over 800 kB it says so LOUDLY at 17:00 rather than surprising
    the run with a 413. Measured in UTF-8 bytes — Finnish raw is full of two-byte characters, so a
    character count under-reports the thing being capped.
  - **Retention.** The raw key is written with `ttl_hours = 14 days`, so the node expires it itself.
    Raw is scraped source nobody reads after the edition ships; it only became expirable once it was
    one key a day. **Nothing else expires** — articles, editorial, quiz and front-page index are the
    published newspaper.
  - **A shared status record** (`news.<date>.<edition>.status`, new `crewaimeat.edition_status`).
    Six steps patch ONLY their own field through `PATCH /v1/memory/:key` (RFC 7386 merge patch, the
    node compare-and-swaps and retries a lost swap). `owner_scope` is baked in, not a caller's
    argument: memory is keyed by the WRITER, so six agents patching "one key" without it produce SIX
    records in six namespaces and nothing merges — with every write returning ok. Verified against
    aimeat.io: three agents, distinct fields, version 1→2→3, one record under the owner GHII.
  - **Offer descriptors moved in the same deploy**, because the workflow gates on them: descriptors
    ahead of the fetcher = every run input-red, behind it = output-red. `fetch-edition-raw` and both
    desks' `required_to_function` now use `count_nonempty` with `path: "categories"` (count entries
    INSIDE one record instead of matching keys). Signals that glob `article.*` are untouched — the
    articles are not changing, and each keeps its own `ai_provenance_id` behind the app's per-article
    AI label.
  - Forward-only: the 68 published editions are NOT rewritten. The desks read the new key and fall
    back per category to the old ones, which also covers `lukijoilta` — written by sanomat-desk as
    reader tips arrive by DM, long after the 17:00 fetch, so it keeps its own key.
  - New: `scripts/verify_edition_consolidation.py` (read-only, works off-fleet) checks the key count,
    the raw record, that the status record is ONE owner-held record, and every step's signals.

## [Unreleased] — 2026-07-13

### Added
- **Lukijoilta-deski (`sanomat-desk`) — reader news for (L)AIMEAT Sanomat.** One new DM agent, three
  flows: (1) a daily scheduled **owner interview** ("mitä tänään tapahtui?", photos welcome — same
  schedule→kickoff-marker→DM wiring as social-briefing); (2) **news tips** from any logged-in
  federation user; (3) the **oikaisukanava** (below). Tips append to
  `news.<date>.evening.raw.lukijoilta` in the fetcher's raw shape, so the EXISTING desk-A write loop
  produces the article (new persona **Vilma Vinkki**; tip photos are re-published public and embedded
  as markdown images). Late tips (after 17:30) roll to the next day's edition. New modules:
  `reader_desk.py`; crew `crews/sanomat_desk_crew.py`; chat-command palette + offers entries.
- **Legal screen (`legal_screen.py`) — EXTERNAL material only** (owner's scoping: our own production
  is not screened). One strict-JSON LLM pass against fixed satire-relevant criteria (private persons,
  defamation-as-fact, personal data, image rights, illegal content) at INTAKE — flagged material never
  becomes raw; the sender gets a decline and the owner a dashboard note. An unavailable/unparseable
  screen REJECTS (fail loud, never a silent pass).
- **Oikaisukanava (`corrections.py`) — the formal correction channel.** "OIKAISU: ..." DMs file into
  the PUBLIC index `sanomat.oikaisut.index` (statuses vastaanotettu → aiheeton |
  odottaa-hyvaksyntaa → oikaistu | hylatty). The Lakiosasto arbiter rules with a pompous public
  justification; **aiheeton is final immediately**, oikaistaan is HITL-gated to the owner (public
  content changes only after a human approves) and then published into the next edition's
  `article.oikaisut` (the front-page index auto-includes it). The Sanomat app (v27) renders the
  status list ("Oikaisut ja oikaisupyynnöt"), a "Toimitus palvelee" box, the Lukijoilta/Oikaisut
  category labels + provenance badges, and markdown-image support for tip photos.



### Added
- **Opt-in CrewAI crew memory (`CrewSpec.memory`, OFF by default).** A crew that must REMEMBER across
  runs gets CrewAI's built-in persistent memory: the **embedder cascade** (`embedder_cascade.py`)
  probes **ollama → nvidia-free → qwen** in bias order (the `privacy` default drops the free-but-cloud
  nvidia tier; `EMBEDDER_BIAS`/`CrewSpec.embedder_bias="cost"` promotes it — testers value money over
  privacy), LOGS the tier used, and FAILS LOUD when none is reachable. Storage is scoped
  **owner/agent/principal** under `AIMEAT_HOME/crew_memory/` — a federation DM sender gets a memory of
  their own (`memory_scope="principal"`), never another caller's; `"agent"` = one deliberate shared
  brain; `"session"` = ephemeral. The memory's analysis LLM rides the crew's own `get_llm` chain (never
  the OpenAI default) and is capped at `max_tokens=2048` (an observed gemma4 runaway burned 64k tokens
  ≈ 10 GPU-minutes per encode; now it fails 30× faster into the same use-defaults path). crew-forge is
  memory-aware: the Architect decides `MEMORY: yes/no` per order, `write_and_validate_crew` emits the
  CrewSpec toggle and surfaces the embedder prerequisite (never gates), and the behavioral eval grades it.
- **`pipeline_memory.py` — semantic-memory primitives for the DETERMINISTIC pipelines** (open_store /
  remember / recall / dedup_check / prior_art_block; semantic-only scoring so thresholds hold; loud
  degradation to None — the paper ships even with the embedder host down). Wired across the fleet:
  - **editorial**: recalls its most similar past columns before drafting (continuity — reference by
    date, never rerun an angle) and remembers each published Finnish column;
  - **tidbits** (koodaus/prompt-niksi/matikka): generate → semantic dedup → ONE retry with the
    near-duplicate as a negative example → publish regardless (logged, never a hole in the paper);
  - **news desks**: a resurfacing story gets an "AIEMMIN JULKAISTUA" block and is written as its DELTA;
  - **crew-forge precedent**: every VALID build is remembered as ORDER → DESIGN and similar past builds
    (bar 0.5, live field rating fetched fresh from the reputation keys) are injected into the Architect
    prompt as priors — the forge starts learning from its own field-rated work;
  - **joker v1+v2** ("already told" sets injected + lineups remembered; the A/B stays design-only),
    **social-briefing** (reports deltas vs past digests), **some-listener** (drops CROSS-day resurfaced
    HN stories; same-day rescans stay idempotent).
  - `scripts/backfill_sanomat_memory.py` seeds the stores from the node's published history (read-only
    on the node, idempotent ≥0.97 skip) — 597 historical editorials/sections seeded on the dev box.
- **LOCOMO proof harness (`benchmarks/locomo/`, opt-in, offline-first, $0 on local models).** The
  long-term-conversational-memory benchmark mem0 markets against: mem0-faithful J-score judge
  (categories 1–4), keyword-floor / CrewSpec-memory / mem0 arms on identical models. Sample verdict
  (conv-26, 20 QA, gemma4): **keyword 15% / crewai 40% / mem0 60%** — the embedder buys real recall
  over the floor; mem0 leads via ingest-time fact distillation (n=20, not significant). No further
  runs planned; the harness stays as the reproducible artifact.
- **`local_memory` full-text search (SQLite FTS5).** The durable local tier could only recall by id or
  browse by facets; now an FTS5 index (topic+body+tags, sync triggers, a pre-existing DB migrates
  itself with a one-time rebuild) powers `search()` (BM25 best-first, agent-scoped) and a
  `search_memory` tool every local-memory crew gets. Query syntax is disarmed (an LLM string can't
  break MATCH); a build without FTS5 keeps storage and fails only search, loudly.
- **crew-forge capability catalog + real identities for generated crews** (`forge_catalog.py`): the
  Architect designs against a preflight-checked tool catalog (an unavailable tool is never offered);
  generated crews ship real tags/capabilities/offers/discover instead of Hello-Integration defaults;
  a behavioral eval (`forge_eval.py`) grades orders end-to-end (dry-runs into `.candidates`, never the
  live fleet).
- **agency owns the full ollama lifecycle it participates in.** The setup wizard pulls the **embed
  model** (nomic-embed-text) right after the chat model and `/api/setup/status` reports it — crew
  memory works on a fresh appliance out of the box. Status now distinguishes **installed vs running**:
  not installed → the download step (as before); **installed but not running** (a fresh install's
  first session, or autostart off) → a *Start Ollama* button (`POST /api/ollama/start`) that spawns
  `ollama serve` as an **agency-owned child with a recorded pid**. Appliance **shutdown unloads the
  ollama models** the fleet had loaded (`ollama stop` per model — the 10+ GB of GPU-backed memory
  frees immediately instead of waiting out the keep-alive) and then **stops the ollama server too,
  but ONLY if the agency started it** (the pidfile); a user's own/autostart ollama is never touched.

### Changed
- `CrewSpec.offer` — a crew can pin its offer inline; task-runner registration passes `--mode` so tasks
  auto-activate (no manual "Start this task" in the dashboard).
- The repo `.claude` layer was slimmed on owner order: the mandatory read-the-workspace-on-session-start
  ritual is gone from `CLAUDE.md` (the organism workspace is opt-in, on explicit ask) and the bundled
  agents/skills (convention-reviewer, fleet-doctor, aimeat-sync, release-prep) are removed.

### Fixed
- **Onboarding mode-race safety net**: a task-runner could stick at 4/7 when the daemon read a stale
  `completable=true` mid `mode_set` → `_finish_pending_onboarding` drives the pending api_call steps;
  loopback pool sized for the fleet host.
- `serve_watchdog` must never spawn under pytest (it leaked detached serve daemons onto the machine).
- The LOCOMO mem0 arm neutralizes `OPENROUTER_API_KEY` for local runs — mem0 silently prefers
  OpenRouter over an explicit `openai_base_url` (mem0/llms/openai.py), which sent local model ids to
  OpenRouter and 400'd every add.

## [0.6.0] — 2026-06-22

### Added
- **Event-driven contract agents — workspace-record PUSH instead of idle polling** (requires
  **aimeat-crewai >= 0.7.0**, the platform side of the tunnel-push work). A workspace-contract agent
  now subscribes to its served record spaces and the node PUSHes a `workspace.record` wake over the
  existing per-agent tunnel — so the agent runs its deterministic handler only on a real record (or a
  one-time catch-up scan per space on connect), making **zero periodic node calls** when idle.
  - `CrewSpec.record_spaces` (a list of `{organism_id, ws, space}`, or a 0-arg callable resolved at
    daemon start) + `CrewSpec.on_record(event)` + `listen_for=("records",)`, passed through to
    `run_crew_daemon`. `contract_record_spaces(agent, *contracts)` builds the subscription list from a
    contract's record namespaces × the agent's member workspaces (discovered once).
  - Wired **image-scout**, **image-maker** and **web-researcher** (all three of its contracts —
    research / market-scan / company-research) to records; their idle-poll `idle_hook`s are removed.
    Clock-based hooks (editorial / features / postman-07:00 / workflow-inspector / activity-reporter)
    and the stats-driven feedback-wisdom keep their `idle_hook` — only request-record scanners moved.

### Changed
- **The idle 2-4 Mbit/s tunnel storm is fixed at the root (aimeat-crewai >= 0.7.1).** Prod access logs
  showed ~596 MB over 240 `/v1/connect/tunnel` frames in 5 min — the crew **daemon re-listing tasks
  every poll cycle** (queued/active/stalled, full payloads, ×3), which ride the tunnel as request/response
  frames even when idle. 0.7.1's daemon re-lists **only on a push wake** (+ a rare safety-net) and adds a
  `task.cancelled` push (`/local/cancelled`) so cancellation no longer needs an owner-scope memory scan
  per dispatch. An idle agent on a live tunnel now makes ~zero periodic node calls. (CLI bumped to 1.29.0.)
- On the crew side, `on_record` scopes each scan to the event's **own workspace** (`record_event_targets`
  → `process_*(targets=[(org,ws)])`) instead of re-discovering and re-scanning all member workspaces per
  event; **feedback-wisdom** (whose trigger is a memory key, not a record — so it stays a poll) is now
  conditional (skips the derive/mirror pass when the stats are unchanged), quiet on expected NOT_FOUND/
  ACCESS_DENIED, and polls every 30 min instead of 5; and the reputation rollup's `aimeat_agent_statistics`
  call is quiet on a "no stats yet" NOT_FOUND.
- **Idle traffic trimmed at the source.** The periodic `_auth_alive` probe is **gone** — the 0.7.0
  daemon self-exits on a revoked token (`auth_revoked` push → connector `auth_failed` → exit), and the
  supervisor re-auths on exit (`watchdog.ps1/.sh` treat exit code 2 like 78; the host handles it via
  `SystemExit`). The reputation rollup now reads stats over the **`aimeat_agent_statistics` tunnel tool**
  instead of a direct owner-only GET, and stays conditional (writes only when the score moved). (An
  interim throttle of the probe shipped first, in 0.5.x, then was removed once 0.7.0 landed.)

## [0.5.0] — 2026-06-19 → 2026-06-21

### Added
- **Fleet host — run the WHOLE fleet in ONE Python process (`crewaimeat.fleet_host` / `scripts/start_host.ps1`).**
  One process per crew imports crewai+litellm independently (~150–250 MB each), so a 39-agent fleet costs
  ~8 GB of pure import bloat — absurd for I/O-bound work. The host imports the heavy stack **once** and runs
  each agent as a supervised thread; the work is network-bound, so the GIL is released on every poll/LLM call
  and agents run concurrently. **Measured: ~800 MB for 38 agents (≈20× less RAM); two full fleets — prod +
  a dev clone — fit in ~2 GB together.** Opt-in and additive: the per-process model (`start_fleet`) is
  unchanged and stays the default. A crashed agent is restarted (bounded) without touching the others;
  `--agents a,b,c` runs a subset, `--list` previews. Guards that make CrewAI thread-safe in the host:
  CrewAI's telemetry registers a SIGINT handler (`signal.signal`, main-thread-only) — telemetry is opted out
  and `signal.signal` is a no-op off the main thread; and `reconcile_fleet` no-ops when `AIMEAT_FLEET_HOST`
  is set so crew-forge can't spawn a shadow per-process fleet inside the host.
- **TUI: a live Test tab, an expanded Config tab, and a per-agent model picker.** **Test** (`t`) fires a REAL
  task at the selected running agent and polls its deliverable — exercising the live daemon, its real model
  and the tunnel — and shows the agent's own “How to task me” hint (so a contract agent that wants a request
  record, not a free-text brief, says so). **Config** now also shows the agent's offers, contract input/output
  spaces + schema field names, curated tags/capabilities, the workflows it has a step in, and any pinned model
  override. **Model picker** (`m`) lists every model from `llm_providers.json`, pins one agent to it
  (`<AIMEAT_HOME>/llm_overrides.json`, honored first by `get_llm`) and restarts the agent.
- **TUI host-awareness.** The host heartbeats `logs/.host_status.json`; `fleet_state` reads it and shows
  host-threaded agents as `running` with **`host`** in the wd/dae cell and **`host pid N (K threaded)`** in the
  status bar — so the TUI works whether the fleet runs per-process or in the host.
- **`register_fleet` — one-command mass registration against a SECOND node** (`scripts/register_fleet.py`,
  `forge.register_fleet(owner, url)`). Registers every crew (or `--agents` subset) as a task-runner against a
  node, surfacing each device-approval code — the way to stand the same fleet up on a local dev node from a
  separate clone (isolated `AIMEAT_HOME`/serve/logs/locks).
- **Quality tooling — Ruff, pre-commit, CI, and an architecture map.** `[tool.ruff]` (lint + format, line-length
  120) wired into a `.pre-commit-config.yaml` and a GitHub Actions workflow (`ruff` + `pytest`); **`ARCHITECTURE.md`**
  documents the techstack, component map (scaffold / crews / contracts / pipelines / TUI), the scaffold's
  lifecycle, fleet topology, and where to add things.

### Changed
- **`start_fleet` / `terminate_fleet` default to the fleet host.** `start_fleet.ps1`/`.sh` now bring up
  the memory-light host (every agent threaded in one process) instead of one watchdog+daemon per crew;
  `terminate_fleet` also stops the host process (tree-killed, so its venv-shim → c:\python child goes
  too). The legacy per-process model is still available directly: `watchdog.ps1 crews/crew_forge_crew.py`.
- **Repo-ROOT-scoped process detection.** `forge._is_running_file`, the TUI's process scan, and
  `terminate_fleet.ps1` now match this checkout's root (with a trailing-separator boundary so `crewfive`
  can't match `crewfive-dev`), so a **sibling clone** — e.g. a memory-light dev fleet beside prod — is never
  mistaken for ours: each reconciles, monitors and terminates independently. (Without this, a dev clone's
  reconcile saw the prod fleet's identically-named processes and launched nothing, leaving every agent stuck
  at onboarding 1/7.)

### Fixed
- **Survive a transient serve-tunnel drop instead of losing work.** The 06-20 Sanomat “partial” edition: the
  shared serve tunnel dropped mid-run and `write_pipeline` failed SILENT — a failed memory read looked like
  empty raw, so 7 article categories were dropped (their raw was intact) and a written article was lost when
  its publish hit the dead tunnel. Now `_aimeat_call` retries transient TRANSPORT failures (tunnel
  reconnecting / dropped connection / 5xx) with backoff (tool-level errors like NOT_FOUND are not retried, so
  “not found yet” polls stay cheap); `write_pipeline` distinguishes a failed read from genuinely-empty raw
  (`RawReadError`) and raises `WriteIncomplete` so the step goes RED and is retried — never a silent partial;
  `write-a`/`write-b` gained a step `retry`.
- **Quiet expected workspace probes.** A contract agent's idle poll scans organisms via `member_workspaces`,
  and offers read a fixed golden-sample workspace on every start; on a node that doesn't have those orgs
  (e.g. a dev node) these returned “not an active member” / “organism not found” and logged loudly every
  cycle. `_aimeat_call` gained a `quiet` flag for these EXPECTED probe failures; the org scan and the sample
  read use it (a real problem still surfaces through the agent's own deliverable).

## [0.4.0] — 2026-06-15 → 2026-06-18

### Added
- **Zero-infra web search (DuckDuckGo fallback).** New `crewaimeat.ddg_search.DdgSearchTool` queries
  DuckDuckGo directly via `ddgs` — no API key, no server, no Docker — emitting the exact same numbered
  title/URL/snippet block as the SearXNG tool, so crews need no changes. `crew._web_tools()` now
  auto-selects: `USE_TAVILY` → Tavily; `WEB_SEARCH=searxng|ddg|tavily` forces a backend; a reachable
  `SEARXNG_URL` (cached 1.5 s probe) → SearXNG; otherwise → DuckDuckGo. A self-hosted SearXNG is used
  transparently when present (dev fleet), while a bundled desktop install with nothing running falls
  back to DuckDuckGo automatically — zero configuration. Adds `ddgs>=6.0`.
- **research-crew reads full article bodies.** The Researcher agent in `research_crew.py` now carries
  `fetch_article_text` (trafilatura main-text extraction + crash-safe subprocess, Playwright fallback)
  alongside web search, and its task instructs the search → fetch-full-text → conclude chain. Findings
  are grounded in real article bodies instead of one-line search snippets. Verified end-to-end on a
  local gemma4 model: it correctly chained `web_search` → `fetch_article_text` (105k chars extracted).
- **Per-repo connector isolation (`AIMEAT_HOME`).** The connector home holding `serve.json`, tokens and
  agent configs is now resolved per-repo — `AIMEAT_HOME` (env wins) → else `<cwd>/.aimeat` — via
  `crewaimeat._home.aimeat_home()`, and the fleet pins `AIMEAT_HOME=<repo>/.aimeat` in every entrypoint
  (`start_fleet`/`serve_watchdog`/`watchdog` → inherited by crew-forge → every detached crew). All
  processes share ONE `serve.json` regardless of cwd, fully isolated from other projects' fleets (no global
  `~/.aimeat` collision). Requires `aimeat-crewai>=0.6.0`.
- **Curated fleet identity registry (`src/crewaimeat/fleet_identity.py`).** Central per-agent `tags`
  (charset-safe `[a-z0-9._-]`) + specific `capabilities` {technical, domain, languages}; the scaffold sets
  tags and reports capabilities on every start. A crew may override inline via `CrewSpec.tags`/`.capabilities`.
- **Offers: golden samples, JSON-shaped output, `dependsOn`, per-offer tagging.** Offer deliverables are
  tagged `offer:<id>`; tests cover golden samples, JSON shape, `dependsOn` and per-offer tags.
- **Bilingual TUI chrome (en/fi)** in `crewaimeat-tui`.
- **Content pipelines** — deterministic space-weather article writing + fetch pipeline; Finnish content
  generation with native style and agent-specific parameters.

### Changed
- **Home-scoped serve dedup + termination.** `serve_guard` dedup and `terminate_fleet` are scoped to this
  repo's `AIMEAT_HOME`, so they never reap or kill another home's serve daemons / fleet processes.
- **Exclusive supervisor lock** in the serve-watchdog prevents multiple supervisor instances.
- Crews re-declare their services on every start (idempotent).

### Fixed
- **Linux fleet entrypoints reach parity with Windows.** `start_fleet.sh` now pins `AIMEAT_HOME`,
  pre-starts the shared serve daemon (`ensure_serve.py`) and launches a serve-daemon supervisor before
  crew-forge; `watchdog.sh` pins `AIMEAT_HOME` so a standalone crew shares the fleet's serve.json/tokens;
  new `serve_watchdog.sh` ports the supervisor. Without these a Linux self-host crashed every crew with
  `AimeatServeError: No live serve daemon found … auto_start=False` (no daemon pre-started), and with
  0.6.0's per-directory home it resolved `<cwd>/.aimeat` instead of where the tokens live.

## [0.3.0] — 2026-06-13 → 2026-06-15

### Added
- **Fleet TUI — a lazydocker-style terminal monitor + manager (`crewaimeat-tui`).** A cross-platform
  (Windows/Linux) Textual app — the interactive successor to `scripts/view_fleet.ps1` — to watch and drive
  the whole fleet from one screen. `src/crewaimeat/tui/`:
  - **`fleet_state.py`** — the pure, testable data layer: merges the on-disk crew roster, the live process
    table (watchdog/daemon counts), the lock files, `serve.json`, and one read-only `aimeat_agents_list`
    into a `FleetSnapshot`. Status taxonomy extends view_fleet's (`running` / `down` / `orphan` /
    `DUPLICATE` / `zombie`) with **`stale-heartbeat`** — locally up but the node's `last_seen` is old (the
    "connector up, daemon not polling" case).
  - **`app.py` + `render.py`** — the Textual UI: a status bar, an agent table (color-coded status), and a
    detail pane with **Overview / Config / Logs tabs** (`o`/`c`/`l`). Overview shows the basics + the agent's
    README; Config shows the LLM profile + ordered provider→model chain + offer/workflow-compat counts; Logs
    tails the watchdog log. Two refresh tiers run off the UI thread: LOCAL (~2 s, no network) and NODE
    (~13 s, one cached `agents_list` call) — never a tight-loop AIMEAT call.
  - **`versions.py`** — installed vs latest for `aimeat-crewai` (PyPI) and the `aimeat` CLI (npm), with an
    update flag; fetched off-thread + cached.
  - **`agent_meta.py`** — per-agent enrichment, all LOCAL: the LLM routing chain (`llm_providers.json`), the
    offer/workflow-compatibility counts, and the crew's README (FIGLET banner reduced to plain text).
  - **`actions.py`** — fleet control behind confirm modals, off the UI thread: start/stop/restart a selected
    crew (`s`/`x`/`r`), start/stop/restart the whole fleet (`S`/`X`/`R`), re-auth (`a`), reap stray serve
    daemons (`d`). Every mutating action is safety-routed (stop kills watchdog-then-daemon by crew filename
    only — never the serve daemon; fleet stop uses `terminate_fleet.ps1`; reap uses `ensure_single_serve`).
  - Optional `[tui]` extra (`textual>=0.60`); the `crewaimeat-tui` entry point. Plan: `docs/internal/tui-plan.md`.
- **`forge.stop_crew` / `forge.recycle_crew`** — a real stop (kill the watchdog FIRST so it cannot respawn,
  then the daemon; matched by crew filename, so the serve daemon is never touched) and a true restart
  (stop → relaunch). Plain `start_crew` / `reauth` twins of the `@tool`-wrapped versions so code/the TUI can
  call them (a `@tool` object is not callable).
- **Single-serve invariant** (`src/crewaimeat/serve_guard.py`) — `ensure_single_serve()`: a cross-process
  lock around the check→spawn plus a dedup pass that reaps any serve daemon `serve.json` does not point at.
  Two daemons stole each other's tunnels (a reconnect storm) and dispatched tasks timed out silently — the
  "(L)AIMEAT Sanomat just didn't update, no error" failure. `scripts/ensure_serve.py` + the serve-watchdog
  now go through it.
- **postman durable mail dedup** (`mail_contract.process_mail`) — a per-machine sent-marker
  (`logs/.postman_mail_sent_runs.json`): a mail this machine already delivered is never re-sent, even when
  the workspace record's `done` write does not stick (a cross-agent settle / stale read). Fixes the
  "Market scan re-sent on every fleet start" bug.

## [0.2.0] — 2026-06-04 → 2026-06-13

### Added
- **Agent Workflows — chained scheduled pipelines with per-step health (crew-side reference + the live
  Sanomat migration).** A *workflow* is a declared, ordered set of steps with ONE schedule trigger and
  per-step two-sided **signals** — `required_to_function` (the consumer's input gate, checked before a step
  dispatches) and `success_signal` (the producer's output contract, checked after) — so the owner sees "did
  the step PRODUCE", not just "did it fire". `src/crewaimeat/workflow_spec.py` (the descriptor + a recursive
  signal evaluator: `exists`/`nonempty`/`count_nonempty`/`json_valid`/`json_field`, composites
  `all`/`any`/`when-then`, owner-scope memory reads, `check_workflow` test-run, `node_definition()` that emits
  the node `aimeat_workflow_save` payload), `workflow_inspector.py` + `crews/workflow_inspector_crew.py` (the
  three-tier diagnose/auto-repair/escalate handler), and `tests/test_workflow_spec.py`. The **(L)AIMEAT
  Sanomat 6→1 migration is live**: the six per-agent evening crons are replaced by one
  `laimeat-sanomat-evening` workflow (fetch → write-a/write-b → features/editorial, + space-weather), signals
  inherited from each stage agent's offer; reversible cutover (old schedules disabled, not deleted). First
  full run all-green 2026-06-13. The node owns the deterministic engine + signal evaluation; crewaimeat ships
  the descriptor/reference + the inspector. Node-engine spec + fix specs published to the AIMEAT Development
  workspace.
- **Agent Offers surface** (`src/crewaimeat/offers.py`) — each agent advertises what it does as machine-
  readable **offers**: derived deterministically from the workspace CONTRACTs (requirements / consequences /
  `deliverable.location` / repeatability / verification) plus authored constants for the task-runner crews,
  published via `PUT /v1/agents/:name/offers`. Offers also carry the workflow **signals** + `deliverableKey`
  (what makes an agent "workflow-compatible"), and the crews resolve **offer tasks** structurally (OFFER TASK
  SHAPE / `scope.offer_id`). Samples are a real excerpt of the agent's latest deliverable, never invented.
- **Connector forward tunnel** (aimeat 1.23.0 / aimeat-crewai 0.4.0) — `_aimeat_call` rides ONE shared
  loopback `aimeat connect serve --http` daemon (push task delivery, ~150 ms warm vs subprocess-seconds);
  64 connector processes → 2. `start_fleet.ps1` pre-starts the daemon once (`scripts/ensure_serve.py`).
- **Serve-daemon supervisor** (`src/crewaimeat/serve_watchdog.py` + `scripts/serve_watchdog.ps1`) — the shared
  tunnel daemon was an **unwatched single point of failure**; the supervisor calls the idempotent
  `ensure_serve` on a timer so a crashed daemon comes back in seconds and is never double-spawned. start_fleet
  launches it detached; terminate_fleet stops it first.
- **Native-crash isolation for web extraction** (`src/crewaimeat/_extract_worker.py`) — trafilatura → lxml →
  libxml2 can hard-kill the process with a Windows native fast-fail (exit `0xC0000409`,
  STATUS_STACK_BUFFER_OVERRUN, incl. at interpreter shutdown) on a malformed page — uncatchable from Python,
  and it took down the long-lived news-fetcher daemon. Extraction now runs in a **throwaway subprocess**
  (`article_extract._isolated_extract` → `python -m crewaimeat._extract_worker --url|--html`): a crash kills
  only the worker, the daemon survives and skips that one URL. stdout-first so a crash *after* the text was
  written still keeps it; UTF-8 in / ASCII-safe out.
- **`web-researcher` market + company research contracts** — `market-scan` (parameterized competitor/market
  analysis: who plays, where they advertise, how to sell against them; recurring, mailed) and
  `company-research` (Finnish company profiles: PRH/YTJ official XBRL financials first, then finder.fi charts
  via Playwright + vision), chained off the market scan.
- **`postman` + the 07:00 morning report** — an email-out workspace contract (SMTP, owner allowlist) that
  delivers a daily report (insights + action points + competitor watch), with a generic `extra-sections` hook
  other contracts append to, and the "Grok loop" (prompt in the mail, reply ingested back to the radar).
- **`image-scout`** — a moodboard contract: SearXNG image search → vision-curated gallery documents (subject/
  style/colors/relevance), uploaded via the presigned storage flow (binary never base64s through MCP).
- **Per-crew LLM routing (`llm_providers.json` profiles)** — `get_llm(agent_name=...)` now picks a named
  provider **profile** per crew: `{"profiles": {"content": {...}, "coding": {...}}, "default": "content",
  "crews": {"aimeat-app-builder": "coding", ...}}`. So content crews (news/editorial/features) route to
  **grok** and code/app crews (app-builder, conductor, cortex-fixer, realtime-builder, web-tester, crew-forge,
  …) route to a **non-grok coder** — grok is strong at prose, weak at code. The scaffold passes
  `spec.agent_name` when building each crew's `ctx.llm`; the deterministic content pipelines call `get_llm()`
  with no agent and so use `default`. The old flat `{"providers": [...]}` format still works (one chain for
  all). See `llm_providers.example.json`.
- **Deterministic content pipeline** — the CrewAI crews left deterministic steps to the LLM (whether to run
  trafilatura, which categories to write, copy-vs-rewrite the editorial) and grok skipped them → stub
  RSS-snippet raw, skipped/empty articles, a polite "Päätoimittaja" clobber of the gonzo editorial. Rewrote
  fetch/write/features/editorial as CODE orchestration (grok only writes prose):
  `fetch_pipeline` (curated feeds + SearXNG + ALWAYS trafilatura → rich raw),
  `write_pipeline` (code loop, a full article per category from the raw — no skips),
  `features_pipeline` (koodaus/prompt-niksi/matikka + parsed-and-validated quiz JSON),
  `editorial_pipeline` (gonzo S.J. editorial stored VERBATIM + deterministic `index_frontpage_auto` with
  per-article source counts — no publisher clobber). The news-fetcher / news-writer(+b) / editorial-writer /
  daily-features-writer crews are now thin wrappers that resolve the target date+edition and call one tool.
  Also: grok-4.3 primary via litellm-xai, curated RSS feed registry (`feed_sources.py`), per-article source
  counts + provenance badges in the newspaper, once-daily evening (18:00) schedule.
- **Automated test floor** (`tests/`, run with `uv run pytest`) — the first test suite in the repo.
  Deterministic, no LLM, no network: pure-function tests for the scaffold publish/verify path; a
  per-crew `build_domain` contract across all 27 crews (returns agents+tasks, in-crew agents, context
  chaining, **`ctx.prompt` is injected**, no delegation, `max_iter` is a sane backstop); the SYS-1
  completion-gate + auto-revert; and the reusable guardrails. See `tests/README.md`.
- **`crews/_guardrails.py`** — reusable, LLM-free task guardrails (fence-stripping JSON validation,
  required-field, 1–10 score, source-URL presence) for wiring onto prose-only task contracts.
- **`CrewSpec.require_verify_pass`** (default `False`) — **SYS-1**: for build/SDLC crews that run the app
  verify gates, gate task **completion** on the gates' deterministic `{ok}` outcome (not the agent's
  self-report). A build that failed a gate — or never ran one — is **failed** (`aimeat_task_fail`)
  instead of being marked `done` "green". Piloted on `aimeat-cortex-fixer` and `aimeat-realtime-builder`.
- **`CrewSpec.auto_revert_on_fail`** (default `False`) — SYS-1 live rollback: when set *with*
  `require_verify_pass`, a gate-fail also restores each app the run published to its pre-run last-good
  version (`author_tool.revert_apps_to_baseline`), re-publishing the prior version. Kept a **separate**
  opt-in from the (status-only) gate so the outward-facing live rollback is enabled deliberately, per
  crew. Off everywhere by default.
- **`AIMEAT_AGENT_MAX_EXECUTION_TIME`** env (default off) — an optional per-agent wall-clock bound that
  stops a *stuck* run without truncating a long-but-progressing build (safer than lowering `max_iter`).
- **`OPENROUTER_FALLBACK_MODELS`** env (default off) — a comma-separated **model-fallback chain** passed to
  OpenRouter as its `models` array (via litellm `extra_body`). OpenRouter tries each id IN ORDER and skips
  one that errors — **including a provider `400`** (verified against a cloaked/"alpha" model whose upstream
  went down). Keeps the fleet running when the primary model dies, and auto-resumes the primary if it
  recovers. E.g. `openai/gpt-oss-120b:free,openai/gpt-oss-20b:free,openrouter/owl-alpha`.
- **Multi-provider LLM routing (`llm_providers.json`, OpenClaw-style)** — a provider + model **priority
  chain**: `get_llm` tries providers in order and each provider's models in order, falling through on ANY
  error **across providers** (e.g. OpenRouter free → local **Ollama** → xAI). Each model carries its
  **context window**, and the chain sizes prompts to the *smallest* window so a 32k local model is never
  over-filled behind a 128k one. Types: `openrouter`, `ollama` (local, keyless), `xai`, `openai`, `generic`;
  a provider whose key env is missing is skipped (not fatal). `MultiProviderLLM` is **composition** over
  CrewAI's `LLM` (a `BaseLLM` subclass — CrewAI's `LLM` is a factory that re-dispatches subclasses). The env
  path (`OPENROUTER_MODEL` + `OPENROUTER_FALLBACK_MODELS`) still works when no config file is present.
  Gitignored; see `llm_providers.example.json`. Born from owl-alpha's outage: free models needed prioritising
  and a local fallback.
- **`scripts/check_models.py`** — a **model-capability check**: runs a battery (completion, JSON output, and a
  real SearXNG **search-crew**) against the models in `llm_providers.json` (or `--models a,b,c`) and prints a
  scorecard of which can actually drive crewaimeat. Surfaced the real fetch failure — weak models build
  garbage search queries (e.g. putting the date/edition in the query) and return nothing — so a model is
  vetted before the fleet trusts it. `--quick` skips the slow search test.
- **`revert_app` / `list_app_versions`** author tools + a per-run rollback **baseline** recorded by
  `publish_app`, so a crew (or the scaffold) can restore a prior working app version.
- **New crew `aimeat-app-designer`** — the SDLC "Web Designer": re-skins a functionally-ready app
  (Tailwind/DaisyUI + Motion One) in place, presentation-only, with `verify_interaction` as the
  regression gate.
- **Docs**: `docs/aimeat-guides/crewairesearch/` (researched CrewAI best-practices guides) and
  `docs/aimeat-guides/nextgeneration/` (an audit of this scaffold + 27 crews against those guides, with a
  prioritized roadmap and ready-to-run Claude Code eval prompts), plus an AIMEAT API request doc for the
  cortex/extension upsert (now delivered — see below).
- **`startup.prompt.md`** — a paste-into-Claude-Code/Copilot **runbook** that onboards a fresh clone
  end-to-end: it asks only what it can't know (which AIMEAT node — `aimeat.io` or self-hosted — the owner
  account, the model key), then installs, registers + approves the agents, starts the fleet, and teaches the
  essentials of working with AIMEAT. `README.md` now leads with it.
- **`fetch_article_text` author tool** (`src/crewaimeat/article_extract.py`) — full article-text extraction
  (**trafilatura** primary, Playwright-render fallback) with **top-N domain-diverse** URL selection, wired
  into `news-fetcher` so writers work from real article bodies, not 1-line search snippets.
- **Content pipeline greatly expanded** (the `(L)AIMEAT Sanomat` newspaper): **21 news sections, each with a
  named persona**, and **`news-writer` split into two parallel desks** (`news-writer` + new
  **`news-writer-b`**, ~12 agents each) so the write stage stays fast. New **`daily-features-writer`** crew
  (päivän koodausosio / prompt-niksinurkka / matematiikkahetki + an **interactive uutisvisa** generated from
  the day's news) and **`space-weather-writer`** (avaruussää article from NOAA/NASA). Newspaper widgets:
  Finland-oriented **moon phase**, **Sää tänään + huomenna** (Open-Meteo, CORS, incl. FMI HARMONIE), avaruussää
  images (NOAA SWPC + NASA SDO), **nimipäivät** from a shared public `almanac.namedays` key, per-article
  **🔊 Puhu** (Web-Speech TTS), the interactive quiz, and a **päivävalitsin** edition navigator that scales to
  many editions. Daily schedules run the whole thing twice a day autonomously (aamu/ilta).

### Changed
- **`install_cortex` / `install_extension`** now redeploy via the new idempotent **`PUT /v1/cortex/{name}`
  / `PUT /v1/extensions/{name}`** upsert (shipped on the AIMEAT node 2026-06-05) instead of
  `deactivate → DELETE → re-POST`. This removes the brief live outage and the cortex-quota churn on every
  redeploy. (An interim byte-compare "skip redeploy if unchanged" guard was added then retired once PUT
  landed — PUT is idempotent server-side.)
- **`ask_owner`** option parsing is robust: JSON array first (an option may contain commas), then
  `|`-delimited, then comma — fixing options like `"Text only (date, title, body)"` shattering into three.
- **`workflow._dispatch_one`** retries subtask creation 3× (with backoff) under connector load, instead of
  forging a redundant crew over a transient node blip.
- **Crew prompt hardening** to make build loops converge (the real fix for hit `max_iter` caps):
  `aimeat-app-builder` (exact-id selector discipline; reuse libs, prefer no cortex), `aimeat-cortex-fixer`
  (read extension-owned data from `ext:<ext>`; mandatory deploy **and** verify), `aimeat-realtime-builder`
  (the canonical realtime recipe: token → find-or-create room → presence from the `joined` event).

### Fixed
- **Durable per-machine run markers** (`src/crewaimeat/local_marks.py`) — a fleet restart could re-fire a
  contract scan that had already run (the market-scan "6 mails in one day" bug); markers now persist per
  machine so a restart can't re-trigger a completed scan.
- **Contract-agent runaway guard** — an idle-hook contract agent that deduped on a just-written status could
  re-process a request hundreds of times under read-after-write lag; added a per-run processed-set + per-run
  cap + output-existence dedup (never trust a status you just wrote back).
- **Offers**: deliverable samples are real multi-line Markdown (flattening made the leading `#` swallow the
  whole sample); offer tasks resolve structurally instead of drifting to a guessed target.
- **`daily-features-writer`** never fabricates the news quiz — it validates the quiz JSON and **skips** (loud)
  rather than writing a placeholder when too few articles are readable; **`editorial-writer`** has a
  self-healing guard for the evening edition. Both generalised by the workflow inspector.
- **Single-spawner discipline** — only `start_fleet` starts the shared serve daemon (crews attach, never
  spawn), preventing the multi-daemon "tunnel-stealing" storms; `start_fleet.ps1`'s fragile inline
  `python -c` step moved to `scripts/ensure_serve.py` (a quoting edge case raised a SyntaxError and aborted
  the start).
- **`news_writer`** — the three category-writer agents had **no `tools=`** yet their tasks instruct
  `write_memory(...)`, so articles never reached memory. Added `make_memory_tools` to all three.
- **`finnish_corporate_researcher`** — the synthesis report header was a non-f-string, so it printed the
  literal `{ctx.today}` / `{ctx.prompt}`. Now interpolated (clean date + the real query).
- **UTF-8 read fix** (`author_tool`) — all app/lib content reads (`read_app_source`, `revert_app`,
  `read_app_template`, `read_node_api`) force UTF-8; `requests`' Latin-1 default for `text/html` was
  corrupting Scandinavian text (`ä`→`Ã¤`) on every read-then-republish.
- **Newspaper view counter** — rewritten from one-key-per-view (which hit the `/v1/mm` **100-keys-per-set**
  cap and started 400-ing) to a **per-edition counter** (read → +1 → overwrite); historical views migrated,
  counts preserved.
- **`index_frontpage` dedups by concrete `(gaii, key)`** — the old logical-slot key drifted when `kind`
  varied between two editorial runs, so every article got a second front-page entry ("tuplauutiset"). The
  public viewer also dedups client-side as a belt-and-suspenders.

### Notes
- The **`max_iter` audit recommendation was reversed by field data**: `max_iter` is a justified backstop
  (it fires on non-convergent re-authoring loops, not runaways), so the test floor no longer pressures
  lowering it. The real runaway levers are prompt convergence, verify-gated completion + auto-revert, and
  the optional wall-clock bound. See `docs/aimeat-guides/nextgeneration/04-general-improvement-roadmap.md`.
- Still open on the AIMEAT side (they flagged it): `generator-registration.ts` loses cortex lib files on a
  *generator* re-deploy (cascade-delete then recreate without re-writing libs) — a separate path from the
  HTTP routes that were fixed.
