"""The engine: the Node runtime and the AIMEAT connector that agency 2.0 ships INSIDE the installer.

0.8.x relied on a Node the person installed from nodejs.org and a globally npm-installed `aimeat`. On a
dev box both exist, so the appliance "worked" everywhere it was tested and nowhere a person without a dev
setup tried it. 2.0 never looks at the machine's Node: the shell passes the bundled folders in

    AIMEAT_AGENCY_NODE_DIR       <resources>/node          (portable node.exe)
    AIMEAT_AGENCY_CONNECTOR_DIR  <resources>/connector     (npm install --prefix … aimeat@<ver>)

and every child process gets that Node FIRST on PATH plus `AIMEAT_CLI` naming the connector's own script,
which is the seam `node_engine.aimeat_cli()` / `serve_guard` already honour. Proven on a clean PATH
2026-09-18 (spec §7 V0).

Outside the shell (a dev run with neither variable) the machine's own tools are used, and `status()`
says so — `bundled: False` is shown in the health view, never hidden.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from crewaimeat.aimeatagency import paths

NODE_DIR_ENV = "AIMEAT_AGENCY_NODE_DIR"
CONNECTOR_DIR_ENV = "AIMEAT_AGENCY_CONNECTOR_DIR"


ENGINE_ROOT_ENV = "AIMEAT_AGENCY_ENGINE_ROOT"  # <LOCALAPPDATA>/aimeat-agency/engine: newer connectors land here
READY = ".ready"  # written once a downloaded connector has started; a folder without it is never used
_VERSION_DIR = re.compile(r"^\d+\.\d+\.\d+$")


def plain_path(v: str) -> str:
    r"""`\\?\C:\x` -> `C:\x`. Tauri names an app's resource folder in the first form, and cmd.exe cannot open
    it ("The system cannot find the path specified"): 2.2.0's connection never started in the installed app.
    The shell sends the plain form since 2.2.1; this holds for a caller that does not."""
    if v.startswith("\\\\?\\UNC\\"):
        return "\\\\" + v[8:]
    return v[4:] if v.startswith("\\\\?\\") and v[5:6] == ":" else v


def _dir(var: str) -> Path | None:
    v = plain_path(os.environ.get(var, "").strip())
    return Path(v) if v else None


def updates_dir() -> Path:
    d = _dir(ENGINE_ROOT_ENV) or paths.state_dir() / "engine"
    d.mkdir(parents=True, exist_ok=True)
    return d


def js_in(folder: Path) -> Path:
    return folder / "node_modules" / "aimeat" / "dist" / "bin" / "aimeat.js"


def _version_in(folder: Path) -> str | None:
    try:
        return json.loads((folder / "node_modules" / "aimeat" / "package.json").read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError):
        return None


def connector_dir() -> Path | None:
    """The newest connector this app holds: the bundled one, or a later one connector_update.py fetched
    and saw start. None outside the shell, where the machine's own connector is used."""
    from crewaimeat.connector_version import parse

    bundled_dir = _dir(CONNECTOR_DIR_ENV)
    if bundled_dir is None:
        return None
    best, best_v = bundled_dir, parse(_version_in(bundled_dir)) or (0, 0, 0)
    for d in updates_dir().iterdir():
        if not (d.is_dir() and _VERSION_DIR.match(d.name) and (d / READY).is_file()):
            continue
        v = parse(d.name) or (0, 0, 0)
        if v > best_v and not (d.parent / f"{d.name}.bad").exists() and js_in(d).is_file():
            best, best_v = d, v
    return best


def use_newest() -> None:
    """Point this process, and so everything it starts from now on, at the newest connector."""
    apply_to_process()


def node_exe() -> str | None:
    d = _dir(NODE_DIR_ENV)
    if d is not None:
        p = d / ("node.exe" if os.name == "nt" else "bin/node")
        return str(p) if p.is_file() else None
    return shutil.which("node")


def connector_js() -> Path | None:
    d = connector_dir()
    if d is None:
        return None
    p = js_in(d)
    return p if p.is_file() else None


def bundled() -> bool:
    return _dir(NODE_DIR_ENV) is not None or _dir(CONNECTOR_DIR_ENV) is not None


def connector_version() -> str | None:
    d = connector_dir()
    return _version_in(d) if d is not None else None


def warm_up() -> None:
    """Run the connector once for nothing, so that the first real start is a warm one: a virus scanner reads
    its thousands of files at the first use, and that must not happen while somebody waits for their code."""
    try:
        subprocess.run(
            connector_argv("connect", "--help"),
            env=child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=300,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"[aimeatagency] connector warm-up: {type(exc).__name__}: {exc}", flush=True)


