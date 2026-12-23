"""Which model the agents think with, and who pays for it.

ASKED OF AIMEAT FIRST. A person who has a key in AIMEAT needs none on this computer: the instance runs
the model for their agents with it (the node road, `llm_choice`), and `GET /v1/ai/capabilities` says, as
this computer's connection, whether that works now, which model answers and whose key pays. Until 2.1.0
the app asked for an OpenRouter key before anything else and never looked.

WHEN AIMEAT HAS NONE there are two ways, and the page offers both: add a key in AIMEAT (it then serves
every computer), or get one for this computer from OpenRouter. The second is one press: OpenRouter's own
sign-in page makes the key and hands it to the app (OAuth PKCE,
https://openrouter.ai/docs/guides/overview/auth/oauth), so nothing is copied. Pasting still works.

THE COMPUTER'S OWN KEY CARRIES A MODEL THE PERSON CHOSE. With `computer` in use the app writes one small
`llm_providers.json` beside its data: that is what makes this computer run its agents itself also when
the instance offers its road (`llm._node_road_choice`), and it names the chosen model. With `aimeat` in
use the file is removed. A choice made in AIMEAT for one agent still wins over both.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
import urllib.parse

import requests

from crewaimeat.aimeatagency import engine, node, paths, problems, store

# The owner's choice for this app, 2026-12-23. Measured on Finnish customer messages: 3 of 3 without a language
# error, where qwen4-35b-a3b (the default for a day) wrote words that do not exist into 4 of 4.
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash"
SUGGESTED = ("deepseek/deepseek-v4.1-flash", "qwen/qwen4-35b-a3b", "deepseek/deepseek-v4-pro")
MODELS_URL = "https://openrouter.ai/api/v1/models"
EXCHANGE_URL = "https://openrouter.ai/api/v1/auth/keys"
AUTH_URL = "https://openrouter.ai/auth"
OAUTH_TTL_S = 600  # OpenRouter's code lives ten minutes

_CACHE: dict[str, tuple[float, dict]] = {}
_LOCK = threading.Lock()


# ── the person's choice ──


def _settings_path():
    return paths.state_dir() / "settings.json"


def settings() -> dict:
    return paths.read_json(_settings_path(), {})


def save_settings(**kw) -> dict:
    s = {**settings(), **kw}
    paths.write_json(_settings_path(), s)
    return s


def computer_model() -> str:
    return settings().get("model") or DEFAULT_MODEL


# ── what AIMEAT can do ──


def aimeat(url: str, *, fresh: bool = False) -> dict:
    """{ok, model, provider, key_source, reason}: can AIMEAT run the model for this person's agents now."""
    from crewaimeat.aimeatagency import computer, link

    hit = _CACHE.get(url)
    if hit and not fresh and time.monotonic() - hit[0] < 60:
        return hit[1]
    h = computer.holder(url)
    if not h:
        return {"ok": False, "reason": "not_connected"}
    if link.opening():
        return {"ok": False, "reason": "not_read"}
    try:
        text = ((node.rest(h, "GET", "/v1/ai/capabilities") or {}).get("capabilities") or {}).get("text") or {}
    except (node.Refused, node.NoDaemon) as exc:
        return {"ok": False, "reason": "not_read", "detail": problems.say(exc, "modelkey.aimeat")}
    out = {
        "ok": bool(text.get("on")),
        "model": text.get("model"),
        "provider": text.get("provider"),
        "key_source": text.get("keySource"),
        "reason": None if text.get("on") else str(text.get("reason") or "NO_KEY"),
        "message": None if text.get("on") else text.get("message"),
    }
    _CACHE[url] = (time.monotonic(), out)
    return out


def _source(chosen: str | None, has_key: bool, ai: dict) -> str | None:
    """Who runs the model. WHO PAYS NEVER CHANGES BY ITSELF: a key on this computer is used until the person
    picks AIMEAT, and with AIMEAT picked a missing key there is said, not answered with this computer's key.
    An instance that could not be asked right now leaves things as they were."""
    if (chosen or ("computer" if has_key else "aimeat")) == "computer":
        return "computer" if has_key else None
    return "aimeat" if ai["ok"] or ai.get("reason") == "not_read" else None


def status(url: str | None = None, *, fresh: bool = False) -> dict:
    """{source: aimeat|computer|None, model, aimeat: {...}, computer: {has_key, model}}."""
    insts = store.instances()
    url = url or (insts[0]["url"] if insts else None)
    ai = aimeat(url, fresh=fresh) if url else {"ok": False, "reason": "not_connected"}
    has_key = bool(paths.get_env_key())
    source = _source(settings().get("source"), has_key, ai)
    apply(source)
    model = ai.get("model") if source == "aimeat" else (computer_model() if source == "computer" else None)
    return {
        "source": source,
        "model": model,
        "aimeat": ai,
        "computer": {"has_key": has_key, "model": computer_model(), "key_at": settings().get("key_at")},
    }


