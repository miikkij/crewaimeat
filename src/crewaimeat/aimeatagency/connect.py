"""The connector's device flow: one approval in the browser, for this computer (computer.py) or for an
agent that comes here from elsewhere ("run on this computer") or must be approved again.

    aimeat connect --url <instance> --owner <user> --agent <name> --mode <mode> --scopes <words>

`--mode task-runner` is asked for HERE, at registration, because that is the one place the OWNER decides
it: the node records the requested mode and the person approves it in the same consent (proven
2026-09-18). The runtime never writes the mode itself (commit 1db112d) — a task-runner is what lets the
agent start its tasks without the person pressing Start each time.

`--scopes` names what the agent needs (connector >= 3.21.0): the node's defaults plus `REQUIRED_SCOPES`,
so the consent page shows them and the person approves them in one step instead of having to know to tick
more. The defaults are in the list because for a new agent the node grants what was requested INSTEAD of
its default (crewaimeat.agent_scopes). A reconnect here exists to change the scopes, so it asks too. A
bundled connector older than 3.21.0 would refuse the option and fail the whole registration, so there the
flow runs as it did before and the state row says the person has to tick the scopes themselves. The UI
still lists `REQUIRED_SCOPES` next to the code, and the health view flags an agent approved without them.

After approval the serve daemon is restarted: the connector loads its agent set only at startup
(`serve_guard.restart_serve`, which touches THIS home's daemon only).
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections.abc import Iterable

from crewaimeat import agent_scopes  # noqa: E402
from crewaimeat.agent_scopes import SCOPES_FLAG_SINCE, scopes_args  # noqa: E402
from crewaimeat.aimeatagency import engine

# Beyond the node defaults: what the runtime needs for every run (agent_scopes.REQUIRED_SCOPES, nothing
# today) PLUS what the agency's own features call AS EVERY AGENT it manages, each word tied to the call:
#   task:write      schedule.py creates the agent's `agent_task` schedule (POST /v1/schedules, schedule-gate.ts)
#   workflow:read   schedule.py lists them (GET /v1/schedules)
#   wallet:read     costs.py reads what the agent spent (GET /v1/ledger/usage, routes/ledger.ts)
# health.py and app.py read this as `connect.REQUIRED_SCOPES`. agent:write is not here: no feature of the
# agency acts on another agent, and the word also lets an agent approve a new agent by itself.
AGENCY_SCOPES: tuple[str, ...] = ("task:write", "workflow:read", "wallet:read")
REQUIRED_SCOPES: tuple[str, ...] = (*agent_scopes.REQUIRED_SCOPES, *AGENCY_SCOPES)

__all__ = ["AGENCY_SCOPES", "REQUIRED_SCOPES", "open_browser", "owner_of", "parse", "start", "state", "stop"]


def _scopes_argv(scopes: Iterable[str] | None = None) -> tuple[list[str], str | None]:
    """(argv to add, a note for the state row or None).

    The bundled connector's version is known, so an older one is detected before it can refuse an option
    it does not declare. Outside the shell the machine's own connector is used, which start_fleet keeps at
    npm latest; that one is not second-guessed.
    """
    from crewaimeat.connector_version import older

    bundled_version = engine.connector_version() if engine.bundled() else None
    if bundled_version and older(bundled_version, SCOPES_FLAG_SINCE):
        return [], (
            f"The bundled connector is {bundled_version}, which cannot ask for permissions (that came in "
            f"{SCOPES_FLAG_SINCE}). On the consent page, tick: {', '.join(REQUIRED_SCOPES)}."
        )
    if scopes is not None:
        return ["--scopes", ",".join(scopes)], None
    return scopes_args(AGENCY_SCOPES), None


_CODE_RE = re.compile(r"Verification code:\s*([A-Z0-9]{3,}-[A-Z0-9]{3,})")
_URL_RE = re.compile(r"Open\s+(https?://\S+/v1/agents/verify)\S*")

_LOCK = threading.Lock()
_STATE: dict[str, dict] = {}
_PROCS: dict[str, subprocess.Popen] = {}


def state(name: str) -> dict | None:
    with _LOCK:
        s = _STATE.get(name)
        return dict(s) if s else None


def _set(name: str, **kw) -> None:
    with _LOCK:
        _STATE.setdefault(name, {}).update(kw)


def parse(text: str) -> dict:
    """code / verify URL / approved / token-stored out of the connector's output (tested verbatim)."""
    code = _CODE_RE.search(text)
    url = _URL_RE.search(text)
    return {
        "code": code.group(1) if code else None,
        "verify_url": url.group(1) if url else None,
        "approved": "Approved!" in text,
        "stored": "Token stored" in text,
        "already": "Already connected!" in text,
    }


def _token_file(name: str, owner: str):
    """The stored credential, SELECTED from the tokens folder by comparison (no path is built from the
    name), or None."""
    from crewaimeat.aimeatagency import paths

    tokens = paths.aimeat_home() / "tokens"
    if not tokens.is_dir():
        return None
    return {p.name: p for p in tokens.glob("*.token")}.get(f"{name}@{owner}.token")


