---
name: crewaimeat-release
description: >-
  How a release of this repository is prepared so that nothing in it is old: crewaimeat (tag v*) and the
  desktop app aimeat-agency (tag agency-v*). Runs a script that compares every shipped part with its newest
  release (connector, Python lock, Rust crates, Tauri, the Node in the installer, GitHub actions), then the
  version places, the changelog, the tests, the installer proof and the security register. Use when the owner
  asks for a release, asks whether something is up to date, or says a shipped version is old.
license: MIT
metadata:
  version: "1.0.0"
  audience: maintainer
---

# Releasing crewaimeat and aimeat-agency

The owner asked for this on 2026-12-22: the desktop app showed connector 4.7.0 when 4.9.0 was out, three
days after its release. Whenever something is released, everything it carries is updated and the newest
packages are looked up. The look-up is a script, because a list that a person remembers is how it got old.

**The tag and the publish are the owner's.** You make `main` releasable and say so. You never push a tag,
start a CI build or publish a release unless the owner asks for that step in so many words.

Work in a worktree of your own on `main`'s newest commit. The main checkout runs the live fleet: no
`uv run`, no `uv sync` and no pull there.

## 1. Look

```
.venv/Scripts/python.exe skills/crewaimeat-release/scripts/release_check.py
```

Five seconds, read-only. What each word asks of you:

| Word | Do |
|---|---|
| `ok` | nothing |
| `BEHIND` | update it now, in this session (section 2) |
| `MAJOR` | read its change notes. Take it when it closes an advisory or something needs it; else name it to the owner as left |
| `WRONG` | fix it: a red CI, an advisory with a fixed version, version places that differ |
| `NO FIX YET` | an advisory nobody has fixed: say whether our code reaches the part it is about |
| `NOT CHECKED` | the look-up failed. Find out why and look again; it is not "fine" |

A release starts from `0 to do`. Run it again at the end: new versions come out during a long session.

## 2. Update

- **Connector pin:** `crewaimeat connector --bump-pin`. The installer takes npm's newest at its build, and an
  installed app follows npm by itself (`aimeatagency/connector_update.py`), so no app release is needed for it.
- **Python lock:** `uv lock --upgrade --dry-run` in a scratch copy first. Read the REMOVED packages and grep for
  their imports: crewai 1.15.53 dropped pdfplumber and with it Pillow, and no test went red. A playwright
  bump needs its own Chromium. A crewai bump: compare the request body, old against new, on a local fake endpoint.
- **Rust:** `cargo update` in `aimeat-agency/src-tauri`, then `cargo check --locked`. In Git Bash put
  `/c/ProgramData/mingw64/mingw64/bin` first in PATH, or gcc stops with exit 1 and no message. The check needs
  `binaries/uv-<host triple>.exe` and a file in each `resources/` folder: do it in a scratch copy of the folder.
- **Tauri CLI:** `pnpm update --lockfile-only` in `aimeat-agency`.
- **Node in the installer:** `$ver` in `.github/workflows/release-agency.yml`, the newest of the same major.
- **GitHub actions:** the full commit of the new tag, with the version in the comment.

## 3. Version and words

- **aimeat-agency:** five places hold one version: `package.json`, `src-tauri/tauri.conf.json`,
  `src-tauri/Cargo.toml`, `src-tauri/Cargo.lock`, and `VERSION` in `src/crewaimeat/aimeatagency/app.py`.
- **crewaimeat:** `pyproject.toml` (and the lock's own row for it).
- `CHANGELOG.md` names the version and says what a person notices. `aimeat-agency/README.md` names the
  current version and still describes the app truthfully: read it, do not only change the number.
- The app's own words, Finnish and English, if a screen changed.

## 4. Prove

1. `ruff check`, `ruff format --check`, `crewaimeat doctor --strict`.
2. The offline suite in six parallel pytest processes, each with its own `--basetemp` and
   `CREWAIMEAT_TEST_FAILURE_LOG`, the files given as `@list.txt` (a file name on the command line that says
   serve and connect turns a process test red). The live suites in four, with `AIMEAT_PROTOCOL_DIR` set. A
   skipped test is named in the report.
3. For the desktop app, on a throwaway local node and never on aimeat.io: connect the computer, make an agent,
   approve it, let it run once, and look at the pages in a browser in both languages. **Do it in the built
   `aimeat-agency.exe`, not in a cockpit started by hand:** 2.2.0 was proven with hand-given paths and could not
   connect one computer (2026-12-22). `scripts/drive_agency_app.py` says how to build a test copy and clicks
   through its window beside the person's own open app.
   Then **close it and open it again**, three times: as it is, with the connection program slowed by more than
   a minute, and with its first two starts failing (put a sleep, then an exit 1, in front of the test copy's
   `aimeat.js` when its arguments hold `serve`). And stop that program while the app is open. Each time the
   page says what happens and the connection opens by itself: 2.2.1 passed the first connection and left the
   owner with "the connection service does not answer" at the second start, on a busy computer (2026-12-23).
4. After the push: CI, CodeQL and Scorecard green on that commit.
5. The installer itself is built and installed by `release-agency.yml` on Windows. It runs on the tag, before
   anything is published. A run by hand (`workflow_dispatch`) is a CI build: it needs the owner's word.
6. For a crewaimeat release, **build the package from a clean clone** (`uv build`), install the wheel in a new
   environment and import it. Tests run from an editable checkout, which hides a package that cannot be built:
   no wheel could be made before 0.11.0 (2026-12-30).
7. **Every model id the guides and `new-crew` name is in OpenRouter's list today**
   (`https://openrouter.ai/api/v1/models`). `owl-alpha` and `gpt-oss-120b:free` were recommended to new users
   after both had been withdrawn (2026-12-30). A retired id in the routing files is reported to the owner and
   never replaced: which model runs is theirs.

## 5. Tell the others

- A lock change that reached `main`: in the same session `component_set` on `crewaimeat` in the
  tietoturvakartta app with every `name = version`, then `cve_scan` with `dry` first. Else the daily security
  round reopens advisories that are already fixed.
- A skill that is also in the owner's registry changed (`skills/README.md` says which): publish it there again.
  This one stays in the repository: it works only here.

## 6. Hand over

Tell the owner, in Finnish and in this order: what is new for a person who uses it, that `main` is green at
which commit, what was left and why, and the one thing that is theirs. For the app that is the tag:

```
git tag agency-v<version> <commit> && git push origin agency-v<version>
```

**`v*` releases are never GitHub's Latest.** Installed apps look for their update at `releases/latest`, so a
crewaimeat release is made with `gh release create v<version> --verify-tag --latest=false`. Afterwards the
script's `GitHub Latest` row must still name an `agency-v*` tag.

When something in a release went wrong that this page did not stop, add the line here, and a row to the script
if code can see it.
