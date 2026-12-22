"""`aimeat-agency.exe --self-check`: does THIS installation start its connection program?

2.2.0 passed every test and could not connect one computer: the tests gave the app its folder paths
themselves, in a form the installed shell never sends. So the check starts where a person's app starts, in
the shell, and takes the paths the shell gives it. The installer's smoke test runs it on the installed
program before anything is published.

It needs no account and no network. The connection program runs in an empty home of its own with a
stand-in agent whose server is this computer's closed port 9, answers on its local address, and is stopped.
The person's own connection and agents are not touched.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

from crewaimeat.aimeatagency import engine, node, paths, procs


def _stand_in(home: Path) -> None:
    def part(o: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")

    (home / "agents" / "me" / "check").mkdir(parents=True)
    (home / "agents" / "me" / "check" / "config.yaml").write_text(
        "node_url: http://127.0.0.1:9\nowner: me\nagent_name: check\n", encoding="utf-8"
    )
    (home / "tokens").mkdir()
    token = f"{part({'alg': 'none'})}.{part({'sub': 'check#me@local', 'exp': int(time.time()) + 3600})}.x"
    (home / "tokens" / "check@me.token").write_text(token, encoding="utf-8")


def run() -> dict:
    """{ok, engine, seconds, error}: the same calls the app makes when a person connects the computer."""
    import requests

    home = Path(tempfile.mkdtemp(prefix="agency-check-"))
    before = os.environ.get("AIMEAT_HOME")
    os.environ["AIMEAT_HOME"] = str(home)
    out: dict = {"ok": False, "engine": engine.status(), "seconds": None, "error": None}
    t0 = time.monotonic()
    try:
        if not (out["engine"]["bundled"] and out["engine"]["ok"]):
            raise RuntimeError("the app's own Node and connector are not in use")
        _stand_in(home)
        doc = procs.restart_serve()
        said = requests.get(
            f"http://127.0.0.1:{doc['port']}/local/status", headers=node.daemon_headers("check#me@local"), timeout=10
        )
        if said.status_code != 200 or "check" not in node.served_agents():
            raise RuntimeError(f"the connection program answers HTTP {said.status_code}: {said.text[:300]}")
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001 — the whole cause is this check's answer
        out["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        out["seconds"] = round(time.monotonic() - t0, 1)
        try:
            procs.stop_serve()
        finally:
            if before is None:
                os.environ.pop("AIMEAT_HOME", None)
            else:
                os.environ["AIMEAT_HOME"] = before
            shutil.rmtree(home, ignore_errors=True)
    return out


def main() -> int:
    engine.quiet_env()
    engine.apply_to_process()
    out = run()
    paths.write_json(paths.state_dir() / "self-check.json", out)  # the shell has no console to print to
    print(json.dumps(out, ensure_ascii=False, indent=1), flush=True)
    return 0 if out["ok"] else 1