def connector_argv(*args: str) -> list[str]:
    """argv to run the connector with `args`. Bundled: node.exe + aimeat.js (no shell, no PATH lookup)."""
    js, node = connector_js(), node_exe()
    if bundled():
        if not (js and node):
            raise RuntimeError(
                "the bundled engine is incomplete: "
                f"node={node or 'missing'} connector={js or 'missing'} "
                f"({NODE_DIR_ENV}={os.environ.get(NODE_DIR_ENV)!r}, {CONNECTOR_DIR_ENV}={os.environ.get(CONNECTOR_DIR_ENV)!r})"
            )
        return [node, str(js), *args]
    from crewaimeat.node_engine import aimeat_cli

    cli = aimeat_cli()
    if not cli:
        raise RuntimeError("no AIMEAT connector found (not bundled, and no `aimeat` on this machine)")
    return (["cmd", "/c", cli] if os.name == "nt" and cli.lower().endswith(".cmd") else [cli]) + list(args)


def apply_to_process() -> None:
    """Make THIS process (and so everything it spawns, incl. serve_guard's daemon) use the bundled engine."""
    d = _dir(NODE_DIR_ENV)
    if d is not None:
        parts = os.environ.get("PATH", "").split(os.pathsep)
        if str(d) not in parts:
            os.environ["PATH"] = os.pathsep.join([str(d), *parts])
    js = connector_js()
    if js:  # the script and not its .cmd: node runs it directly, so no cmd.exe parses the person's folder names
        os.environ["AIMEAT_CLI"] = str(js)
    os.environ.setdefault("AIMEAT_HOME", str(paths.aimeat_home()))
    from crewaimeat.aimeatagency import computer

    os.environ.setdefault("AIMEAT_INSTALL_NAME", computer.label())  # what the instance calls this computer


# 2.0 thinks through OpenRouter only (owner, 2026-09-18). `llm.get_llm` tries NVIDIA_KEY and xAI BEFORE
# OpenRouter, so either one present would silently route an agent elsewhere.
FOREIGN_PROVIDER_VARS = ("NVIDIA_KEY", "USE_XAI", "XAI_API_KEY")


def quiet_env() -> None:
    """The cheap half of `openrouter_only`, for a process that has not imported crewai (yet): drop the
    other providers' switches and silence bare `load_dotenv()` so a later crewai import finds nothing
    to load. No crewai import here — the idle cockpit should not carry it."""
    for v in FOREIGN_PROVIDER_VARS:
        os.environ.pop(v, None)
    os.environ.setdefault("LITELLM_MODE", "PRODUCTION")
    _silence_bare_load_dotenv()
    paths.load_env_into_process()


def openrouter_only() -> list[str]:
    """This process's environment = what it was started with + the app's own `.env`. Nothing else.

    Returns the names removed. Call it FIRST in a process, before anything imports crewai.

    WHY. litellm (`LITELLM_MODE=DEV`, its default) and `crewai/llm.py` call a bare `load_dotenv()` at
    import, which walks up from the LIBRARY's own folder. With the venv inside a checkout that finds the
    checkout's `.env` and fills in whatever it declares. Measured 2026-09-18 in a dev run: the cockpit
    routed to `NVIDIA NIM (z-ai/glm-5.2)` from crewfive/.env (410 Gone), and after that switch was
    removed, to that file's `OPENROUTER_MODEL` (a rate-limited free model). In the installed app the
    walk finds the app's own `.env`, but the app must not depend on where its venv happens to sit.
    So the imports run here, and every variable they ADDED is taken back out. The other providers'
    switches go too: 2.0 thinks through OpenRouter only (owner, 2026-09-18).
    """
    from crewaimeat.aimeatagency import LAUNCH_ENV, paths

    os.environ.setdefault("LITELLM_MODE", "PRODUCTION")
    removed: list[str] = []
    try:
        import crewai.llm as _crewai_llm  # for its module-level load_dotenv(), now rather than later
        from dotenv import dotenv_values, find_dotenv  # noqa: F401

        stray = _stray_dotenv(Path(_crewai_llm.__file__).parent)
        if stray is not None:
            ours_file = paths.data_dir() / ".env"
            ours = set(dotenv_values(ours_file)) if ours_file.is_file() else set()
            for k in dotenv_values(stray):
                if k not in LAUNCH_ENV and k not in ours and os.environ.pop(k, None) is not None:
                    removed.append(k)
    except Exception:  # noqa: BLE001 — no crewai in this process is fine: nothing will load it then
        pass
    removed += [v for v in FOREIGN_PROVIDER_VARS if os.environ.pop(v, None) is not None]
    _silence_bare_load_dotenv()
    paths.load_env_into_process()
    if removed:
        print(f"[aimeatagency] ignored {', '.join(sorted(set(removed)))} (not from this app's .env)", flush=True)
    return removed


