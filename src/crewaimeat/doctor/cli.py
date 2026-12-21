"""`crewaimeat doctor` — the reconciliation this repo used to do by hand, as one command.

    crewaimeat doctor                 # lenses 1+2 (offline, ~1s), warnings shown, exit 0 unless errors
    crewaimeat doctor --live          # + ask the node (needs the fleet attached)
    crewaimeat doctor --strict        # warnings fail too — what CI runs
    crewaimeat doctor --accept-baseline   # record today's findings as pre-existing (the ratchet)
    crewaimeat doctor --json          # machine-readable, for a dashboard or an alerting hook
    crewaimeat doctor --runtime --root /opt/crewfive   # inside a runtime image (its smoke test)

Exit codes: 0 clean · 1 findings that fail · 2 the run itself could not complete.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import conformance, inventory, liveness, registries
from .model import ERROR, Report, apply_baseline, load_baseline, write_baseline

_WARN, _ERR = "!! ", "XX "


def _colour(text: str, code: str, enabled: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if enabled else text


def run(root: Path, *, live: bool = False, runtime: bool = False) -> Report:
    report = Report()
    inv = inventory.gather(root)
    report.lenses_run.append("registries")
    registries.check(inv, report, runtime=runtime)
    if runtime:
        # The image's code is main's code at the pinned commit, which CI's doctor already checked: the
        # route conformance of the same files would say the same thing again, slower.
        report.lenses_skipped["conformance"] = "a runtime image: its code is main's, checked by CI"
    else:
        report.lenses_run.append("conformance")
        conformance.check(root, report)
    if live:
        liveness.check(inv, report)
    else:
        report.lenses_skipped["live"] = "not requested (pass --live)"
    return report


def _failed(report: Report, stale: list[str], strict: bool) -> bool:
    return bool(report.errors) or (strict and bool(report.strict_warnings or stale))


def _render(report: Report, stale: list[str], *, strict: bool, colour: bool) -> str:
    out: list[str] = []
    for note in report.notes:
        out.append(f"    {note}")
    if report.notes:
        out.append("")
    grouped = report.by_rule()
    for rule in sorted(grouped, key=lambda r: (grouped[r][0].severity != ERROR, r)):
        findings = grouped[rule]
        sev = findings[0].severity
        mark = _colour(_ERR if sev == ERROR else _WARN, "31" if sev == ERROR else "33", colour)
        out.append(f"{mark}{rule}  ({len(findings)})")
        out.append(f"      {findings[0].message}")
        if findings[0].fix:
            out.append(f"      fix: {findings[0].fix}")
        shown = findings[:12]
        for f in shown:
            out.append(f"        · {f.subject}")
        if len(findings) > len(shown):
            out.append(f"        · … and {len(findings) - len(shown)} more")
        out.append("")
    if stale:
        out.append(f"{_colour(_WARN, '33', colour)}baseline.stale  ({len(stale)})")
        out.append("      recorded in doctor-baseline.json but no longer firing — the baseline must shrink")
        out.append("      fix: re-run with --accept-baseline to drop them")
        for k in stale[:12]:
            out.append(f"        · {k}")
        out.append("")
    for lens, why in sorted(report.lenses_skipped.items()):
        out.append(f"    lens '{lens}' SKIPPED — {why}")
    n_err, n_warn, n_stale = len(report.errors), len(report.warnings), len(stale)
    n_env = n_warn - len(report.strict_warnings)
    # A stale baseline entry FAILS under --strict, so it has to count towards the verdict too. It did
    # not, which produced the one output a checker must never produce: "PASS" printed above a non-zero
    # exit code. A gate that says one thing and does another is how people learn to ignore the gate.
    verdict = "FAIL" if _failed(report, stale, strict) else "PASS"
    tone = "31" if verdict == "FAIL" else "32"
    tally = f"{n_err} error(s), {n_warn} warning(s)"
    if n_env:
        # Say it, rather than quietly discounting them: a tally that does not add up to the verdict is
        # the thing that teaches people to stop reading the tally.
        tally += f" ({n_env} about this machine, not the repo — not counted)"
    if n_stale:
        tally += f", {n_stale} stale baseline entr{'y' if n_stale == 1 else 'ies'}"
    out.append("")
    out.append(_colour(f"{verdict}  {tally}", tone, colour))
    if verdict == "PASS" and not (n_err or n_warn or n_stale):
        out.append("    every registry agrees and every route is sanctioned.")
    elif verdict == "FAIL" and not (n_err or n_warn):
        out.append("    the findings themselves are clean — the baseline just needs to shrink.")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="crewaimeat doctor", description=__doc__.splitlines()[0])
    ap.add_argument("--live", action="store_true", help="also reconcile against the node (needs the fleet attached)")
    ap.add_argument("--strict", action="store_true", help="warnings fail the run too (CI)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--accept-baseline", action="store_true", help="record today's findings as pre-existing")
    ap.add_argument("--no-baseline", action="store_true", help="ignore doctor-baseline.json and report everything")
    ap.add_argument("--root", default=".", help="repo root (default: cwd)")
    ap.add_argument(
        "--runtime",
        action="store_true",
        help="a runtime image: its shipped crews only, no skills/ or baseline expected, no route conformance",
    )
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    if not (root / "crews").is_dir():
        print(f"doctor: {root} does not look like a crewaimeat repo (no crews/)", file=sys.stderr)
        return 2

    raw = run(root, live=args.live, runtime=args.runtime)

    if args.accept_baseline:
        path = write_baseline(root, raw.findings, note="recorded by `crewaimeat doctor --accept-baseline`")
        print(f"recorded {len(load_baseline(root))} finding(s) as accepted in {path.name}.")
        print("They no longer fail the build; a NEW violation of the same rule still does.")
        return 0

    accepted = set() if args.no_baseline else load_baseline(root)
    report, stale = apply_baseline(raw, accepted)
    failed = _failed(report, stale, args.strict)

    if args.json:
        print(
            json.dumps(
                {
                    "verdict": "fail" if failed else "pass",
                    "errors": len(report.errors),
                    "warnings": len(report.warnings),
                    "baselined": len(accepted),
                    "stale_baseline": stale,
                    "lenses_run": report.lenses_run,
                    "lenses_skipped": report.lenses_skipped,
                    "findings": [f.__dict__ | {"key": f.key} for f in report.findings],
                    "notes": report.notes,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        colour = sys.stdout.isatty()
        if accepted:
            print(f"    baseline: {len(accepted)} pre-existing finding(s) accepted (doctor-baseline.json)")
        print(_render(report, stale, strict=args.strict, colour=colour))

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