def apply(source: str | None) -> None:
    """Make the runtime follow: the providers file exists exactly while this computer's key is in use."""
    f = paths.data_dir() / "llm_providers.json"
    if source != "computer":
        f.unlink(missing_ok=True)
        return
    mid = computer_model()
    entry: dict = {"id": mid}
    ctx = next((m["output_limit"] for m in _known_models() if m["id"] == mid and m.get("output_limit")), None)
    if ctx:
        entry["context"] = ctx
    want = {
        "_note": "Written by aimeat-agency: the model chosen on its Model page, run with this computer's key.",
        "providers": [
            {
                "name": "openrouter",
                "type": "openrouter",
                "enabled": True,
                "api_key_env": paths.ENV_KEY,
                "models": [entry],
            }
        ],
    }
    if paths.read_json(f, None) != want:
        paths.write_json(f, want)
    paths.set_env_var("OPENROUTER_MODEL", mid if mid.startswith("openrouter/") else f"openrouter/{mid}")


def choose(source: str | None = None, model: str | None = None) -> None:
    kw: dict = {}
    if source in ("aimeat", "computer"):
        kw["source"] = source
    if model:
        kw["model"] = model.strip().removeprefix("openrouter/")
    if kw:
        save_settings(**kw)


# ── OpenRouter: the models, and a key with one press ──

_MODELS: tuple[float, list[dict]] = (0.0, [])


def _known_models() -> list[dict]:
    return _MODELS[1]


def models(*, timeout: float = 15) -> list[dict]:
    """OpenRouter's public list, cut to text models that can use tools: {id, name, in, out, suggested}."""
    global _MODELS
    if _MODELS[1] and time.monotonic() - _MODELS[0] < 3600:
        return _MODELS[1]
    r = requests.get(MODELS_URL, timeout=timeout)
    r.raise_for_status()
    out = []
    for m in (r.json() or {}).get("data") or []:
        if "tools" not in (m.get("supported_parameters") or []):
            continue
        if "text" not in ((m.get("architecture") or {}).get("output_modalities") or ["text"]):
            continue
        price = m.get("pricing") or {}
        out.append(
            {
                "id": m["id"],
                "name": m.get("name") or m["id"],
                "in": _per_million(price.get("prompt")),
                "out": _per_million(price.get("completion")),
                "output_limit": (m.get("top_provider") or {}).get("max_completion_tokens") or m.get("context_length"),
                "suggested": m["id"] in SUGGESTED,
            }
        )
    out.sort(key=lambda m: (SUGGESTED.index(m["id"]) if m["suggested"] else 99, m["name"].lower()))
    _MODELS = (time.monotonic(), out)
    return out


def _per_million(v) -> float | None:
    try:
        return round(float(v) * 1_000_000, 3)
    except (TypeError, ValueError):
        return None


_OAUTH: dict[str, dict] = {}


def oauth_start(port: int) -> dict:
    """A page to open. OpenRouter sends the browser back to /oauth/openrouter with a one-time code."""
    verifier, state = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    with _LOCK:
        for k in [k for k, v in _OAUTH.items() if time.time() - v["at"] > OAUTH_TTL_S]:
            _OAUTH.pop(k)
        _OAUTH[state] = {"verifier": verifier, "at": time.time()}
    q = {
        "callback_url": f"http://localhost:{port}/oauth/openrouter",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "key_label": "aimeat-agency",
        "state": state,
    }
    return {"url": f"{AUTH_URL}?{urllib.parse.urlencode(q)}", "state": state}


def oauth_finish(code: str, state: str) -> str:
    """The key for a code that came back with a state this app made. A state works once."""
    with _LOCK:
        row = _OAUTH.pop(state, None)
    if row is None or time.time() - row["at"] > OAUTH_TTL_S:
        raise ValueError("this sign-in was not started by this app, or it is too old")
    r = requests.post(
        EXCHANGE_URL,
        json={"code": code, "code_verifier": row["verifier"], "code_challenge_method": "S256"},
        timeout=20,
    )
    key = (r.json() or {}).get("key") if r.status_code == 200 else None
    if not key:
        raise RuntimeError(f"OpenRouter gave no key: HTTP {r.status_code}")
    return key


def save_key(key: str) -> None:
    paths.save_key(key)
    save_settings(source="computer", key_at=time.time())
    engine.quiet_env()
