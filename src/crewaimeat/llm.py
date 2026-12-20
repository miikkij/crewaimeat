"""LLM factory.

Two ways to choose models:

1. **Env (simple).** Default OpenRouter (one key, many models); `USE_XAI=1` for xAI directly. A single
   `OPENROUTER_MODEL` plus an optional `OPENROUTER_FALLBACK_MODELS` chain (OpenRouter's own `models` array,
   max 3, same-provider only).

2. **Provider config (OpenClaw-style, recommended).** Drop an `llm_providers.json` in the working dir (or
   point `LLM_PROVIDERS_FILE` at one) and `get_llm` builds a `MultiProviderLLM` that tries PROVIDERS in
   priority order, and within each provider its MODELS in priority order — falling through on ANY error,
   **across providers** (OpenRouter → another free → local Ollama → xAI). You decide the order; a paid model
   is used only if you list it. Each model carries its own **context window** so CrewAI never over-fills a
   small-context model (local Ollama is ~32k; the free OpenRouter models are 128k–256k, far under owl-alpha's
   1M). See `llm_providers.example.json`.

Both go through CrewAI's LLM. The provider config takes precedence when present.

Whichever way the model is chosen, `get_llm(agent_name=...)` installs the owner's directives on the
returned instance (crewaimeat.directives): every `call` for that agent carries them as a system
message. Before 2026-09-09 only a build_domain crew's task text did, and the 27 direct `llm.call`
sites (the julkaisupöytä writers among them) sent their prompts bare.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

from crewai import LLM
from crewai.llms.base_llm import BaseLLM
from pydantic import PrivateAttr

from crewaimeat.directives import install_directives

# The model the PROVIDER SAYS it actually used, from the completion response body. A ContextVar, not
# a plain global, because the fleet runs every agent as a thread in ONE process — a global would let
# one desk's article be stamped with another desk's model.
#
# WHY THIS EXISTS AT ALL: `getattr(llm, "model")` is the CONFIGURED id, and for a routing alias like
# `openrouter/openrouter/free` that is a POOL, not a model — it satisfies the provenance field
# without answering "who wrote this". CrewAI does not surface the routed model: LLMCallCompletedEvent
# is built with `model=self.model` (the configured value), and `.call()` returns only the text. The
# response body is the sole place the truth exists, so we read it there.
_LAST_RESPONSE_MODEL: ContextVar[str | None] = ContextVar("aimeat_last_response_model", default=None)


def last_response_model() -> str | None:
    """The model the provider reported on the most recent completion IN THIS CONTEXT, or None.

    None means "not observed" — never a licence to guess. Callers should fall back to the configured
    id and record THAT honestly rather than inventing a concrete model name."""
    return _LAST_RESPONSE_MODEL.get()


"""Who SERVED the last completion (openrouter/ollama/xai/...) — the endpoint that actually answered,
not the first one configured. Distinct from the model: "which model" and "who ran it" are different
questions, and with a fall-through chain the answer can be a different provider than the primary."""
_LAST_SERVED_PROVIDER: ContextVar[str | None] = ContextVar("aimeat_last_served_provider", default=None)


def resolved_provider() -> str | None:
    """The provider that served the most recent call in this context, or None if not observed."""
    return _LAST_SERVED_PROVIDER.get()


def resolved_model(llm) -> str | None:
    """The model that ACTUALLY served the last call, else the configured id.

    Read it straight after the generating call — that is the moment it is true, the same discipline
    as stamping `fetched_at` at scrape time. The fallback is deliberately the RAW configured string:
    `openrouter/openrouter/free` recorded as itself is honest and legible as a pool, whereas naming a
    concrete model because one "probably" ran would be a fabricated fact in a published record."""
    return last_response_model() or getattr(llm, "model", None)


def _install_response_model_capture(inner, *, say_for: str | None = None) -> None:
    """Wrap one provider client so each completion records the model the response reports.

    Best-effort by design: a CrewAI/OpenAI-SDK internal moved or made read-only must never break a
    crew's writing. It degrades to "not observed", the caller falls back to the configured id, and
    the failure is printed ONCE rather than per call.

    `say_for` names the agent whose run log should carry the model of EVERY call. On the node road the
    node picks the model, so the configured id says nothing and a hosted log could not answer "which
    model wrote this" (2026-10-02: the node served openrouter/free, and only the broken Finnish said so).
    """
    getter = getattr(inner, "_get_sync_client", None)
    if getter is None or getattr(inner, "_aimeat_model_capture", False):
        return

    def _note(reported: str) -> None:
        _LAST_RESPONSE_MODEL.set(reported)
        if say_for:
            print(f"[llm] {say_for}: the node answered with {reported}", file=sys.stderr)

    def patched(*a, **k):
        client = getter(*a, **k)
        try:
            completions = client.chat.completions
            if not getattr(completions, "_aimeat_wrapped", False):
                original_create = completions.create

                def create(*ca, **ck):
                    resp = original_create(*ca, **ck)
                    reported = getattr(resp, "model", None)
                    if reported:
                        _note(str(reported))
                    return resp

                completions.create = create
                # crewai 1.15 calls `with_raw_response.create` and parses the answer itself, so the wrap
                # above never ran and every record named the CONFIGURED id (found 2026-10-02 on the node
                # road, where the configured id is a placeholder). The raw answer's own body says the model.
                raw = completions.with_raw_response
                original_raw_create = raw.create

                def raw_create(*ca, **ck):
                    resp = original_raw_create(*ca, **ck)
                    try:
                        reported = json.loads(resp.text).get("model")
                    except Exception:  # noqa: BLE001 — an unreadable body is "not observed", never an error
                        reported = None
                    if reported:
                        _note(str(reported))
                    return resp

                raw.create = raw_create
                completions._aimeat_wrapped = True
        except Exception as exc:  # noqa: BLE001 — never let telemetry break generation
            if not getattr(inner, "_aimeat_capture_warned", False):
                print(
                    f"[llm] could not observe the response model ({type(exc).__name__}: {exc}); "
                    f"provenance will record the CONFIGURED id instead",
                    file=sys.stderr,
                )
                inner._aimeat_capture_warned = True
        return client

    try:
        inner._get_sync_client = patched
        inner._aimeat_model_capture = True
    except Exception:  # noqa: BLE001 — a frozen model object; configured id remains the fallback
        pass


# provider type -> model-id prefix.
# `nvidia` = NVIDIA NIM (build.nvidia.com): an OpenAI-compatible endpoint used the SAME way NVIDIA's own
# docs show — the bare model id (`z-ai/glm-5.2`) against base_url=integrate.api.nvidia.com. So NO prefix.
# (It used to be `openai/`, a litellm-era artifact that made `openai/z-ai/glm-5.2` — CrewAI 1.15 then
# rejected it as a non-existent OpenAI model and fell back to litellm; the bare id routes cleanly through
# CrewAI's openai_compatible provider, no litellm needed.)
_PREFIX = {
    "openrouter": "openrouter/",
    "ollama": "ollama/",
    "xai": "xai/",
    "openai": "",
    "generic": "",
    "nvidia": "",
}
_DEFAULT_BASE = {
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://localhost:11434",
    "nvidia": "https://integrate.api.nvidia.com/v1",
}
# fallback context window if a model/provider declares none (conservative)
_FALLBACK_CONTEXT = 32768

# NO ARBITRARY OUTPUT CAP. A number picked here is a guess about a model we have not measured, and
# the failure it causes is silent: the reply just stops, or never starts.
#
# Sending nothing is not the answer either — with no value, OpenRouter applied 2048 and a reply died
# mid-JSON after 1169 reasoning tokens (julkaisu.log, 2026-08-25). So we send a CEILING WE NEVER
# EXPECT TO REACH, whose only job is to stop a provider from imposing a thrifty default of its own.
#
# What a guessed cap costs, measured on one real prompt (z-ai/glm-5.3-flash, 2026-08-27):
#
#     max_tokens=16384  finish='length'  content=0 chars      reasoning=16385
#     max_tokens=32768  finish='stop'    content=9225 chars   reasoning=25600
#     max_tokens=(none) finish='stop'    content=11247 chars  reasoning=29409
#
# 16384 looked generous and emitted NOT ONE CHARACTER: on a reasoning model the thinking and the
# answer come out of the same budget, and the thinking alone wanted 29k. `max_tokens` is a CEILING,
# not a spend — a model that writes 800 tokens costs 800 whatever this says — so there is nothing to
# save by keeping it low, and a run to lose by getting it wrong.
#
# It cannot be derived from the context either, and this one took the fleet down. max_tokens is
# counted INSIDE the window together with the prompt (OpenRouter, 2026-08-27):
#
#     deepseek-v4-pro (1048576 ctx)  max_tokens=131072   OK
#     deepseek-v4-pro (1048576 ctx)  max_tokens=1048576  REFUSED "you requested about 1048…"
#     gpt-oss-120b     (131072 ctx)  max_tokens=32768    OK
#     gpt-oss-120b     (131072 ctx)  max_tokens=131072   REFUSED "you requested about 131078"
#
# A version of this file that sent the whole context reached a running fleet and refused EVERY call
# on EVERY endpoint, falling through the entire chain to a local Ollama that was not running —
# news-fetcher and space-weather-writer crash-looped until it was restarted. Half the window would
# have survived those two cases, but it is the same kind of answer: a number we compute without
# knowing the prompt, which a long enough prompt still collides with.
#
# SO WE SEND NOTHING. There is no value that cannot collide, so the safe value is no value: the
# provider then allows what the model actually allows. An endpoint may still state its own when a
# provider genuinely needs one — that is a measured fact about that endpoint, not a guess about all
# of them.
#
# (The 2026-08-25 note that OpenRouter imposes 2048 when sent nothing is why a ceiling was tried at
# all. Even were it still true, a truncated reply is a bad answer from one call; a computed ceiling
# that overshoots the window is every call on every endpoint failing at once. The blast radii are
# not comparable.)


def _providers_file() -> str | None:
    """Path to the provider-config JSON, or None. LLM_PROVIDERS_FILE wins; else ./llm_providers.json."""
    p = os.getenv("LLM_PROVIDERS_FILE") or "llm_providers.json"
    return p if os.path.isfile(p) else None


# ── per-agent model override (runtime, set from the TUI; gitignored under AIMEAT_HOME) ──────────
# A user can pin ONE agent to a specific model (or named profile) without editing the committed
# llm_providers.json. The override lives in <AIMEAT_HOME>/llm_overrides.json so every process that
# shares the home (the crew daemons + the TUI) reads the same file. Schema:
#   {"<agent>": {"kind": "model",   "label": "openrouter:openai/gpt-oss-120b",
#                "provider": {<one-model provider dict for _flatten_endpoints>}},
#    "<agent>": {"kind": "profile", "profile": "coding"}}
# The override is self-contained (the model entry carries its own provider/base_url/api_key_env/
# context) so resolving it needs no cross-reference to llm_providers.json.


def _overrides_file() -> str:
    """Path of the per-agent override store (<AIMEAT_HOME>/llm_overrides.json)."""
    from crewaimeat._home import aimeat_home

    return str(aimeat_home() / "llm_overrides.json")


def load_overrides() -> dict:
    """All per-agent overrides ({} when the file is absent/unreadable — overrides are optional)."""
    p = _overrides_file()
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def agent_override(agent_name: str | None) -> dict | None:
    """The override for one agent, or None."""
    ov = load_overrides().get(agent_name or "")
    return ov if isinstance(ov, dict) else None


def save_override(agent_name: str, spec: dict) -> None:
    """Pin `agent_name` to `spec` ({"kind": "model"|"profile", ...}) and persist. Creates the home dir."""
    p = _overrides_file()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    data = load_overrides()
    data[agent_name] = spec
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)


def clear_override(agent_name: str) -> bool:
    """Remove `agent_name`'s override (revert to llm_providers.json routing). True if one was removed."""
    data = load_overrides()
    if agent_name not in data:
        return False
    del data[agent_name]
    with open(_overrides_file(), "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    return True


def known_profiles() -> list[str]:
    """The profile names this machine's `llm_providers.json` declares, in file order ([] when it has
    none). Public because the node's picker offers them and only this side can see the file."""
    pf = _providers_file()
    if not pf or not os.path.isfile(pf):
        return []
    try:
        with open(pf, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return []
    profiles = cfg.get("profiles")
    return list(profiles) if isinstance(profiles, dict) else []


def available_models(cfg: dict | None = None) -> list[dict]:
    """The catalogue a picker offers: every distinct (provider-type, model-id) across all profiles
    (and a flat `providers` list), de-duplicated, each carrying a self-contained one-model provider
    dict ready to store as a `model` override. Pure data (reads cfg, not the network)."""
    if cfg is None:
        pf = _providers_file()
        cfg = {}
        if pf and os.path.isfile(pf):
            try:
                with open(pf, encoding="utf-8") as fh:
                    cfg = json.load(fh)
            except (OSError, ValueError):
                cfg = {}
    chains: list[list] = []
    profiles = cfg.get("profiles")
    if isinstance(profiles, dict):
        for prof in profiles.values():
            if isinstance(prof, dict):
                chains.append(prof.get("providers") or [])
    if cfg.get("providers"):
        chains.append(cfg.get("providers") or [])
    out: list[dict] = []
    seen: set = set()
    for providers in chains:
        for prov in providers or []:
            ptype = (prov.get("type") or "openrouter").lower()
            name = prov.get("name") or ptype
            base_url = prov.get("base_url") or _DEFAULT_BASE.get(ptype)
            keyenv = prov.get("api_key_env")
            prov_ctx = prov.get("context")
            for m in prov.get("models") or []:
                mid = m.get("id") if isinstance(m, dict) else m
                if not mid:
                    continue
                ctx = (m.get("context") if isinstance(m, dict) else None) or prov_ctx or _FALLBACK_CONTEXT
                key = (ptype, mid)
                if key in seen:
                    continue
                seen.add(key)
                single = {"type": ptype, "name": name, "models": [{"id": mid, "context": int(ctx)}]}
                if base_url:
                    single["base_url"] = base_url
                if keyenv:
                    single["api_key_env"] = keyenv
                out.append(
                    {
                        "label": f"{name}:{mid}",
                        "type": ptype,
                        "name": name,
                        "id": mid,
                        "context": int(ctx),
                        "base_url": base_url,
                        "api_key_env": keyenv,
                        "provider": single,
                    }
                )
    return out


def _declared_profile(agent_name: str | None) -> str | None:
    """The profile the CREW declares for itself (`LLM_PROFILE`, or `llm_profile` in a JSON crew).

    Best-effort by design: this resolves from the crews/ directory, which is present when the fleet
    runs from the repo but not when crewaimeat is installed as a library elsewhere. A missing crews/
    simply means "no declaration", never an error — routing must not depend on the caller's cwd.
    """
    if not agent_name:
        return None
    try:
        from crewaimeat.agent_manifest import manifest_for

        m = manifest_for(agent_name)
    except Exception:  # noqa: BLE001 — a routing lookup must never take the fleet down
        return None
    return m.llm_profile if m else None


# A JSON crew's own `llm_profile`, per process.
#
# `_declared_profile` resolves a declaration by reading `crews/<name>_crew.py` with ast, which works
# for a repo crew and CANNOT work for a node-backed one: its loader is five lines that name the agent
# and nothing else, and the declaration lives in the definition the runtime fetched a moment ago. So
# `run_json_agent` hands it here at start, and the resolver reads it at the same step it reads a
# repo crew's LLM_PROFILE. crew_def.py's own docstring called this "a later phase"; this is it.
_DOC_PROFILES: dict[str, str] = {}


def set_doc_profile(agent_name: str, profile: str | None) -> None:
    """Record (or clear) the profile the running JSON definition declares for `agent_name`."""
    if profile and isinstance(profile, str) and profile.strip():
        _DOC_PROFILES[agent_name] = profile.strip()
    else:
        _DOC_PROFILES.pop(agent_name, None)


def _profile_declared_anywhere(agent_name: str | None) -> str | None:
    """The crew's own declaration: a JSON definition's `llm_profile` first (it is the live one), then
    the repo crew's LLM_PROFILE."""
    if not agent_name:
        return None
    return _DOC_PROFILES.get(agent_name) or _declared_profile(agent_name)


def _select_chain(cfg: dict, agent_name: str | None) -> tuple[list, str]:
    """Pick the provider chain for a crew.

    NEW format — per-crew profiles:
        {"profiles": {"content": {"providers": [...]}, "coding": {"providers": [...]}},
         "default": "content", "crews": {"aimeat-app-builder": "coding", ...}}
    A crew listed in `crews` uses that profile; everything else uses `default`. So content crews route to
    grok and code crews route to a real coder.

    OLD format — one flat chain for all crews: {"providers": [...]} (still supported).

    A per-agent OVERRIDE (set from the TUI, stored under AIMEAT_HOME) wins over both formats — it
    pins one agent to a specific model or a named profile. See load_overrides().

    Returns (providers_list, profile_label).
    """
    ov = agent_override(agent_name)
    if ov:
        if ov.get("kind") == "model" and isinstance(ov.get("provider"), dict):
            return ([ov["provider"]], f"override:{ov.get('label', 'model')}")
        if ov.get("kind") == "profile":
            prof = (cfg.get("profiles") or {}).get(ov.get("profile"))
            if isinstance(prof, dict):
                return ((prof.get("providers") or []), f"override-profile:{ov.get('profile')}")

    # THE OWNER'S CHOICE, MADE ON THE NODE. Below the local override, which is this machine's own
    # pin and what a person sitting at it reaches for; above everything in the file, because a
    # choice the owner made about THIS agent is more specific than any map on the box. Their
    # DEFAULT is weaker and is resolved further down, beside the file's own default.
    from crewaimeat.llm_choice import node_choice

    choice, scope = node_choice(agent_name)
    if choice and scope == "agent":
        if choice.get("kind") == "model" and isinstance(choice.get("provider"), dict):
            return ([choice["provider"]], f"node:{choice.get('label', 'model')}")
        prof = (cfg.get("profiles") or {}).get(choice.get("profile"))
        if isinstance(prof, dict):
            return ((prof.get("providers") or []), f"node:{choice.get('profile')}")

    profiles = cfg.get("profiles")
    if isinstance(profiles, dict) and profiles:
        # PRECEDENCE, widest override first:
        #   1. a per-agent override from the TUI/cockpit (handled above)
        #   1b. the OWNER's own choice for THIS agent, made on the node (handled above)
        #   2. the `crews` map in llm_providers.json - the OPERATOR's override for this machine
        #   3. the crew's own declaration - a JSON definition's `llm_profile` first, else LLM_PROFILE
        #   4. the OWNER's DEFAULT on the node, below the crew's own declaration because a crew
        #      that states its need is stating it about itself
        #   5. the file's `default` profile
        # Step 3 is what stops the silent fallback: until 2026-08-22 an unmapped crew went straight to
        # `default` with no way to express intent in the crew itself, so 20 of 46 crews ran on a
        # profile nobody had chosen for them. A crew now carries its own answer, and llm_providers.json
        # becomes what its name suggests — providers, plus per-machine overrides.
        node_default = (
            choice.get("profile") if (choice and scope == "default" and choice.get("kind") == "profile") else None
        )
        machine_or_crew = (cfg.get("crews") or {}).get(agent_name or "") or _profile_declared_anywhere(agent_name)
        if not machine_or_crew and isinstance(profiles.get(node_default), dict):
            # The owner's default decides here, so it is labelled the owner's: _build_llm runs it or says
            # why it cannot, and never swaps its key for this machine's. A profile name this machine has
            # never had still falls through below, to run on something rather than nothing (as before).
            return ((profiles[node_default].get("providers") or []), f"node-default:{node_default}")
        name = machine_or_crew or cfg.get("default") or next(iter(profiles))
        prof = profiles.get(name)
        if not isinstance(prof, dict):  # bad mapping → fall back to default, then first profile
            name = cfg.get("default") or next(iter(profiles))
            prof = profiles.get(name) or next(iter(profiles.values()))
        return ((prof or {}).get("providers") or [], str(name))
    return (cfg.get("providers") or [], "providers")


def _flatten_endpoints(providers: list, for_tool_use: bool) -> list[dict]:
    """Turn a provider list (one profile's chain) into a flat, ordered list of endpoints (provider-major,
    model-minor).

    A provider whose `api_key_env` is set but missing is skipped (logged), not fatal — so a machine with no
    OpenRouter key still runs on its local Ollama provider. Each model may be a plain id string or an object
    `{"id": ..., "context": N}`; a provider-level `"context"` is the default for its string models.
    """
    eps: list[dict] = []
    for prov in providers or []:
        if not prov.get("enabled", True):
            continue
        ptype = (prov.get("type") or "openrouter").lower()
        prefix = _PREFIX.get(ptype, "")
        api_key = None
        keyenv = prov.get("api_key_env")
        if keyenv:
            api_key = os.getenv(keyenv)
            if not api_key:
                print(f"[llm] provider '{prov.get('name', ptype)}' skipped: env {keyenv} not set", file=sys.stderr)
                continue
        base_url = prov.get("base_url") or _DEFAULT_BASE.get(ptype)
        prov_ctx = prov.get("context")
        for m in prov.get("models", []):
            mid = m.get("id") if isinstance(m, dict) else m
            ctx = (m.get("context") if isinstance(m, dict) else None) or prov_ctx or _FALLBACK_CONTEXT
            # OpenRouter's meta-ROUTER slugs (`openrouter/free`, `openrouter/auto`) live UNDER the
            # `openrouter/` namespace ON OpenRouter, so litellm needs its provider prefix TOO ->
            # `openrouter/openrouter/free`. The generic startswith-skip below (which avoids double-
            # prefixing an already-litellm-formatted id) would wrongly leave `openrouter/free`, which
            # litellm parses as model `free` -> OpenRouter 404 "Model free not found". So for the
            # openrouter type, an `openrouter/`-namespaced slug still gets the prefix.
            if ptype == "openrouter" and mid.startswith("openrouter/"):
                lm = prefix + mid
            else:
                lm = mid if (not prefix or mid.startswith(prefix)) else prefix + mid
            ap: dict = {}
            if for_tool_use and ptype != "ollama":
                ap["parallel_tool_calls"] = False  # AIMEAT task writes race if batched in one turn
            if ptype == "openrouter":
                # Make OpenRouter return the AUTHORITATIVE per-call cost in usage.cost (proven: litellm
                # preserves it, CrewAI's _usage_to_dict copies it into the event usage) so the ledger
                # records REAL spend — no litellm price DB, which doesn't even know z-ai/glm-5.2. Same
                # flag the direct seedream/vision calls already use.
                ap["extra_body"] = {"usage": {"include": True}}
            eps.append(
                {
                    "label": f"{prov.get('name', ptype)}:{mid}",
                    "provider": ptype,  # who SERVES it (openrouter/ollama/xai/...) — the provenance `provider`
                    "model": lm,
                    "base_url": base_url,
                    "api_key": api_key,
                    "context": int(ctx),
                    "additional_params": ap,
                }
            )
    return eps


class MultiProviderLLM(BaseLLM):
    """A CrewAI LLM that tries an ordered list of (provider, model) endpoints, falling through on any error.

    Composition, not inheritance of `LLM` (whose factory would re-dispatch a subclass): it holds one real
    `LLM` per endpoint and, on each `call`, walks them in priority order — so a local Ollama model can back
    up an OpenRouter/xAI one (or vice versa). `get_context_window_size` returns the PRIMARY (first)
    endpoint's window, so CrewAI uses the model-in-use's real limit (e.g. grok's 1M, not the 32k Ollama
    floor); a rare fallback to a much smaller model is best-effort (an over-long prompt errors there and the
    chain falls through).
    """

    _llms: list = PrivateAttr(default_factory=list)
    _labels: list = PrivateAttr(default_factory=list)
    _providers: list = PrivateAttr(default_factory=list)
    _context_window: int = PrivateAttr(default=_FALLBACK_CONTEXT)

    def __init__(self, endpoints: list[dict], temperature: float):
        llms, labels, models, contexts, providers = [], [], [], [], []
        for ep in endpoints:
            # NB: context is enforced via get_context_window_size() below (the outer LLM CrewAI queries),
            # not as a constructor kwarg — the concrete completion class would leak it into the API call.
            kw: dict = dict(model=ep["model"], temperature=temperature)
            # Local Ollama models emit tool calls FAR more reliably when cool: a small model at temp ~0.5
            # tends to "narrate" the call as text ({"name": "fetch_article_text", ...}) instead of emitting
            # a structured tool call. Cap Ollama endpoints to a low temperature (override via OLLAMA_TEMPERATURE).
            if str(ep["model"]).startswith("ollama/"):
                cool = float(os.getenv("OLLAMA_TEMPERATURE", "0.1"))
                kw["temperature"] = min(temperature, cool)
            # NO OUTPUT CAP unless this endpoint states one. See the note above: every value we
            # computed ourselves was wrong in a different way, and the last one refused every call
            # on every endpoint at once. Ollama is untouched here too — a local server allocates
            # against the number, so it sets its own in the config.
            else:
                stated = ep.get("max_tokens") or os.getenv("AIMEAT_MAX_TOKENS")
                if stated:
                    kw["max_tokens"] = int(stated)
            if ep.get("base_url"):
                kw["base_url"] = ep["base_url"]
            if ep.get("api_key"):
                kw["api_key"] = ep["api_key"]
            if ep.get("additional_params"):
                kw["additional_params"] = ep["additional_params"]
            # SKIP an endpoint that can't even be CONSTRUCTED (e.g. a litellm-routed model like xai/grok-4.3
            # when litellm is broken) and keep the rest of the chain — otherwise one bad provider would abort
            # the whole config and silently drop EVERY crew to the env fallback (this hid a 2-week outage).
            try:
                llm = LLM(**kw)
            except Exception as e:  # noqa: BLE001
                print(
                    f"[llm] endpoint '{ep['label']}' could not initialise ({type(e).__name__}); skipping",
                    file=sys.stderr,
                )
                continue
            _install_response_model_capture(llm)
            llms.append(llm)
            labels.append(ep["label"])
            providers.append(ep.get("provider"))
            models.append(ep["model"])
            contexts.append(ep["context"])
        if not llms:  # nothing usable in the whole chain → let get_llm fall back to env config
            raise RuntimeError("no usable LLM endpoints in the provider chain (all failed to initialise)")
        super().__init__(model=models[0], temperature=temperature)
        self._llms = llms
        self._labels = labels
        self._providers = providers
        self._context_window = contexts[0]  # the first ENDPOINT THAT INITIALISED (the effective primary)

    def call(self, *args, **kwargs):
        last: Exception | None = None
        # Clear first: a stale value from an EARLIER call would silently stamp this article with the
        # previous one's model — worse than recording nothing, because it reads as observed fact.
        _LAST_RESPONSE_MODEL.set(None)
        _LAST_SERVED_PROVIDER.set(None)
        for i, (llm, label) in enumerate(zip(self._llms, self._labels)):
            try:
                out = llm.call(*args, **kwargs)
                # Record the provider only on SUCCESS, and only the endpoint that actually answered —
                # after a fall-through the primary is not who served it.
                _LAST_SERVED_PROVIDER.set(self._providers[i] if i < len(self._providers) else None)
                return out
            except Exception as e:  # fall through to the next endpoint
                last = e
                more = i + 1 < len(self._llms)
                print(
                    f"[llm] endpoint '{label}' failed ({type(e).__name__}); "
                    f"{'falling back to next' if more else 'no more endpoints'}",
                    file=sys.stderr,
                )
        assert last is not None
        raise last

    def get_context_window_size(self) -> int:
        return self._context_window

    def get_token_usage_summary(self):
        """The usage of every endpoint that answered, summed.

        crewai asks the agent's LLM (`Crew.calculate_usage_metrics`), which is this wrapper, and the
        wrapper makes no request of its own: each endpoint's `LLM` counts its own calls. Without this the
        sum was the wrapper's empty counter, so a run's token counts read zero (spec doc-mxjmoayizfx0)."""
        total = super().get_token_usage_summary()
        for llm in self._llms:
            try:
                total.add_usage_metrics(llm.get_token_usage_summary())
            except Exception:  # noqa: BLE001 — an endpoint without a counter adds nothing
                continue
        return total

    def supports_function_calling(self) -> bool:
        try:
            return self._llms[0].supports_function_calling()
        except Exception:
            return True

    def supports_stop_words(self) -> bool:
        try:
            return self._llms[0].supports_stop_words()
        except Exception:
            return True


def get_llm(
    for_tool_use: bool = True,
    temperature: float | None = None,
    agent_name: str | None = None,
    owner: str | None = None,
) -> BaseLLM:
    """Build an LLM instance, with the owner's directives installed on it.

    for_tool_use=True (default) adds parallel_tool_calls=False for the tool-calling crews. Pass False for a
    plain completion (e.g. README expansion): OpenAI-compatible endpoints reject parallel_tool_calls when no
    tools are supplied.

    `temperature` overrides the LLM_TEMPERATURE env default — the task-nature gate uses this to run factual
    work cool (~0.15) and creative work warm (~0.7).

    `agent_name` selects the per-crew provider profile from llm_providers.json (e.g. content crews -> grok,
    code crews -> a real coder). When omitted (the deterministic content pipelines call get_llm() directly),
    the `default` profile is used.

    `agent_name` ALSO names whose directives ride on every call: the returned instance's `call` prepends
    the owner's merged directives as a system message (crewaimeat.directives). `owner` disambiguates the
    credential on a daemon that serves more than one owner; the scaffold passes it, a pipeline may omit it.
    With no agent_name there is nobody to fetch for, and the instance is returned bare.
    """
    llm = _build_llm(for_tool_use, temperature, agent_name)
    if agent_name:
        from crewaimeat import llm_road

        llm_road.report(agent_name, "node" if _node_road_choice(agent_name) else "machine")
    llm = install_directives(llm, agent_name, owner)
    # A run on the `on_task` path counts the calls its tool makes on this LLM (run_stats.CodeCalls).
    from crewaimeat.run_stats import watch_llm

    watch_llm(llm)
    return llm


class DeferredLLM(BaseLLM):
    """An LLM that is chosen at its first use, not when it is handed out.

    WHY. Choosing a model is not free: `get_llm` builds the profile's whole fallback chain, one crewai
    `LLM` per endpoint, and each builds two HTTP clients whose SSL context loads the CA bundle. Measured
    2026-12-20 on this machine: 1.2 to 3.5 s per `get_llm`, and a worker's start called it for the
    liaison, whose model a task-runner's run never calls (its plan is made in code and its run is
    closed in code), and again for a run that `CrewSpec.on_task` answered in code. Handed this instead,
    such a run chooses nothing; a run that does call the model chooses at that call, as before.

    `resolve` is the call that chooses (a `get_llm(...)`); it runs once, under a lock, and what it
    raises (an owner's choice that cannot run here) is raised at that first use. Until then `model` is
    a label, `chosen` is False and the usage is zero; once chosen, `model` names the real model."""

    _resolve: Any = PrivateAttr(default=None)
    _real: Any = PrivateAttr(default=None)
    _choose_lock: Any = PrivateAttr(default=None)

    def __init__(self, resolve: Callable[[], BaseLLM], label: str = "chosen at first use"):
        super().__init__(model=label)
        self._resolve = resolve
        self._choose_lock = threading.Lock()

    @property
    def chosen(self) -> bool:
        return self._real is not None

    def _llm(self) -> BaseLLM:
        if self._real is None:
            with self._choose_lock:
                if self._real is None:
                    real = self._resolve()
                    self._real = real
                    try:
                        self.model = real.model
                    except Exception:  # noqa: BLE001 — a label left in place names nothing wrong
                        pass
        return self._real

    def call(self, *args, **kwargs):
        return self._llm().call(*args, **kwargs)

    async def acall(self, *args, **kwargs):
        return await self._llm().acall(*args, **kwargs)

    def supports_function_calling(self) -> bool:
        return self._llm().supports_function_calling()

    def supports_stop_words(self) -> bool:
        return self._llm().supports_stop_words()

    def get_context_window_size(self) -> int:
        return self._llm().get_context_window_size()

    def get_token_usage_summary(self):
        if self._real is None:
            return super().get_token_usage_summary()
        return self._real.get_token_usage_summary()


def model_of(llm: Any) -> str | None:
    """The model an LLM runs, or None for a DeferredLLM nothing has used: it has chosen none."""
    if isinstance(llm, DeferredLLM) and not llm.chosen:
        return None
    return getattr(llm, "model", None)


def report_road(agent_name: str | None) -> None:
    """Tell the node which road this agent's model calls take, without building a model.

    A worker's start used to say it as a side effect of building the liaison's model. That model is now
    chosen at its first use (DeferredLLM), and a run that calls no model never builds one, so the start
    says it here: one read of the owner's choice (`llm_choice.node_choice`, cached for the process), and
    a report only when it differs from what the node last accepted (`llm_road.report`). A status report
    never stops a start: what goes wrong is said, and the start goes on."""
    if not agent_name:
        return
    from crewaimeat import llm_road

    try:
        llm_road.report(agent_name, "node" if _node_road_choice(agent_name) else "machine")
    except Exception as exc:  # noqa: BLE001
        print(f"[llm] {agent_name}: model road not reported ({exc!r})", file=sys.stderr)


class OwnerChoiceUnavailable(RuntimeError):
    """The owner chose how this agent thinks, and that choice cannot run here. Never answered by running
    something else: the something else is this machine's key, which is the place's, not the owner's."""


def _node_road_choice(agent_name: str | None) -> dict | None:
    """The `{kind:'node'}` road for this agent, or None for this machine's own routing.

    In order: a person at this machine pinned a model (llm_overrides.json) -> this machine. The owner
    CHOSE the node road, for this agent or as their default -> the node, and nothing here replaces it.
    NOBODY chose, and the node offers its own road because the agent holds ai:use and a key pays ->
    this machine, when it can route the agent itself (`_machine_routes`); else the node.

    WHY THE NODE'S OFFER YIELDS. Measured 2026-10-04 on aimeat.io: with nothing chosen the node answers
    every agent holding ai:use with its road, and the fleet's agents hold `*`. From the moment crewaimeat
    began asking (2026-10-02) the whole fleet left its llm_providers.json profiles -- the crew's declared
    LLM_PROFILE, the Finnish-prose routing -- and the Sanomat edition failed on the node road. Which model
    runs is the owner's call; an offer nobody accepted is not one.
    """
    if not agent_name or agent_override(agent_name):
        return None
    from crewaimeat.llm_choice import is_node_road, node_choice

    choice, scope = node_choice(agent_name)
    if not is_node_road(choice):
        return None
    if scope == "node" and _machine_routes(agent_name):
        if agent_name not in _NODE_OFFER_SAID:
            _NODE_OFFER_SAID.add(agent_name)
            print(
                f"[llm] {agent_name}: the node offers its own road, but nothing is chosen and this machine "
                "routes the agent itself (llm_providers.json), so this machine's profile runs it. Choose the "
                "node road for the agent on its page to send its calls there.",
                file=sys.stderr,
            )
        return None
    return choice


# Agents whose "the node offers its road, this machine runs it" has been said in this process.
_NODE_OFFER_SAID: set[str] = set()


def _machine_routes(agent_name: str) -> bool:
    """Can this machine route `agent_name` itself: a providers file whose chain for it holds at least one
    enabled provider with models and its key present (or no key needed, a local Ollama). Quiet, and never
    raises: a file that cannot be read is "no", and the node's offer stands."""
    pf = _providers_file()
    if not pf:
        return False
    try:
        with open(pf, encoding="utf-8") as fh:
            cfg = json.load(fh)
        providers, _profile = _select_chain(cfg, agent_name)
    except Exception:  # noqa: BLE001 -- unreadable routing is no routing; the build path says why
        return False
    for prov in providers or []:
        if not isinstance(prov, dict) or not prov.get("enabled", True) or not prov.get("models"):
            continue
        keyenv = prov.get("api_key_env")
        if not keyenv or os.getenv(keyenv):
            return True
    return False


def _node_road_llm(choice: dict, agent_name: str, temperature: float) -> BaseLLM:
    """THE NODE ROAD: the crew's calls go to the node's /v1/llm with the agent's own credential, and the
    node picks the model and the key -- the agent's own, the owner's own, then the place's from the
    owner's allowance -- and records the call under the agent (aimeat-crewai 0.32.0 `llm_for_choice`).

    Nothing here falls back. No token, a refused `ai:use`, a node that does not answer: each one is the
    node's answer, and the run fails with it. A provider key on this machine would be the place's key
    paying for a run the owner routed to their own.
    """
    try:
        from aimeat_crewai import llm_for_choice
    except ImportError as exc:
        raise OwnerChoiceUnavailable(
            f"{agent_name}: the owner routes this agent's model calls through the node, and this runtime "
            "cannot (aimeat-crewai 0.32.0 has the node road). Not using this machine's key instead."
        ) from exc
    try:
        llm = llm_for_choice(choice, agent_name=agent_name, temperature=temperature)
    except Exception as exc:  # noqa: BLE001 -- AiError and its kin: no token, no address
        raise OwnerChoiceUnavailable(
            f"{agent_name}: the owner routes this agent's model calls through the node, and the node "
            f"cannot be reached as this agent: {exc}. Not using this machine's key instead."
        ) from exc
    # The node chooses the model, so the configured id is a placeholder: record the one its answer
    # names, for the deliverable's provenance (resolved_model).
    _install_response_model_capture(llm, say_for=agent_name)
    role = choice.get("role")
    print(f"[llm] {agent_name} -> node road{f' (role {role})' if role else ''}", file=sys.stderr)
    return llm


def _unrunnable(profile: str, providers: list) -> str:
    """Why the owner's chosen chain has nothing to run, in words they can act on."""
    unset = sorted(
        {str(p.get("api_key_env")) for p in providers or [] if p.get("api_key_env") and not os.getenv(p["api_key_env"])}
    )
    if unset:
        return f"its key variable{'s' if len(unset) > 1 else ''} {', '.join(unset)} {'are' if len(unset) > 1 else 'is'} not set on this machine"
    if not providers:
        return "this machine has no such profile"
    return "none of its models could be started here"


def _build_llm(for_tool_use: bool, temperature: float | None, agent_name: str | None) -> BaseLLM:
    """The model choice alone: get_llm() as it was before directives rode on the instance."""
    temperature = temperature if temperature is not None else float(os.getenv("LLM_TEMPERATURE", "0.5"))

    # --- Per-agent MODEL override (e.g. the agency's local-Ollama pick) — wins over everything, needs NO
    # llm_providers.json. This MUST be honored here: previously a model override was only consulted inside
    # the providers-file branch below, so on a machine WITHOUT llm_providers.json (the installed appliance!)
    # the Ollama choice was silently ignored and we fell through to the cloud OPENROUTER_API_KEY → crash.
    # (A "profile" override still needs the providers file to resolve, so it stays in _select_chain.)
    ov = agent_override(agent_name)
    if ov and ov.get("kind") == "model" and isinstance(ov.get("provider"), dict):
        eps = _flatten_endpoints([ov["provider"]], for_tool_use)
        if eps:
            print(
                f"[llm] {agent_name or '?'} -> override {ov.get('label', 'model')} (no providers file needed)",
                file=sys.stderr,
            )
            return MultiProviderLLM(eps, temperature)

    # --- THE NODE ROAD: the owner's {kind:'node'} choice, before the providers file and the environment. ---
    road = _node_road_choice(agent_name)
    if road is not None:
        return _node_road_llm(road, str(agent_name), temperature)

    # --- Provider config (per-crew profile -> priority chain across providers + models) — wins when present ---
    pf = _providers_file()
    if pf:
        try:
            cfg = json.loads(open(pf, encoding="utf-8").read())
            providers, profile = _select_chain(cfg, agent_name)
            # `node:` / `node-default:` -- the OWNER chose this, on their node. If it cannot run here the
            # run fails with why; it is never quietly replaced by the env fallback below, whose key is
            # this machine's (on a hosted place: the place's), not the one the owner picked.
            owners = profile.startswith(("node:", "node-default:"))
            eps = _flatten_endpoints(providers, for_tool_use)
            if eps:
                if agent_name:
                    print(f"[llm] {agent_name} -> profile '{profile}' (primary {eps[0]['label']})", file=sys.stderr)
                try:
                    return MultiProviderLLM(eps, temperature)
                except RuntimeError as exc:
                    if owners:
                        raise OwnerChoiceUnavailable(
                            f"{agent_name}: the owner's model choice '{profile}' cannot run here: {exc}"
                        ) from exc
                    raise
            if owners:
                raise OwnerChoiceUnavailable(
                    f"{agent_name}: the owner's model choice '{profile}' cannot run here: "
                    f"{_unrunnable(profile, providers)}. Not using another key instead."
                )
            print(f"[llm] {pf}: profile '{profile}' has no usable endpoints; using env config", file=sys.stderr)
        except OwnerChoiceUnavailable:
            raise
        except Exception as e:
            print(f"[llm] failed to load {pf} ({e}); using env config", file=sys.stderr)

    # --- Option: xAI directly ------------------------------------------
    if os.getenv("USE_XAI") not in (None, "", "0", "false", "False"):
        api_key = os.getenv("XAI_API_KEY")
        if not api_key:
            raise RuntimeError("USE_XAI is on but XAI_API_KEY is missing. Set the key in the .env file.")
        model = os.getenv("XAI_MODEL", "xai/grok-4-fast")
        return LLM(model=model, api_key=api_key, temperature=temperature)

    # --- Option: NVIDIA NIM (build.nvidia.com free tier) ---------------
    # Appliance-friendly: works with just NVIDIA_KEY in the env, no llm_providers.json. Slow but free —
    # the first-run wizard offers it as the gentle middle option between local Ollama and a paid cloud key.
    # Routed through the SAME proven MultiProviderLLM path an llm_providers.json nvidia entry would use.
    if os.getenv("NVIDIA_KEY"):
        model = os.getenv("NVIDIA_MODEL", "z-ai/glm-5.2")
        prov = {
            "type": "nvidia",
            "name": "nvidia",
            "base_url": os.getenv("NVIDIA_BASE_URL", _DEFAULT_BASE["nvidia"]),
            "api_key_env": "NVIDIA_KEY",
            "models": [{"id": model}],
        }
        eps = _flatten_endpoints([prov], for_tool_use)
        if eps:
            print(f"[llm] {agent_name or '?'} -> NVIDIA NIM ({model}) (no providers file needed)", file=sys.stderr)
            return MultiProviderLLM(eps, temperature)

    # --- Default: OpenRouter -------------------------------------------
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        raise RuntimeError(
            "No LLM provider is configured. Set one of: a local Ollama model, NVIDIA_KEY "
            "(build.nvidia.com, free), OPENROUTER_API_KEY, USE_XAI=1 with XAI_API_KEY, or an llm_providers.json."
        )
    # Owner 2026-09-18: x-ai/grok-4-fast answers 404 (deprecated on OpenRouter).
    model = os.getenv("OPENROUTER_MODEL", "openrouter/deepseek/deepseek-v4-pro")
    base_url = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    kwargs: dict = dict(model=model, base_url=base_url, api_key=api_key, temperature=temperature)
    additional: dict = {}
    if for_tool_use:
        additional["parallel_tool_calls"] = False
    fallback = [m.strip() for m in os.getenv("OPENROUTER_FALLBACK_MODELS", "").split(",") if m.strip()]
    # The REAL per-call cost in usage.cost, as the providers-file path already asks for (df602c9). This
    # single-model path is the one the installed app uses, and without it every call reached the ledger
    # unpriced: cost_usd 0, unpriced_calls = calls (measured on a local node, 2026-09-18).
    extra_body: dict = {"usage": {"include": True}}
    if fallback:
        extra_body["models"] = fallback[:3]  # OpenRouter caps the models array at 3
    additional["extra_body"] = extra_body
    if additional:
        kwargs["additional_params"] = additional
    # is_litellm: crewai now picks its NATIVE OpenAICompatibleCompletion for an openrouter/ model, and
    # that class keeps only the token counts of `usage` — OpenRouter's `usage.cost` never reaches the
    # ledger (measured 2026-09-18: native event usage has no cost; the litellm class carries
    # cost=0.00022176 for the same call). The litellm client is what df602c9 was proven with.
    return LLM(**kwargs, is_litellm=True)
