# Security: what runs, where to watch, how to respond

This repo carries the same GitHub-native security layer as the AIMEAT platform repo. Everything here
is **advisory**: findings land on the **Security tab** and inform the next fix, and only one thing
blocks a merge (the dependency licence/CVE gate on a pull request). The goal is one pane where every
signal shows up, not a wall that stops work.

## The layers

| Layer | Catches | Reports to | When |
|---|---|---|---|
| **CodeQL** (`.github/workflows/codeql.yml`) | bugs and injection in our Python and our workflows (default query suite) | Code scanning | every push/PR to main, weekly Mon 04:41 |
| **Dependency review** (`dependency-review.yml`) | a new dependency with a high-severity CVE or a GPL/AGPL licence | fails the PR | every PR |
| **OSSF Scorecard** (`scorecard.yml`) | supply-chain posture: unpinned actions, over-broad workflow scopes, missing branch protection | Code scanning + OSSF dashboard | weekly Mon 05:20, push to main |
| **Dependabot alerts** | known CVEs in `uv.lock` (pip) and `Cargo.lock` (the Tauri app) | Dependabot | continuously |
| **Secret scanning + push protection** | a committed credential — and it blocks the push that would add one | Secret scanning | on every push |
| **Private vulnerability reporting** | an outside report, privately (see `SECURITY.md`) | Security advisories | on report |

Every action in the workflows is pinned to a commit SHA. This checkout has no Dependabot updater
configuration; pin updates require maintenance PRs. Alert and push-protection availability depends
on the repository's GitHub settings and should be checked there, not inferred from workflow files.

## What the runtime itself holds

The scanners read the code. These limits hold while an agent runs, and a change that touches one of them
needs its test to stay green:

| Limit | Where | Test |
|---|---|---|
| An agent's fetch reaches public addresses only, each redirect included | `crewaimeat/public_net.py` | `tests/test_public_net.py` |
| A definition's browser opens the hosts it names and submits no form | `crewaimeat/fenced_browser.py` | `tests/test_fenced_browser.py` |
| The computer's owner can deny tools and refuse crew files | `CREW_TOOLS_DENY`, `CREW_DEFINITIONS_ONLY` | `tests/test_computer_policy.py` |
| The desktop app's OpenRouter key is encrypted on disk | `crewaimeat/aimeatagency/keystore.py` | `tests/test_aimeatagency_keystore.py` |

## Where to watch

**Security tab** (`https://github.com/miikkij/crewaimeat/security`):
- **Code scanning** — CodeQL + Scorecard findings. Filter `is:open branch:main`.
- **Dependabot** — dependency CVEs, grouped by severity.
- **Secret scanning** — any credential that reached the repo.

A green push does not mean zero findings: the scanners are advisory, so a finding sits on the tab
without failing the build. Check the tab, not the checkmark.

## Response playbook

### A Dependabot alert (a dependency CVE)

Two moves, and the alert itself tells you which:

1. **Bump**, when a patched version exists. Python is uv-managed:
   ```bash
   uv lock --upgrade-package <pkg>        # repeat --upgrade-package per package
   uv sync && uv run pytest               # prove the tree still resolves and the floor passes
   ```
   The Tauri crates are cargo-managed and update the lockfile without touching `Cargo.toml`:
   ```bash
   cd aimeat-agency/src-tauri && cargo update -p <crate>
   ```
   A transitive dep held back by a parent (crewai pinning an older `mcp`, say) moves when you bump
   the parent too — `--upgrade-package crewai` alongside it. Commit the lockfile alone.