def _silence_bare_load_dotenv() -> None:
    """From here on, a `load_dotenv()` with NO path does nothing in this process.

    Cleaning once is not enough: crewai has a THIRD bare call in `crewai/project/crew_base.py`, which
    loads lazily when a Crew is built — after the cleanup (measured 2026-09-18: a trial routed to
    NVIDIA again). A call that names its file (env_guard's `.env` in the working directory = the app's
    own) keeps working.
    """
    try:
        import dotenv
        import dotenv.main
    except ImportError:
        return
    original = getattr(dotenv.main.load_dotenv, "__wrapped__", dotenv.main.load_dotenv)

    def load_dotenv(dotenv_path=None, stream=None, *args, **kwargs):  # noqa: ANN001 — dotenv's own signature
        if dotenv_path is None and stream is None:
            return False
        return original(dotenv_path, stream, *args, **kwargs)

    load_dotenv.__wrapped__ = original  # type: ignore[attr-defined]
    dotenv.load_dotenv = load_dotenv
    dotenv.main.load_dotenv = load_dotenv


def _stray_dotenv(start: Path) -> Path | None:
    """The `.env` a bare `load_dotenv()` in a library at `start` finds (python-dotenv walks UP from the
    caller's folder) — when it is not this app's own. None when there is none, or it is ours."""
    from crewaimeat.aimeatagency import paths

    ours = (paths.data_dir() / ".env").resolve()
    for d in [start, *start.parents]:
        f = d / ".env"
        if f.is_file():
            return None if f.resolve() == ours else f
    return None


_HOOK = """# Written by crewaimeat.aimeatagency.engine: every Python process the app starts uses ONLY the app's own
# environment. A bare load_dotenv() in a library (litellm, crewai) would otherwise read a .env found
# above the library's folder (see engine.openrouter_only). Light on purpose: no crewai import here —
# the spawner's whole point is an idle process that has not paid for it. It also hands the process the
# saved OpenRouter key, which lies sealed on disk: a worker started by a spawner that is older than the
# key has no other way to it.
try:
    import os as _os

    from crewaimeat.aimeatagency.engine import FOREIGN_PROVIDER_VARS as _F, _silence_bare_load_dotenv as _s

    for _v in _F:
        _os.environ.pop(_v, None)
    _os.environ.setdefault("LITELLM_MODE", "PRODUCTION")
    _s()

    from crewaimeat.aimeatagency import paths as _p

    _p.load_env_into_process()
except Exception:  # noqa: BLE001 — never stop a process from starting over its environment hook
    pass
"""


def _hook_dir() -> Path:
    """A folder holding the `sitecustomize` above, put first on the children's PYTHONPATH — the one
    hook that reaches processes the app does not write itself (the spawner's `run_once` workers)."""
    d = paths.state_dir() / "pyhook"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "sitecustomize.py"
    if not f.is_file() or f.read_text(encoding="utf-8") != _HOOK:
        f.write_text(_HOOK, encoding="utf-8")
    return d


def child_env() -> dict[str, str]:
    apply_to_process()
    env = {k: v for k, v in os.environ.items() if k not in FOREIGN_PROVIDER_VARS}
    hook = str(_hook_dir())
    env["PYTHONPATH"] = os.pathsep.join([hook, *[p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]])
    env["AIMEAT_AGENCY_DATA"] = str(paths.data_dir())  # the hook reads the saved key there, whatever the cwd
    env["LITELLM_MODE"] = env.get("LITELLM_MODE", "PRODUCTION")
    env["PYTHONUNBUFFERED"] = "1"
    # CrewAI's own telemetry stays off in every child, a trial included, as run_once does for a worker.
    for var in ("CREWAI_DISABLE_TELEMETRY", "OTEL_SDK_DISABLED", "CREWAI_DISABLE_TRACKING"):
        env.setdefault(var, "true")
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def python_exe() -> str:
    return sys.executable


def status() -> dict:
    node = node_exe()
    js = connector_js() if bundled() else None
    ok = bool(node) and (bool(js) if bundled() else True)
    return {
        "bundled": bundled(),
        "node": node,
        "connector": str(js) if js else None,
        "connector_version": connector_version(),
        "ok": ok,
    }
