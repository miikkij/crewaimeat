"""One question to the model, with its answer visible while it is written.

Writing a definition is one model call, and on 2.1.0 that call was 50 s of a silent page. OpenRouter
streams, so with this computer's key the page can say that the model is thinking, and then whom it has
written so far. The instance's own road answers in one piece (the connector's pass-through does not
stream), so there the page shows the running time and what the last calls took.

NO OUTPUT LIMIT (CLAUDE.md): the model's own ceiling is sent, only so that the provider does not put a
thrifty default of its own in its place. An answer that was cut is an error, never a short definition.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable

import requests

from crewaimeat.aimeatagency import modelkey, node, paths

CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
CEILING = 131072
SILENCE_S = 180  # no byte at all for this long: the call is dead
WHOLE_ANSWER_S = 900


class ModelError(RuntimeError):
    """The model gave no usable answer; the text says what came back."""


class NoModel(ModelError):
    """Nothing pays for a model yet."""


def ask(prompt: str, url: str | None = None, on_text: Callable[[str, bool], None] | None = None) -> dict:
    """{text, model, seconds}. `on_text(text so far, still thinking)` is called while it arrives."""
    st = modelkey.status(url)
    t0 = time.monotonic()
    if st["source"] == "computer":
        text, model = _openrouter(prompt, st["model"], on_text)
    elif st["source"] == "aimeat":
        text, model = _aimeat(prompt, url or _first())
    else:
        raise NoModel("no model yet: AIMEAT has no key for this person and this computer has none")
    seconds = round(time.monotonic() - t0, 1)
    remember(model or st["model"] or "?", seconds)
    return {"text": text, "model": model or st["model"], "seconds": seconds}


def _first() -> str:
    from crewaimeat.aimeatagency import store

    return store.instances()[0]["url"]


def _aimeat(prompt: str, url: str) -> tuple[str, str | None]:
    from crewaimeat.aimeatagency import computer

    body = node.rest(
        computer.holder(url),
        "POST",
        "/v1/llm/chat/completions",
        {"model": "aimeat", "messages": [{"role": "user", "content": prompt}], "temperature": 0.3},
        timeout=WHOLE_ANSWER_S,
    )
    choice = ((body or {}).get("choices") or [{}])[0]
    return _whole((choice.get("message") or {}).get("content"), choice.get("finish_reason")), (body or {}).get("model")


def _openrouter(prompt: str, model: str, on_text) -> tuple[str, str | None]:
    limit = next((m["output_limit"] for m in modelkey._known_models() if m["id"] == model), None) or CEILING
    r = requests.post(
        CHAT_URL,
        json={
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
            "max_tokens": limit,
            "stream": True,
        },
        headers={"Authorization": f"Bearer {paths.get_env_key()}", "X-Title": "aimeat-agency"},
        stream=True,
        timeout=(20, SILENCE_S),
    )
    with r:
        if r.status_code != 200:
            raise ModelError(f"OpenRouter HTTP {r.status_code}: {r.text[:600]}")
        r.encoding = "utf-8"
        text, finish, answered = "", None, None
        for line in r.iter_lines(decode_unicode=True):
            if not line or not line.startswith("data:"):
                continue  # OpenRouter's keep-alive comments
            data = line[5:].strip()
            if data == "[DONE]":
                break
            chunk = json.loads(data)
            if chunk.get("error"):
                raise ModelError(f"OpenRouter: {chunk['error']}")
            answered = chunk.get("model") or answered
            choice = (chunk.get("choices") or [{}])[0]
            text += (choice.get("delta") or {}).get("content") or ""
            finish = choice.get("finish_reason") or finish
            if on_text:
                on_text(text, not text)
    return _whole(text, finish), answered


def _whole(text: str | None, finish: str | None) -> str:
    if finish == "length":
        raise ModelError(f"the answer was cut at the model's own limit after {len(text or '')} characters")
    if not (text or "").strip():
        raise ModelError(f"the model answered nothing (finish_reason={finish!r})")
    return text or ""


# ── what a call has taken before, per model ──


def _times_path():
    return paths.state_dir() / "model-times.json"


def remember(model: str, seconds: float) -> None:
    t = paths.read_json(_times_path(), {})
    t[model] = [*t.get(model, []), seconds][-10:]
    paths.write_json(_times_path(), t)


# Until this computer has its own times: the middle of 4 to 10 agents written per model, 2026-12-22.
MEASURED = {"deepseek/deepseek-v4-pro": 37, "deepseek/deepseek-v4.1-flash": 26, "qwen/qwen4-35b-a3b": 14}


def usual_seconds(model: str | None) -> int | None:
    """The middle of the last calls on this computer, else the measured one; None for a model never timed."""
    got = sorted(paths.read_json(_times_path(), {}).get(model or "", []))
    return round(got[len(got) // 2]) if got else MEASURED.get(model or "")
