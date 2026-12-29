"""Playwright browser tool for crewaimeat — plan-then-execute, concurrency-safe.

A CrewAI tool that runs an ORDERED list of browser actions in ONE headless Chromium session
(navigate / get_content / click / fill / wait / screenshot[+describe]). Designed for the daemon's
concurrent pool: it uses the SYNC Playwright API (each worker thread gets its own driver), launches a
fresh browser per call (no shared browser across threads), and persists login state only when an
explicit ``profile`` is given (``logs/.browser/<profile>.json``) — so the default is a clean, race-free
session. Stateful actions (click/fill) are never blindly retried; the sequence stops on their failure
and returns partial results so the planning agent can adapt.

Where it may go: with a domain list (``BROWSER_ALLOWED_DOMAINS``) only the hosts on it, without one any
address, the owner's own network included. On a rented computer (``CREW_DEFINITIONS_ONLY``) nothing inside
the machine or its network, with or without a list: the browser then runs through
``public_net.GuardedProxy``, which checks every request, so a redirect's later hops, a picture and a
script's own request as well. Playwright's route handler is not used for that, because it is not called for
a redirect's later hops. The proxy connects directly, not through a company proxy.

The address where a cloud machine serves its credentials is refused on every computer. Without the proxy
Chromium never connects to it by its number, and a page that a hostname led there is not read out.

The ``screenshot`` action can optionally ``describe`` the image with a vision-language model
(qwen-vl by default) via OpenRouter — far more useful than OCR for "what is on this page" questions:
it reads layout, buttons, error banners, and rendered state, not just literal text.
"""

from __future__ import annotations

import base64
import contextlib
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import requests
from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from crewaimeat import public_net, runtime_features
from crewaimeat.ledger_report import report_llm_usage

# Safe-to-retry (idempotent reads/waits); stateful actions must NOT be blindly retried.
_RETRYABLE = {"navigate", "get_content", "wait"}

# Default vision-language model on OpenRouter (qwen-vl). Near-free (~$0.13/M tokens) and strong on
# UI screenshots; override with VISION_MODEL (e.g. qwen/qwen3-vl-8b-instruct is cheaper still).
_DEFAULT_VISION_MODEL = "qwen/qwen3-vl-30b-a3b-instruct"


_METADATA_REFUSED = "the host is the address where a cloud machine serves its own credentials"


def _describe_image(path: str, prompt: str, agent: str | None = None) -> str:
    """Describe a screenshot with a vision-language model.

    On the agent's node road the node describes it (POST /v1/ai/complete with the image; the node picks
    its vision model and its key pays). Otherwise OPENROUTER_API_KEY / OPENROUTER_BASE_URL with
    VISION_MODEL (default qwen-vl). Sends the PNG inline as a base64 data URI. Returns the model's
    description, or an explanatory message on any failure (never raises).
    """
    from crewaimeat import node_ai

    route = node_ai.road(agent)
    if route == node_ai.NONE:
        return f"(describe unavailable — {node_ai.no_route('screenshot describe', agent)})"
    if route == node_ai.NODE:
        try:
            uri = "data:image/png;base64," + base64.b64encode(Path(path).read_bytes()).decode()
            text = node_ai.complete_with_images(node_ai.agent_of(agent), prompt, [uri])
        except node_ai.NodeAiError as exc:
            return f"(describe failed on the node: {exc})"
        except OSError as exc:
            return f"(describe failed: {exc})"
        return text.strip() or "(describe returned empty)"
    api_key = os.getenv("OPENROUTER_API_KEY")
    base = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
    # VISION_MODEL is the OpenRouter REST id ("provider/model"); strip a litellm-style "openrouter/" prefix.
    model = os.getenv("VISION_MODEL", _DEFAULT_VISION_MODEL)
    if model.startswith("openrouter/"):
        model = model[len("openrouter/") :]
    try:
        data_uri = "data:image/png;base64," + base64.b64encode(Path(path).read_bytes()).decode()
        body = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_uri}},
                    ],
                }
            ],
            # Authoritative cost for the ledger (this direct call bypasses CrewAI's hook).
            "usage": {"include": True},
        }
        r = requests.post(
            f"{base}/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                # OpenRouter app attribution — without these the dashboard shows App "Unknown".
                # Cosmetic only (does not affect auth or routing), but keeps our usage labelled.
                "HTTP-Referer": "https://github.com/crewaimeat",
                "X-Title": "crewaimeat web-tester",
            },
            json=body,
            timeout=60,
        )
        if r.status_code != 200:
            return f"(describe failed — vision model {model} returned HTTP {r.status_code}: {r.text[:200]})"
        resp_json = r.json()
        report_llm_usage(model, resp_json.get("usage"))
        return (resp_json["choices"][0]["message"]["content"] or "").strip() or "(describe returned empty)"
    except Exception as exc:  # noqa: BLE001 — vision is best-effort; never crash the action
        return f"(describe failed: {exc})"