2. **Dismiss as not reachable**, when the vulnerable code is never run here. Give a reason on the
   Security tab (or `gh api -X PATCH .../dependabot/alerts/<n> -f state=dismissed -f dismissed_reason=not_used`).
   Two patterns recur:
   - **A network/server CVE in a library we only embed.** `chromadb`'s pre-auth server injection was
     the case: crewai used it as a local client and never started the server. Since crewai 1.15.42
     chromadb is an optional extra, and from crewai 1.15.50 (2026-12-05) it is not in the lock at all,
     so its advisories with no fixed version left with it. Before dismissing, check whether a parent
     upgrade takes the package out entirely.
   - **A platform dependency we do not ship.** `glib` is a Linux GTK crate pulled transitively by
     Tauri; the agency builds Windows-only (WebView2), so `glib` is never compiled. Not shipped.

   Dismiss only when you can name why the path cannot be hit. A parsing or client-side CVE
   (`aiohttp`, `cryptography`, `pillow`, `pypdf`) is real — bump it.

### A CodeQL or Scorecard finding

Fix at the source. If it is a false positive for how the code is actually reached, dismiss it on the
Security tab **with a reason** — a bare dismissal reads as "ignored" to the next person. Scorecard's
posture findings (pin an action, tighten a workflow scope) are usually a small workflow edit.

### A secret-scanning hit

Treat the secret as burned: **rotate it first**, then dismiss the alert. Push protection should stop
most before they land; if one is flagged post-hoc, rotation is the fix, not deletion from history
(the old value is already public).

### A failing dependency-review on a PR

The PR added a dependency with a high-severity CVE or a GPL/AGPL licence. That is the one blocking
gate, on purpose: a copyleft dep in a shipped/hosted product is a licence decision, not a lockfile
accident. Either pick a different dependency, or make it a deliberate, recorded approval.

## The lock and the Security register

The owner's daily CVE watch matches advisories against a component register on the AIMEAT node, not
against `uv.lock`, and nothing updates that register by itself. So a `uv.lock` change that reaches
`main` is also written to the register in the same session (every `name = version` of the lock, and
each package the lock no longer has set to empty), followed by a dry scan that marks the fixed rows
resolved. A CVE report for a package the lock already has at a fixed version is closed with that
version, never "fixed" by changing the lock again. `CLAUDE.md` has the exact calls. When the register
went seven weeks without an update, the watch reopened the same fixed reports every morning.

`pip-audit` over the locked versions is the quick local check (for example
`uv export --frozen --no-hashes --no-emit-project > req.txt`, then `uvx pip-audit -r req.txt`). On
2026-12-05 it reported no known vulnerability in the lock.

## Keeping it healthy

- **Leave the settings on.** Dependabot alerts, secret scanning, push protection and private
  vulnerability reporting are the floor. Turning one off is a silent regression.
- **Review action pin updates** with the same CI checks as other dependency changes.
- **Advisory is the default; make a rule blocking only once its false positives are understood.**
  A scanner that blocks on noise gets muted, and a muted scanner sees nothing.

## The first howl (2026-08-24)

Turning the layer on surfaced **44 dependency alerts** that had been invisible: 1 critical, 18 high,
17 moderate, 8 low — 43 in the pip tree (`uv.lock`), 1 in the Tauri crates. Across about ten packages:

- **chromadb** (critical) — dismissed, not reachable (embedded client, no server, protected agents).
- **glib** (moderate) — dismissed, not shipped (Windows-only build).
- **The rest** (`cryptography`, `aiohttp`, `pillow`, `pypdf`, `starlette`, `python-multipart`, `h2`)
  — all real, all patched upstream, all cleared by one `uv lock` upgrade that moves crewai a patch
  level (1.15.6 → 1.15.17) and pulls the fixed versions with it. Apply, then `uv sync && uv run pytest`.

This is the shape every future howl takes: a handful of packages, most fixed by a re-lock, a few
dismissed with a named reason.

## What is deliberately not here

The AIMEAT platform repo also runs a bespoke layer — ast-grep structural rules, Semgrep taint, and an
AI-triage pass — that encodes *that node's* security invariants (identity resolution, scope gates,
namespace fences). Those are specific to the node and do not transfer. If crewaimeat grows invariants
worth mechanising (a scope that must always be checked before a task runs, a boundary the fleet must
never cross), that is when to add a rule here — not before, because a rule with nothing true to assert
is just noise on the tab.
