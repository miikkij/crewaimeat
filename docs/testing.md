# Verification

Use an isolated checkout with its own virtual environment:

```powershell
uv sync --frozen --group dev
uv run ruff format --check src tests crews
uv run ruff check src tests crews
uv run pytest --ignore-glob="*_live.py"     # the offline floor
uv run pytest tests/*_live.py               # the live suites (need an aimeat-protocol checkout, below)
uv run crewaimeat doctor --strict
```

For the tests that drive real tools, install them once: `uv run playwright install chromium` (the
fenced browser and the app verify gates) and ffmpeg + ffprobe on `PATH` (the stream recorder). A test
whose tool is missing skips locally; in CI it runs.

## What CI runs

`.github/workflows/ci.yml` has two jobs.

- **quality** (Ubuntu and Windows): installs Chromium and ffmpeg, then ruff format, ruff lint, the
  offline floor (`pytest --ignore-glob="*_live.py"`) and `crewaimeat doctor --strict`.
- **live** (Ubuntu): checks out aimeat-protocol's `main` (public, and what production deploys),
  installs it with pnpm, and runs `tests/*_live.py` against a real node started from that source on
  SQLite, with a real serve daemon and real refusals. A change on the node that breaks crewaimeat shows
  here on the next push.

Both jobs set `CREWAIMEAT_SKIP_LOCK=1`: a skip that [tests/skip-allowlist.json](../tests/skip-allowlist.json)
does not name fails the run. A new skip therefore arrives as an edit of that file, with its reason,
where a reviewer sees it; an entry that skipped nowhere is named at the end of the run so the list can
shrink. Until 2026-11-01 a green run skipped 76 tests, the live suites among them, and one of those
hid a production fault for three weeks.

Every failure is one JSON line in `logs/test-failures.jsonl` (`CREWAIMEAT_TEST_FAILURE_LOG` overrides
the path): the test, the phase, the traceback and captured output, the test that ran just before it,
the commit, and the other pytest runs on the machine at the same time. CI uploads the file when a job
fails, so a failure that does not come back can still be read. Both are `tests/run_record.py`.

## The offline floor's isolation

Tests use a temporary `AIMEAT_HOME`, discard inherited API credentials, and construct models with a
dummy key. Socket connections and external DNS fail the test even when application code catches
ordinary exceptions. Structural crew tests explicitly disable optional embedding services; model
behavior tests supply a fake model.

An in-process FastAPI TestClient needs no network exemption. A test that needs more declares it with
a mark, and each mark permits one thing only:

| Mark | Permits |
|---|---|
| `loopback` | a real local server on loopback; external connections stay blocked |
| `local_process` | a Python subprocess on the current interpreter, inheriting the environment and the guard |
| `node_syntax` | only `node --check <file>`, parsing JavaScript without executing it |
| `ffmpeg` | ffmpeg and ffprobe (and the taskkill that ends one), for media tests against a loopback stream |
| `browser` | the driver inside the installed playwright package, for a real Chromium against loopback pages |

The inherited `sitecustomize` guard blocks network and further subprocesses. This is an accidental
I/O guard for trusted tests, not a sandbox for hostile code. Mock connector and model boundaries
explicitly instead of permitting a production node or an installed CLI.

A test of the fenced browser takes both `browser` and `loopback`. `CREWAIMEAT_BROWSER_TEST_HOSTS`
pins a listed host name to this computer, so the fence can be proven against a local page; it is the
machine's environment, which a definition, a page or a model cannot set.

`test_state_reliability.py` covers delayed and concurrent approvals, restart behavior, expiration,
preference migration, latest chat turns, SQLite rollback/closure, and doctor verdict consistency.
`test_runtime_boundaries.py` covers transport recovery, identity refusal, binary reads, failed
publication and completion retries. `test_agent_addressing.py` refuses a new key or route built from
an agent's full identity instead of its name. The rest of the suite covers crew wiring and domain
behavior.

## The live suites

`tests/*_live.py` start a node from an aimeat-protocol checkout: `AIMEAT_PROTOCOL_DIR`, else a sibling
`../aimeat-protocol`, with `pnpm install` done in its `aimeat/` folder. Without one they skip. They
prove what an offline test cannot: that a run the node refuses ends refused and names the call, that
onboarding runs once, that the concierge's proposal lands on the node, and that an agent sees its
owner's own app-tools.

## The doctor

The doctor baseline contains no accepted source findings. Machine-only configuration warnings are
reported separately and cannot be added by `--accept-baseline`. Do not use baseline acceptance to
hide a new route or failure-handling regression. Live doctor checks (`--live`) require an authorized
node and are separate from this offline gate.

## The desktop installer

The desktop workflow builds on relevant pull requests, manual dispatches, and release tags. It runs
`scripts/smoke_agency_installer.ps1` against the NSIS bundle before publishing: silent installation,
a second run that must be refused when Windows says a newer version is installed, packaged source and uv discovery, then the installed program itself with `--self-check` (it provisions the
runtime as a first start does and starts the bundled connector's daemon with a stand-in agent, on the paths
the shell gives), loopback startup, rejected missing token, health and HTML. Provisioning needs
package-network access; the smoke uses a temporary home and does not connect an account or start a
fleet. Last, and only on a CI machine, it runs the uninstaller three times on made-up data: as an update
(data and start-up entry stay), without the box (data stays) and with it (data goes, a linked folder outside
stays). Never run the uninstaller on a computer that has the app: it works on the real
`%LOCALAPPDATA%\aimeat-agency`. Its script is tested on temporary folders in `tests/test_agency_uninstall.py`.

The smoke does not exercise WebView interaction, the updater UI, the tray, the start with the computer or the
uninstaller's own windows. Test those manually when changing the Rust shell or the browser user flow. A copy
beside the real app needs `AIMEAT_AGENCY_PORT`, a `LOCALAPPDATA` and a bundle identifier of its own; on another
port than 8753 it does not touch the start-up entry. Only release tags enable signing and publication.
