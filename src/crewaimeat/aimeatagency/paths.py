"""Where agency 2.0 keeps things.

DATA DIR is the working directory every child process runs in, because two things the scaffold already
does are relative to it: the runtime reads `<cwd>/.env` (the chosen model), and an agent's FIRST
definition is staged at `<cwd>/crew_defs/<name>.json` for the agent to publish itself
(`json_agent.seed_from_staged`, which resolves against `forge._project_root()` = cwd). The Tauri shell
starts the cockpit in the runtime folder, so that folder is the data dir there; a dev run can point it
anywhere with AIMEAT_AGENCY_DATA.

The connector home stays `crewaimeat._home.aimeat_home()` (AIMEAT_HOME wins), never re-derived here.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from crewaimeat.aimeatagency import keystore

ENV_KEY = "OPENROUTER_API_KEY"


def data_dir() -> Path:
    d = Path(os.environ.get("AIMEAT_AGENCY_DATA") or os.getcwd()).resolve()
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_dir() -> Path:
    """agency 2.0's own files (instances, agents, pids, logs) — beside the data, never in the connector home."""
    d = data_dir() / ".agency2"
    d.mkdir(parents=True, exist_ok=True)
    return d


def logs_dir() -> Path:
    d = state_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def aimeat_home() -> Path:
    """spawn_state's resolver: identical answer when AIMEAT_HOME is set (the shell always sets it), and
    it does not import aimeat_crewai — which pulls in crewai and costs the idle cockpit ~170 MB."""
    from crewaimeat.spawn_state import aimeat_home as _home

    return Path(_home())


def contained(path: Path | str) -> Path:
    """`path`, resolved, PROVEN to lie inside one of this app's own folders — or a refusal.

    Paths here are built from an agent name, and an agent name arrives in a URL. The name is checked
    where it enters (store.check_agent_name) and looked up in the app's own list before it is used,
    but a file is written or read only after its RESOLVED location is checked too: a `..` that slipped
    past everything else still cannot leave the data dir or the connector home."""
    real = os.path.realpath(path)
    for base in (data_dir(), aimeat_home()):
        root = os.path.realpath(base)
        if real == root or real.startswith(root + os.sep):
            return Path(real)
    raise ValueError(f"refusing a path outside the app's folders: {path}")


def read_json(path: Path, default: Any) -> Any:
    path = contained(path)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path: Path, value: Any) -> None:
    """Atomic write: a crash mid-write must never leave a half file that the next start cannot read."""
    path = contained(path)
    tmp = contained(path.with_suffix(path.suffix + ".tmp"))
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ── the app's own .env, and the OpenRouter key ───────────────────────────────────────────────────────
#
# The key is NOT in `.env`: it lies sealed in `.agency2/openrouter.sealed` (keystore.py) and reaches every
# process through its environment (`load_env_into_process`; engine's sitecustomize does it in the children).
# `.env` holds what is no secret (OPENROUTER_MODEL). A key IN `.env` is still read, last: a dev run's data
# dir is the checkout, and that `.env` is the developer's own.


def _env_file() -> Path:
    return data_dir() / ".env"


def _sealed_file() -> Path:
    return state_dir() / "openrouter.sealed"


def _env_lines() -> list[str]:
    f = _env_file()
    return f.read_text(encoding="utf-8").splitlines() if f.is_file() else []


def _write_env(lines: list[str]) -> None:
    f = _env_file()
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    os.replace(tmp, f)


def _in_env_file(var: str) -> str:
    return next((ln.split("=", 1)[1].strip() for ln in _env_lines() if ln.startswith(f"{var}=")), "")


def _open_sealed() -> str:
    """The sealed key, or '' when there is none or this Windows user cannot open it. The second is said in
    the log: the app then shows that no key is saved, and saving one again replaces the file."""
    try:
        return keystore.unseal(_sealed_file().read_bytes()).strip()
    except FileNotFoundError:
        return ""
    except (keystore.CannotSeal, UnicodeDecodeError) as exc:
        print(f"[aimeatagency] {_sealed_file().name} does not open here: {exc}", file=sys.stderr, flush=True)
        return ""


def get_env_key() -> str:
    """The key: this process's environment first (the shell or a dev may set it), then the saved one, or ''."""
    return os.environ.get(ENV_KEY, "").strip() or _open_sealed() or _in_env_file(ENV_KEY)


def _write_sealed(value: str) -> None:
    sealed = keystore.seal(value)
    f = _sealed_file()
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_bytes(sealed)
    os.replace(tmp, f)


def save_key(value: str) -> None:
    """Seal the key on disk and use it in this process. '' forgets it. Raises when it cannot be sealed:
    a key is never written as plain text instead."""
    if not value:
        _sealed_file().unlink(missing_ok=True)
        os.environ.pop(ENV_KEY, None)
        return
    _write_sealed(value)
    os.environ[ENV_KEY] = value


def seal_plain_key() -> bool:
    """Move the key an app older than 2.2.3 left in `.env` into the sealed file. True when one was moved.

    ONLY IN THE INSTALLED APP (AIMEAT_AGENCY=1, set by the shell). In a dev run the data dir is the
    checkout and its `.env` is the fleet's: taking the key out of it would leave every agent without one.
    The line goes only after the sealed file is in place, so a failure leaves the key where it was."""
    if os.environ.get("AIMEAT_AGENCY") != "1" or not keystore.available():
        return False
    value = _in_env_file(ENV_KEY)
    if not value:
        return False
    _write_sealed(value)
    _write_env([ln for ln in _env_lines() if not ln.startswith(f"{ENV_KEY}=")])
    return True


def set_env_var(var: str, value: str) -> None:
    """One plain setting in `.env` and in this process. Never a secret: `save_key` is for the key."""
    lines = [ln for ln in _env_lines() if not ln.startswith(f"{var}=")]
    if value:
        lines.append(f"{var}={value}")
        os.environ[var] = value
    else:
        os.environ.pop(var, None)
    _write_env(lines)


def load_env_into_process() -> None:
    """The cockpit authors definitions with the model in-process, so it needs the key the children read."""
    key = get_env_key()
    if key:
        os.environ[ENV_KEY] = key