class BrowserAction(BaseModel):
    action: Literal["navigate", "get_content", "click", "fill", "wait", "screenshot"]
    url: str | None = Field(None, description="URL for navigate / optional pre-nav for get_content")
    selector: str | None = Field(None, description="CSS selector for click / fill")
    value: str | None = Field(None, description="Value to type for fill")
    timeout_ms: int = Field(15000, description="Per-action timeout in milliseconds")
    describe: bool = Field(False, description="screenshot only: also describe the image with a vision model (qwen-vl)")
    describe_prompt: str | None = Field(
        None, description="screenshot+describe only: what to ask the vision model (default: describe the page)"
    )


class BrowserPlanInput(BaseModel):
    actions: list[BrowserAction] = Field(..., description="Ordered actions run in ONE browser session.")
    profile: str | None = Field(
        None,
        description="Named login profile to load+save (persists cookies across runs). Omit for a clean isolated session.",
    )
    headed: bool = Field(False, description="Show a visible browser window (debug). Default headless.")


class PlaywrightBrowserTool(BaseTool):
    """Drive a real headless browser through an ordered action plan (plan-then-execute)."""

    name: str = "Browser"
    description: str = (
        "Use a real headless browser to test or operate a web app: navigate, read JS-rendered content, "
        "click elements, fill form fields, wait, and screenshot (optionally describe the image with a "
        "vision model). Provide the FULL ordered list of actions in one call (plan-then-execute) — they "
        "run in a single browser session. Returns a per-action ✓/✗ report. For login flows that should "
        "persist across calls, pass a `profile` name."
    )
    args_schema: type[BaseModel] = BrowserPlanInput

    # Config — overridable when a crew constructs the tool.
    storage_dir: str = "logs/.browser"
    allowed_domains: tuple[str, ...] = ()  # empty = allow all; else only these hosts may be navigated
    # Who the screenshot describe runs as: the node's door needs the agent, and the owner's road for
    # THIS agent decides which pocket pays (crewaimeat.node_ai). Unset, the kickoff's own agent is used.
    agent_name: str | None = None

    # --- helpers ---
    def _refused(self, url: str) -> str:
        """Why this browser may not open `url`, or "" when it may."""
        host = (urlparse(url).hostname or "").lower()
        if self.allowed_domains and not any(host == d or host.endswith("." + d) for d in self.allowed_domains):
            return f"{url} not in allowed domains"
        if runtime_features.definitions_only():
            try:
                public_net.check_url(url)
            except public_net.AddressRefused as exc:
                return str(exc)
        elif public_net.names_metadata(url):
            return _METADATA_REFUSED
        return ""

    @staticmethod
    def _withheld(answers: list) -> str:
        """Why this session's page may not be read out, or "": something in it came from the metadata
        address. `answers` are the plain-http responses so far; that address serves nothing else."""
        for response in answers:
            try:
                address = (response.server_addr() or {}).get("ipAddress")
                if address and public_net.is_metadata(address.strip("[]")):
                    return _METADATA_REFUSED
            except Exception:  # noqa: BLE001, S112 -- a response whose page is gone has no address to read
                continue
        return ""

    def _storage_path(self, profile: str | None) -> str | None:
        if not profile:
            return None
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in profile)
        d = Path(self.storage_dir)
        d.mkdir(parents=True, exist_ok=True)
        return str(d / f"{safe}.json")

    def _do(self, page, a: BrowserAction, answers: list | None = None) -> str:
        from playwright.sync_api import Error as PWError
        from playwright.sync_api import TimeoutError as PWTimeout

        attempts = 2 if a.action in _RETRYABLE else 1
        last = ""
        for _ in range(attempts):
            try:
                if a.action == "navigate":
                    if not a.url:
                        return "✗ navigate: url missing"
                    if why := self._refused(a.url):
                        return f"✗ navigate refused: {why}"
                    page.goto(a.url, timeout=a.timeout_ms, wait_until="domcontentloaded")
                    return f"✓ navigated: {a.url}"
                if a.action == "get_content":
                    if a.url:
                        if why := self._refused(a.url):
                            return f"✗ get_content refused: {why}"
                        page.goto(a.url, timeout=a.timeout_ms, wait_until="domcontentloaded")
                    text = page.inner_text("body")[:7000]
                    if why := self._withheld(answers or []):
                        return f"✗ get_content refused: {why}"
                    return "✓ content:\n" + text
                if a.action == "click":
                    if not a.selector:
                        return "✗ click: selector missing"
                    page.click(a.selector, timeout=a.timeout_ms)
                    return f"✓ clicked: {a.selector}"
                if a.action == "fill":
                    if not a.selector:
                        return "✗ fill: selector missing"
                    page.fill(a.selector, a.value or "", timeout=a.timeout_ms)
                    return f"✓ filled: {a.selector}"
                if a.action == "wait":
                    page.wait_for_timeout(a.timeout_ms)
                    return "✓ waited"
                if a.action == "screenshot":
                    if why := self._withheld(answers or []):
                        return f"✗ screenshot refused: {why}"
                    shot = Path(self.storage_dir) / "shots"
                    shot.mkdir(parents=True, exist_ok=True)
                    path = str(shot / f"shot-{abs(hash((a.url, a.selector))) % 10**8}.png")
                    page.screenshot(path=path, full_page=True)
                    out = f"✓ screenshot: {path}"
                    if a.describe:
                        prompt = a.describe_prompt or (
                            "Describe what is visible on this web page: layout, key text, buttons, form "
                            "fields, and any error or success messages. Be concise and concrete."
                        )
                        out += "\nVision:\n" + _describe_image(path, prompt, self.agent_name)
                    return out
                return f"✗ unknown action: {a.action}"
            except PWTimeout:
                last = f"✗ timeout: {a.action} (selector={a.selector}, url={a.url})"
            except PWError as exc:
                last = f"✗ playwright error: {a.action}: {exc} (selector={a.selector})"
            except Exception as exc:  # noqa: BLE001
                last = f"✗ error: {a.action}: {exc}"
        return last

    def _run(self, actions: list, profile: str | None = None, headed: bool = False) -> str:
        from playwright.sync_api import sync_playwright

        acts = [a if isinstance(a, BrowserAction) else BrowserAction(**a) for a in actions]
        storage = self._storage_path(profile)
        results: list[str] = []
        answers: list = []
        guard = public_net.GuardedProxy() if runtime_features.definitions_only() else contextlib.nullcontext()
        try:
            with guard as proxy, sync_playwright() as p:
                launch = public_net.chromium_launch(proxy) if proxy else {"args": [public_net.NO_METADATA]}
                browser = p.chromium.launch(headless=not headed, **launch)
                ctx = browser.new_context(storage_state=storage if storage and os.path.exists(storage) else None)
                if proxy:
                    ctx.add_init_script(public_net.NO_WEBRTC)
                else:
                    ctx.on("response", lambda r: answers.append(r) if r.url.startswith("http://") else None)
                page = ctx.new_page()
                try:
                    for a in acts:
                        r = self._do(page, a, answers)
                        results.append(r)
                        # Stop on a stateful-action failure — never blind-retry the whole sequence.
                        if r.startswith("✗") and a.action not in _RETRYABLE:
                            results.append("→ stopped after a stateful-action failure; adjust the plan and retry.")
                            break
                    if storage:
                        ctx.storage_state(path=storage)
                finally:
                    ctx.close()
                    browser.close()
                if proxy and proxy.refused:
                    # A refused redirect shows as an empty page, which reads as an application that is broken.
                    hosts = ", ".join(sorted(set(proxy.refused))[:10])
                    results.append(
                        f"→ not reached: {hosts}. Each is inside this machine or its network, or its name was not found."
                    )
        except Exception as exc:  # noqa: BLE001 — never crash the agent
            results.append(f"✗ browser session error: {exc}")
        return "\n".join(results) if results else "(no actions)"
