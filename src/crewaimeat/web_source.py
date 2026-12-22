"""One SearXNG search for code that reads the web itself, with no agent and no tool around it.

The newspaper's fetch, the market scan, the company lookup, the research note, the morning mail and the
concierge's file and image search each asked SearXNG with a request of their own and took an empty list
as "nothing there". SearXNG answers 200 with an empty list also when the engines behind it refused (a
CAPTCHA, too many requests), which on 2026-12-22 was every general search from the owner's computer. So a
person could be told "no fresh hits today" about a search nobody had made.

`search` gives a list as before, and the list says why it is empty when the search was not made:
`Hits.not_searched`. A refused search is asked once from Yahoo first (`ddg_search.backup_results`, the
owner's decision 2026-12-22). `searxng_search.SearxngSearchTool` is the same search for an agent; it
reads SearXNG's answer with the functions here.

BING ANSWERS WITH PAGES THAT HAVE NOTHING TO DO WITH THE SEARCH. Measured the same day, while the other
engines refused: "Germany AI agent consultancy" gave horoscopes, "Overscale Solutions" Facebook's front
page, and 0 of 80 results over ten searches had two of the search's words. Such a list hid the refusal: it
was not empty, so Yahoo was not asked and the reader got the pages. Bing is not always wrong ("sähkön hinta
huomenna": 8 of 8 right), so it is judged by the page and not left out: see `related_only`.
"""

from __future__ import annotations

import os
import re
import sys

import requests

# SearXNG's own words for an engine that turned it away, alone or as "Suspended: <word>". Its other
# reasons (timeout, HTTP error, parsing error) are one engine's fault and say nothing about the rest.
_UNRELATED = "answered with pages that have nothing to do with the search"
_REFUSALS = ("captcha", "too many requests", "access denied", _UNRELATED)


def failed_engines(data: dict) -> list[tuple[str, str]]:
    """(engine, SearXNG's reason) for each engine that did not answer this search."""
    return [
        (str(e[0]), str(e[1]))
        for e in data.get("unresponsive_engines") or []
        if isinstance(e, (list, tuple)) and len(e) >= 2
    ]


def refused(data: dict) -> bool:
    """Whether an engine turned this search away."""
    return any(word in why.lower() for _name, why in failed_engines(data) for word in _REFUSALS)


def _shares_words(query: str, result: dict) -> bool:
    """Whether the result has two of the search's words (the one, when it has one), endings aside."""
    plain = re.sub(r"\b(?:site|intitle|inurl|filetype):", " ", query.lower())
    words = {w for w in re.findall(r"\w+", plain) if len(w) > 1 and not w.isdigit()}
    text = " ".join(str(result.get(k) or "") for k in ("title", "content", "url")).lower()
    tokens = set(re.findall(r"\w+", text))
    shared = sum(w[:5] in text if len(w) > 4 else w in tokens for w in words)
    return shared >= min(2, len(words))


def related_only(data: dict, query: str) -> dict:
    """SearXNG's answer without the pages that only Bing gave and that do not match the search. When any
    were left out, Bing is named among the engines that failed, so `refused` is true of the answer."""
    results = [it for it in data.get("results") or [] if isinstance(it, dict)]
    kept = [it for it in results if it.get("engines") != ["bing"] or _shares_words(query, it)]
    if len(kept) == len(results):
        return data
    failed = [*(data.get("unresponsive_engines") or []), ["bing", _UNRELATED]]
    return {**data, "results": kept, "unresponsive_engines": failed}


class Hits(list):
    """Search results. `not_searched` is why there are none when the search was not made ("" when it was)."""

    not_searched: str = ""


def not_searched(*answers) -> str:
    """The first reason among these answers, or "". A plain list has none."""
    return next((why for a in answers if (why := getattr(a, "not_searched", ""))), "")


def _nothing(query: str, why: str) -> Hits:
    print(f"[web search] NOT SEARCHED {query!r}: {why}", file=sys.stderr)
    hits = Hits()
    hits.not_searched = why
    return hits


def search(
    query: str, n: int, *, categories: str = "", language: str = "", time_range: str = "", timeout: int = 15
) -> Hits:
    """Up to `n` of SearXNG's results as it gives them (`url`, `title`; `img_src` for images). Never raises.

    Yahoo is the backup for pages and news, not for images."""
    base = os.getenv("SEARXNG_URL", "http://localhost:21333").rstrip("/")
    given = {"categories": categories, "language": language, "time_range": time_range}
    params = {"q": query, "format": "json", **{k: v for k, v in given.items() if v}}
    try:
        r = requests.get(f"{base}/search", params=params, timeout=timeout)
        if r.status_code != 200:
            return _nothing(query, f"the search engine answered HTTP {r.status_code}")
        data = related_only(r.json(), query)
        found = [it for it in data.get("results") or [] if isinstance(it, dict) and it.get("url")]
    except Exception as exc:  # noqa: BLE001 -- a search that fails costs its caller one source, not the run
        return _nothing(query, f"the search engine did not answer ({type(exc).__name__})")
    if found or not refused(data):
        return Hits(found[:n])
    if categories != "images":
        from crewaimeat.ddg_search import backup_results

        found = backup_results(query, n, categories or "general", language or "all", time_range or None)
        if found:
            print(f"[web search] {query!r} was blocked; {len(found)} result(s) from Yahoo", file=sys.stderr)
            return Hits(found)
    named = ", ".join(f"{name}: {why}" for name, why in failed_engines(data))
    return _nothing(query, f"the web search was blocked ({named})")