def owner_of(name: str, url: str) -> str | None:
    """The person's user name as the instance resolved it: they may have typed an e-mail address, and the
    connector files the key under the account's own name."""
    from crewaimeat.aimeatagency import paths

    tokens = paths.aimeat_home() / "tokens"
    mine = [p for p in tokens.glob("*.token") if p.name.startswith(f"{name}@")] if tokens.is_dir() else []
    newest = max(mine, key=lambda p: p.stat().st_mtime, default=None)
    return newest.name[len(name) + 1 : -len(".token")] if newest else None


def open_browser(url: str) -> None:
    import webbrowser

    if url.startswith(("http://", "https://")) and not os.environ.get("AIMEAT_AGENCY_NO_BROWSER"):
        webbrowser.open(url)


def stop(name: str) -> None:
    """End a flow nobody approved."""
    p = _PROCS.pop(name, None)
    if p is not None and p.poll() is None:
        p.terminate()


def _set_aside(name: str, owner: str):
    """Move the stored credential out of the connector's sight, so it runs a NEW device flow.

    The connector has no "force": with a valid token it answers "Already connected!" and exits, and a
    reconnect is exactly the case where the old token is valid but carries the wrong scopes (scopes are
    baked into the token at approval). `tokens/.replaced/` is not read — the connector lists only
    `*.token` files directly in `tokens/` (cli/connect/keychain.ts). Returns where it went, or None."""
    from crewaimeat.aimeatagency import paths

    src = _token_file(name, owner)
    if src is None:
        return None
    dst = paths.contained(src.parent / ".replaced" / f"{src.stem}.{int(time.time())}.token")
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.replace(dst)
    return (src, dst)


def start(
    name: str,
    instance_url: str,
    owner: str,
    *,
    on_done=None,
    fresh: bool = False,
    scopes: Iterable[str] | None = None,
    mode: str = "task-runner",
) -> dict:
    """Start the device flow in the background. Returns the state row; poll `state(name)`.

    fresh=True (a reconnect) sets the stored credential aside first, so the person approves again —
    and puts it back if the new flow does not end with a new token."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError("connect.start spawns the connector — never under pytest")
    cur = state(name)
    if cur and cur.get("status") in ("starting", "waiting"):
        return cur
    aside = _set_aside(name, owner) if fresh else None
    ask, scopes_note = _scopes_argv(scopes)
    argv = engine.connector_argv(
        "connect", "--url", instance_url, "--owner", owner, "--agent", name, "--mode", mode, *ask
    )
    _set(
        name,
        status="starting",
        code=None,
        verify_url=None,
        output="",
        started=time.time(),
        error=None,
        instance=instance_url,
        owner=owner,
        scopes_note=scopes_note,
    )
    proc = subprocess.Popen(
        argv,
        env=engine.child_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    _PROCS[name] = proc

    def _pump() -> None:
        from crewaimeat.aimeatagency import paths

        buf = ""
        t0 = time.time()
        with open(paths.contained(paths.logs_dir() / f"connect-{name}.log"), "a", encoding="utf-8") as log:
            for line in proc.stdout:  # type: ignore[union-attr]
                log.write(f"+{time.time() - t0:6.1f}s {line}")  # when each line came is measured, not assumed
                log.flush()
                buf += line
                p = parse(buf)
                if p["code"] and not (state(name) or {}).get("code"):
                    _set(
                        name,
                        status="waiting",
                        code=p["code"],
                        verify_url=f"{p['verify_url'] or instance_url + '/v1/agents/verify'}?code={p['code']}",
                        code_after_s=round(time.time() - t0, 1),
                    )
                _set(name, output=buf[-4000:])
        rc = proc.wait()
        p = parse(buf)
        if rc == 0 and (p["stored"] or (p["already"] and not fresh)):
            _set(name, status="approved", finished=time.time())
        else:
            if aside is not None and not aside[0].exists():
                aside[1].replace(aside[0])  # the old key is better than none
            # Never guess ("maybe already registered"): the connector's own words are the reason.
            _set(name, status="failed", error=_tail(buf) or f"connector exited with {rc}", finished=time.time())
        if on_done:
            try:
                on_done(name, state(name))
            except Exception as exc:  # noqa: BLE001 — surfaced on the row, never swallowed
                from crewaimeat.aimeatagency import problems

                _set(name, status="failed", error=problems.say(exc, "connect.after_approval"))

    threading.Thread(target=_pump, name=f"connect-{name}", daemon=True).start()
    return state(name) or {}


def _tail(text: str, n: int = 12) -> str:
    lines = [
        ln for ln in text.splitlines() if ln.strip() and "ExperimentalWarning" not in ln and "trace-warnings" not in ln
    ]
    return "\n".join(lines[-n:])
