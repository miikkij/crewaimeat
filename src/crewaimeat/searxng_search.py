"""Free web search via a self-hosted SearXNG instance — a drop-in replacement for Tavily.

No API key, no cost: it hits a local SearXNG JSON API (GET /search?format=json). The base URL comes
from the env var ``SEARXNG_URL`` (default ``http://localhost:21333``) so it is portable. On any
failure the tool returns an explanatory message instead of crashing the agent.

A BLOCKED SEARCH IS NOT AN EMPTY ONE. SearXNG asks other search engines, and when they refuse it (a
CAPTCHA, too many requests) it still answers 200 with an empty list, and names them in
``unresponsive_engines``. This tool did not read that field and said "no results found": on 2026-12-22 an
agent got that answer for "managed IT services" and for 22 more of its 27 searches, and tried the same
questions in new words. An empty answer while an engine refused now starts with ``BLOCKED``.
Not every engine that failed is in the field: Bing and Google gave nothing that day and were not named.
So one refusal is enough to say BLOCKED; "all of them refused" would never have been true.

A BLOCKED SEARCH IS ASKED ONCE FROM YAHOO (``ddg_search.backup_results``; the owner's decision,
2026-12-22) before the agent hears BLOCKED, and the answer says when its results came from there.

THE TOOL NEVER STOPS SEARCHING BY ITSELF. Blocks come and go: in the logs of 49 runs (1200 answers with
results, 1595 empty) a stop after 5 empty answers in a row would have lost up to 42 % of the good ones,
after 10 18 %, after 15 7 %. So the advice to finish comes at ENOUGH_BLOCKED, and it is advice.

Wire it into a crew exactly like any CrewAI tool::

    from crewaimeat.searxng_search import SearxngSearchTool
    agent = Agent(role="...", goal="...", tools=[SearxngSearchTool()])

In this project crews get it automatically via ``crewaimeat.crew._web_tools()`` (SearXNG is the
default; set ``USE_TAVILY=1`` with ``TAVILY_API_KEY`` to fall back to Tavily).
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable

import requests
from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from crewaimeat.ddg_search import backup_results

# The first words of the answer to a search the engines refused. A test holds them.
BLOCKED = "[Web Search] BLOCKED:"

# How many blocked answers in a row before the answer advises the agent to finish (module docstring), and
# how long after the last one the count starts again, for a process that lives longer than one run.
ENOUGH_BLOCKED = 15
_ROW_ENDS_AFTER_S = 600.0

# SearXNG's own words for an engine that turned it away, alone or as "Suspended: <word>". Its other
# reasons (timeout, HTTP error, parsing error) are one engine's fault and say nothing about the rest.
_REFUSALS = ("captcha", "too many requests", "access denied")

_ROW: dict[str, tuple[int, float]] = {}  # category -> (blocked answers in a row, when the last one came)
_ROW_LOCK = threading.Lock()


def _in_a_row(category: str, blocked: bool) -> int:
    """Count this answer; returns how many blocked ones in a row this process has had for the category."""
    now = time.monotonic()
    with _ROW_LOCK:
        count, last = _ROW.get(category, (0, now))
        count = 0 if not blocked else 1 if now - last > _ROW_ENDS_AFTER_S else count + 1
        _ROW[category] = (count, now)
        return count


def _failed_engines(data: dict) -> list[tuple[str, str]]:
    """(engine, SearXNG's reason) for each engine that did not answer this search."""
    return [
        (str(e[0]), str(e[1]))
        for e in data.get("unresponsive_engines") or []
        if isinstance(e, (list, tuple)) and len(e) >= 2
    ]


def _refused(data: dict) -> bool:
    """Whether an engine turned this search away."""
    return any(word in why.lower() for _name, why in _failed_engines(data) for word in _REFUSALS)


def nothing_came(data: dict, query: str, category: str) -> str:
    """What to tell the agent when no result came: blocked (and Yahoo gave nothing either), or nothing there."""
    named = ", ".join(f"{name} ({why})" for name, why in _failed_engines(data))
    if not _refused(data):
        _in_a_row(category, False)
        return f"[Web Search] no results found for {query!r}." + (f" Did not answer: {named}." if named else "")
    row = _in_a_row(category, True)
    said = (
        f"{BLOCKED} the search for {query!r} was refused by {named}, and the backup search on Yahoo gave nothing. It is not known whether there are "
        "results, so never report this as nothing found. Do not try the question in new words one after "
        "another: go on to your next question, or open a page whose address you know. A block can pass, so "
        "ask this once more later if you still need it."
    )
    if row >= ENOUGH_BLOCKED:
        said += (
            f" This was blocked answer number {row} in a row. Finish with what you have, and say in your "
            "result which questions could not be searched because the search was blocked."
        )
    return said


class SearxngSearchInput(BaseModel):
    query: str = Field(..., description="The search query.")
    max_results: int = Field(5, description="Maximum number of results to return.")
    categories: str = Field("general", description="SearXNG category: general, news, science, ...")
    language: str = Field("all", description="Language code (e.g. 'en'), or 'all'.")
    time_range: str | None = Field(None, description="Optional recency filter: day, week, month, year.")


class SearxngSearchTool(BaseTool):
    """Search the live web through a self-hosted SearXNG instance (free, no API key)."""

    name: str = "Web Search"
    description: str = (
        "Search the web for up-to-date information (articles, reports, news) on a topic. Returns a "
        "ranked list of results, each with a title, a URL you can cite, and a content snippet. Use it "
        "to find recent, sourced facts."
    )
    args_schema: type[BaseModel] = SearxngSearchInput
    # Only results are kept for a repeat of the same search: a block may be over by then.
    cache_function: Callable = lambda _args=None, result=None: str(result).startswith("Web search results")

    def _run(
        self,
        query: str,
        max_results: int = 5,
        categories: str = "general",
        language: str = "all",
        time_range: str | None = None,
    ) -> str:
        base = os.getenv("SEARXNG_URL", "http://localhost:21333").rstrip("/")
        params = {"q": query, "format": "json", "categories": categories, "language": language}
        if time_range:
            params["time_range"] = time_range
        try:
            r = requests.get(f"{base}/search", params=params, timeout=15)
            if r.status_code != 200:
                return f"[Web Search error] SearXNG at {base} returned HTTP {r.status_code} for query {query!r}."
            data = r.json()
        except Exception as exc:  # noqa: BLE001 — never crash the agent on a search failure
            return f"[Web Search error] could not reach SearXNG at {base}: {exc}"

        # Tavily-compatible records; drop anything missing a url or title.
        results: list[dict] = []
        for item in data.get("results", []):
            url, title = item.get("url"), item.get("title")
            if not url or not title:
                continue
            results.append(
                {
                    "title": title.strip(),
                    "url": url,
                    "content": (item.get("content") or "").strip(),
                    "score": item.get("score"),
                }
            )
            if len(results) >= max_results:
                break

        note = ""
        if not results and _refused(data):
            results = backup_results(query, max_results, categories, language, time_range)
            note = " From the backup search on Yahoo only, because the usual sources refused this search."
        if not results:
            return nothing_came(data, query, categories)
        _in_a_row(categories, False)

        # Readable, citation-friendly block the agent can use directly.
        lines = [f'Web search results for "{query}" ({len(results)}):{note}', ""]
        for i, res in enumerate(results, 1):
            snippet = res["content"] or "(no snippet)"
            lines.append(f"{i}. {res['title']}\n   URL: {res['url']}\n   {snippet}")
        return "\n".join(lines)
