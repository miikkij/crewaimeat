"""Fetch the FULL main text of news articles from SearXNG result URLs — so writers work from real article
bodies, not 1-line search snippets. Trafilatura is the primary extractor (fast, clean main-text); a
Playwright render is the fallback for JS-heavy pages. URLs are deduped by domain so we pull a diverse set
(not N articles from one site). Wire into a crew via:  tools=[*_web_tools(), fetch_article_text]
"""

from __future__ import annotations

import json
import subprocess
import sys
from urllib.parse import urlparse

from crewai.tools import tool

from crewaimeat import public_net

_MIN_CHARS = 300  # below this, the trafilatura pass is too thin — try the Playwright fallback
_EXTRACT_TIMEOUT = 45  # seconds — also caps a page that answers and then sends its body one drop at a time


def _isolated_extract(args: list[str], stdin_text: str | None = None, timeout: int = _EXTRACT_TIMEOUT) -> str:
    """Run trafilatura extraction in a THROWAWAY subprocess (crewaimeat._extract_worker).

    A bad page can crash libxml2 with a Windows native fast-fail (exit 0xC0000409) that Python
    cannot catch — in-process that kills the whole crew daemon. Isolated here, a crash (any
    non-zero exit) or a hang (timeout) just returns "" and the daemon survives to fetch the next
    URL. This is why the daemon itself never imports trafilatura/lxml for parsing."""
    try:
        r = subprocess.run(
            [sys.executable, "-m", "crewaimeat._extract_worker", *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    # Prefer the worker's OUTPUT over its exit code: lxml/libxml2 can fast-fail (0xC0000409) or
    # error during interpreter SHUTDOWN — AFTER the text was already written to stdout. A crash
    # BEFORE any output leaves stdout empty (or partial JSON that won't parse) → "" → daemon safe.
    out = (r.stdout or "").strip()
    if not out:
        return ""
    try:
        return json.loads(out).get("text") or ""
    except (ValueError, AttributeError):
        return ""


def _isolated_doc(args: list[str], stdin_text: str | None = None, timeout: int = _EXTRACT_TIMEOUT) -> dict:
    """The same isolated extraction, returning {text, date} instead of text alone.

    `date` is what the PAGE claims as its publication date, or None when it declares none. The
    distinction matters more than it looks: a source with no date is not a fresh source, and the
    caller must be able to tell the two apart rather than defaulting to "today"."""
    try:
        r = subprocess.run(
            [sys.executable, "-m", "crewaimeat._extract_worker", *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError):
        return {"text": "", "date": None}
    out = (r.stdout or "").strip()
    if not out:
        return {"text": "", "date": None}
    try:
        d = json.loads(out)
        return {"text": d.get("text") or "", "date": d.get("date") or None}
    except (ValueError, AttributeError):
        return {"text": "", "date": None}


def _trafilatura_doc(url: str) -> dict:
    """Extracted text + the page's own publication date for one URL."""
    return _isolated_doc(["--url", url])


def _domain(u: str) -> str:
    try:
        return urlparse(u).netloc.lower().replace("www.", "")
    except Exception:  # noqa: BLE001
        return u or ""


def _top_domain_diverse(urls: list, n: int) -> list:
    """Top-N URLs from DIFFERENT domains (first occurrence per host wins, ranked order preserved)."""
    seen: set = set()
    out: list = []
    for u in urls:
        if not isinstance(u, str) or not u.startswith("http"):
            continue
        d = _domain(u)
        if d in seen:
            continue
        seen.add(d)
        out.append(u)
        if len(out) >= n:
            break
    return out


def _trafilatura_text(url: str) -> str:
    """Fetch + extract the URL's main text — in an isolated subprocess (see _isolated_extract),
    so a libxml2 native crash on a bad page never takes down the crew daemon."""
    return _isolated_extract(["--url", url])


def _playwright_text(url: str) -> str:
    """Fallback for JS-heavy pages: render with Playwright (its own browser subprocess), then run
    the trafilatura.extract of the rendered HTML in the isolated worker (the lxml crash point).

    The page is a stranger's, and its scripts run on this computer, inside somebody's home network. So
    everything the browser asks for (the page, a redirect, a picture, a script's own request) goes through
    `public_net.GuardedProxy`, which connects to public addresses only."""
    try:
        from playwright.sync_api import sync_playwright

        public_net.check_url(url)
        with public_net.GuardedProxy() as proxy, sync_playwright() as p:
            browser = p.chromium.launch(headless=True, **public_net.chromium_launch(proxy))
            page = browser.new_context(service_workers="block").new_page()
            page.add_init_script(public_net.NO_WEBRTC)
            try:
                page.goto(url, wait_until="networkidle", timeout=20000)
            except Exception:  # noqa: BLE001
                page.goto(url, timeout=20000)
            page.wait_for_timeout(2500)  # let late JS content settle
            html = page.content()
            browser.close()
    except Exception:  # noqa: BLE001
        return ""
    return _isolated_extract(["--html"], stdin_text=html, timeout=30)


@tool("fetch_article_text")
def fetch_article_text(urls_json: str, max_articles: int = 5) -> str:
    """Fetch the FULL main text of news articles from SearXNG result URLs — far richer than 1-line snippets.
    Pass urls_json = a JSON array of the result URLs in ranked order. It selects the top `max_articles` from
    DIFFERENT domains (dedupes by hostname, so never N articles from one site — if fewer domains exist you
    get fewer), extracts each article's main text with trafilatura, and falls back to a Playwright render for
    JS-heavy pages. Returns one block per article (URL + extracted text). Use it AFTER searching a category,
    then store the FULL texts in raw memory so the writer works from real articles, not snippets."""
    try:
        urls = json.loads(urls_json) if isinstance(urls_json, str) else list(urls_json or [])
        if isinstance(urls, dict):  # tolerate {"urls":[...]}
            urls = urls.get("urls") or urls.get("results") or []
    except Exception:  # noqa: BLE001 — tolerate a comma/space/newline separated list
        urls = [u.strip() for u in str(urls_json).replace(",", "\n").split() if u.strip().startswith("http")]
    # tolerate a list of result dicts ([{url,...}])
    urls = [(u.get("url") if isinstance(u, dict) else u) for u in urls]
    picked = _top_domain_diverse([u for u in urls if u], max(1, int(max_articles)))
    if not picked:
        return "No usable article URLs provided (need http(s) URLs from the search results)."
    blocks = []
    for u in picked:
        try:
            public_net.check_url(u)
        except public_net.NameNotFound:
            pass  # the fetch below says what an address that is not there gives
        except public_net.AddressRefused as exc:
            blocks.append(f"=== {u} ===\n(not opened: {exc} Skip this source.)")
            continue
        txt = _trafilatura_text(u)
        if len(txt) < _MIN_CHARS:
            alt = _playwright_text(u)
            if len(alt) > len(txt):
                txt = alt
        if not txt.strip():
            blocks.append(f"=== {u} ===\n(could not extract article text — skip this source)")
        else:
            blocks.append(f"=== {u} ({len(txt)} chars) ===\n{txt[:4000]}")
    domains = len({_domain(u) for u in picked})
    return f"Extracted {len(picked)} articles from {domains} distinct domains:\n\n" + "\n\n".join(blocks)
