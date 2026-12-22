"""What a release of this repository would ship, beside the newest there is. Read-only.

    uv run --no-sync python skills/crewaimeat-release/scripts/release_check.py [--no-github]

One line per part: `ok`, `BEHIND` (a newer one exists inside what we accept), `MAJOR` (a newer one needs a
decision and maybe code), `NO FIX YET` (an advisory with no fixed version) or `NOT CHECKED` with the reason. Exit 1 when anything is BEHIND, wrong or not
checked: a part nobody could look up is not a part that is fine.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
import tomllib

ROOT = Path(__file__).resolve().parents[3]
SHELL = ROOT / "aimeat-agency"
REPO = "miikkij/crewaimeat"
UA = {"User-Agent": "release-check"}


def text(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def get(url: str):
    r = requests.get(url, headers=UA, timeout=20)
    r.raise_for_status()
    return r.json()


def key(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def compare(what: str, now: str, newest: str) -> tuple[str, str, str]:
    if key(now) >= key(newest):
        return ("ok", what, now)
    a, b = key(now), key(newest)
    major = a[0] != b[0] or (a[0] == 0 and a[1:2] != b[1:2])
    return ("MAJOR" if major else "BEHIND", what, f"{now} -> {newest}")


def run(*argv: str, timeout: int = 120) -> str:
    r = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:])
    return r.stdout + r.stderr


# ── the parts ──


def connector():
    pin = re.search(r'AIMEAT_CONNECTOR\s*=\s*"aimeat@([\d.]+)"', text(ROOT / "src/crewaimeat/forge.py"))
    if not pin:
        raise RuntimeError("no connector pin found in forge.py")
    return [compare("aimeat connector (pin)", pin.group(1), get("https://registry.npmjs.org/aimeat/latest")["version"])]


def python_packages():
    out = run("uv", "lock", "--upgrade", "--dry-run", timeout=300)
    rows = []
    for line in out.splitlines():
        m = re.match(r"\s*Update (\S+) v(\S+) -> v(\S+)", line)
        if m:
            rows.append(("BEHIND", f"python {m[1]}", f"{m[2]} -> {m[3]}"))
        elif re.match(r"\s*Remove ", line):
            rows.append(("BEHIND", "python lock", line.strip() + "  (grep for imports of it before upgrading)"))
    return rows or [("ok", "python lock", "nothing newer inside the declared ranges")]


def rust_crates():
    declared = tomllib.loads(text(SHELL / "src-tauri/Cargo.toml"))
    names = [*declared["dependencies"], *declared["build-dependencies"]]
    locked: dict[str, list[str]] = {}
    for p in tomllib.loads(text(SHELL / "src-tauri/Cargo.lock"))["package"]:
        locked.setdefault(p["name"], []).append(p["version"])
    wanted = {**declared["dependencies"], **declared["build-dependencies"]}

    def one(n: str):
        want = wanted[n] if isinstance(wanted[n], str) else wanted[n]["version"]
        mine = [v for v in locked[n] if v.split(".")[: len(want.split("."))] == want.split(".")] or locked[n]
        newest = get(f"https://crates.io/api/v1/crates/{n}")["crate"]["max_stable_version"]
        return compare(f"rust {n}", max(mine, key=key), newest)

    return [one(n) for n in names]


def tauri_cli():
    now = re.search(r"'@tauri-apps/cli@([\d.]+)'", text(SHELL / "pnpm-lock.yaml"))
    return [
        compare("tauri cli (npm)", now.group(1), get("https://registry.npmjs.org/@tauri-apps/cli/latest")["version"])
    ]


def bundled_node():
    now = re.search(r'\$ver = "v([\d.]+)"', text(ROOT / ".github/workflows/release-agency.yml")).group(1)
    every = [r["version"].lstrip("v") for r in get("https://nodejs.org/dist/index.json")]
    return [compare("node in the installer", now, max((v for v in every if key(v)[0] == key(now)[0]), key=key))]


def github_actions():
    used = set()
    for f in (ROOT / ".github/workflows").glob("*.yml"):
        used |= set(re.findall(r"uses:\s*([\w.-]+/[\w.-]+)(?:/[\w/.-]+)?@[0-9a-f]{40}\s*#\s*v(\d[\d.]*)", text(f)))

    def one(u: tuple[str, str]):
        # Some repositories release other things under other names beside the action (codeql-bundle-...).
        tags = [r["tag_name"] for r in json.loads(run("gh", "api", f"repos/{u[0]}/releases?per_page=50"))]
        numbered = [t for t in tags if re.fullmatch(r"v?\d+\.\d+\.\d+", t)]
        if not numbered:
            return ("NOT CHECKED", f"action {u[0]}", f"v{u[1]}; no release with a version number")
        tag = max(numbered, key=key)
        if u[1].isdigit():  # pinned with a major tag's name: only a new major is a difference
            return compare(f"action {u[0]}", u[1], tag.lstrip("v").split(".")[0])
        return compare(f"action {u[0]}", u[1], tag)

    with ThreadPoolExecutor(6) as ex:
        return list(ex.map(one, sorted(used)))


def agency_version():
    lock = tomllib.loads(text(SHELL / "src-tauri/Cargo.lock"))["package"]
    places = {
        "package.json": json.loads(text(SHELL / "package.json"))["version"],
        "tauri.conf.json": json.loads(text(SHELL / "src-tauri/tauri.conf.json"))["version"],
        "Cargo.toml": tomllib.loads(text(SHELL / "src-tauri/Cargo.toml"))["package"]["version"],
        "Cargo.lock": next(p["version"] for p in lock if p["name"] == "aimeat-agency"),
        "app.py": re.search(r'^VERSION = "([\d.]+)"', text(ROOT / "src/crewaimeat/aimeatagency/app.py"), re.M)[1],
    }
    if len(set(places.values())) > 1:
        return [("WRONG", "agency version", f"the five places differ: {places}")]
    v = places["package.json"]
    named = f"aimeat-agency {v}" in text(ROOT / "CHANGELOG.md") and f"**{v}**" in text(SHELL / "README.md")
    if not named:
        return [("WRONG", "agency version", f"{v} is not named in CHANGELOG.md and aimeat-agency/README.md")]
    return [("ok", "agency version", f"{v} in the five places, the changelog and the README")]


def released():
    rel = json.loads(run("gh", "release", "list", "-R", REPO, "-L", "30", "--json", "tagName,isLatest"))
    latest = next((r["tagName"] for r in rel if r["isLatest"]), None)
    if not str(latest).startswith("agency-v"):
        return [
            ("WRONG", "GitHub Latest", f"{latest}: installed apps look for their update there, so it must be agency-v*")
        ]
    return [("ok", "GitHub Latest", str(latest))]


def ci():
    head = json.loads(run("gh", "api", f"repos/{REPO}/commits/main"))["sha"]
    runs = json.loads(
        run("gh", "run", "list", "-R", REPO, "-c", head, "-L", "20", "--json", "workflowName,conclusion,status")
    )
    if not runs:
        return [("NOT CHECKED", f"CI on main {head[:7]}", "no run")]
    state = {
        "completed/success": "ok",
        "completed/skipped": "ok",
    }
    return [
        (
            state.get(f"{r['status']}/{r['conclusion']}", "WRONG"),
            f"CI {r['workflowName']}",
            r["conclusion"] or r["status"],
        )
        for r in runs
    ]


def alerts():
    got = json.loads(run("gh", "api", f"repos/{REPO}/dependabot/alerts?state=open&per_page=100"))
    if not got:
        return [("ok", "security alerts", "none open")]
    rows = []
    for a in got:
        fixed = (a["security_vulnerability"].get("first_patched_version") or {}).get("identifier")
        said = f"{a['dependency']['package']['name']} ({a['security_advisory']['severity']}): {a['html_url']}"
        rows.append(("WRONG" if fixed else "NO FIX YET", "security alert", f"{said} fixed in {fixed or 'no release'}"))
    return rows


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--no-github", action="store_true", help="leave out what needs the gh command")
    a = ap.parse_args()
    parts = [connector, python_packages, rust_crates, tauri_cli, bundled_node, agency_version]
    if not a.no_github:
        parts += [github_actions, released, ci, alerts]

    def safe(f):
        try:
            return f()
        except Exception as exc:  # noqa: BLE001 - one part that cannot be read must not hide the others
            return [("NOT CHECKED", f.__name__.replace("_", " "), f"{type(exc).__name__}: {str(exc)[:200]}")]

    with ThreadPoolExecutor(len(parts)) as ex:
        rows = [r for got in ex.map(safe, parts) for r in got]
    for level, what, detail in rows:
        print(f"{level:12} {what:34} {detail}")
    bad = [r for r in rows if r[0] not in ("ok", "MAJOR", "NO FIX YET")]
    print(f"\n{len(bad)} to do, {sum(r[0] == 'MAJOR' for r in rows)} major to decide, {len(rows)} looked at")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
