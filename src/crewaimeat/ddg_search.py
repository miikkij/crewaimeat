"""Free web search via DuckDuckGo — a zero-infrastructure drop-in for SearXNG/Tavily.

No API key, no server, no Docker: it queries DuckDuckGo directly through the ``ddgs`` library
(formerly ``duckduckgo-search``). This is the search tool the bundled desktop runtime falls back to
when no SearXNG instance is reachable, so a non-technical user gets working web search out of the box.

Output is byte-for-byte the same shape SearxngSearchTool produces (same ``name = "Web Search"``,
same numbered title/URL/snippet block) so crews need no changes when the backend swaps. On any
failure the tool returns an explanatory message instead of crashing the agent.

Selection is automatic via ``crewaimeat.crew._web_tools()``; you rarely instantiate this directly.
"""

from __future__ import annotations

from crewai.tools import BaseTool
from pydantic import BaseModel, Field


def _ddgs():
    """Import the DDGS client, tolerating the ``duckduckgo-search`` → ``ddgs`` rename."""
    try:
        from ddgs import DDGS  # current package name (>= 6.x)
    except ImportError:  # pragma: no cover — older environments
        from duckduckgo_search import DDGS  # type: ignore[no-redef]
    return DDGS


# A bare language code as DuckDuckGo's region, which is always country-language ('fi-fi', 'us-en'). ddgs 9.x
# splits the region on '-' and refused 'fi' with "not enough values to unpack (expected 2, got 1)", so a crew
# searching in Finnish got an error on every search, retried with other words and ran for ten minutes
# (myotatuuli's concierge, 1.12.2026). Where the country code is not the language code, it is named here.
_LANG_REGION = {
    "en": "us-en",
    "sv": "se-sv",
    "da": "dk-da",
    "et": "ee-et",
    "ja": "jp-jp",
    "ko": "kr-kr",
    "zh": "cn-zh",
    "nb": "no-no",
    "nn": "no-no",
    "no": "no-no",
    "el": "gr-el",
    "cs": "cz-cs",
    "uk": "ua-uk",
    "he": "il-he",
    "vi": "vn-vi",
    "ca": "es-ca",
    "sl": "si-sl",
    "hi": "in-en",
}


def _region(language: str | None) -> str:
    """DuckDuckGo's region for a language: 'wt-wt' (worldwide) for none or 'all', a country-language pair as it
    is, and a bare language code mapped to its usual country ('fi' -> 'fi-fi', 'en' -> 'us-en')."""
    lang = (language or "").strip().lower().replace("_", "-")
    if lang in ("", "all", "wt", "wt-wt"):
        return "wt-wt"
    if "-" in lang:
        a, _, b = lang.partition("-")
        if len(a) != 2 or len(b) != 2:
            return "wt-wt"
        # 'en-us' as a browser writes it is DuckDuckGo's 'us-en'; a pair in DuckDuckGo's own order stays.
        if a in _LANG_REGION and _LANG_REGION[a] == f"{b}-{a}":
            return f"{b}-{a}"
        return lang
    if len(lang) == 2 and lang.isalpha():
        return _LANG_REGION.get(lang, f"{lang}-{lang}")
    return "wt-wt"


# SearXNG recency words → DuckDuckGo single-letter timelimit codes.
_TIMELIMIT = {"day": "d", "week": "w", "month": "m", "year": "y"}


def _records(raw: list, max_results: int) -> list[dict]:
    """ddgs's rows as {title, url, content}, the record shape SearxngSearchTool emits. ddgs uses
    'href'/'url' for the link and 'body' for the snippet. A paid link (Bing's click address, which Yahoo
    passes on) is not a result."""
    results: list[dict] = []
    for item in raw:
        url = item.get("href") or item.get("url")
        title = item.get("title")
        if not url or not title or url.startswith("https://www.bing.com/aclick"):
            continue
        results.append(
            {
                "title": title.strip(),
                "url": url,
                "content": (item.get("body") or item.get("excerpt") or "").strip(),
            }
        )
        if len(results) >= max_results:
            break
    return results


BACKUP = "yahoo"


def backup_results(
    query: str, max_results: int, categories: str = "general", language: str = "all", time_range: str | None = None
) -> list[dict]:
    """One search on Yahoo alone, for a search that SearXNG's own sources refused. [] when nothing came.

    ONE REQUEST, ONE SOURCE. The tool below asks up to three times over five engines, among them the ones
    that are refusing this computer; asking those again only prolongs the block. Yahoo is not one of
    SearXNG's sources here: measured 2026-12-22 it answered 6 of 10 searches in the hour they refused.
    ddgs takes an engine it does not have, or has switched off (Bing in 9.16.1), as "any engine", so
    Yahoo is looked up in its list first. An empty answer does not mean that there is
    nothing: Yahoo then sent a full page in a layout ddgs does not read, and the same words asked again
    gave results for 3 of 5."""
    category = "news" if categories == "news" else "text"
    try:
        from ddgs.engines import ENGINES

        if BACKUP not in ENGINES[category]:
            return []
        with _ddgs()() as ddgs:
            raw = getattr(ddgs, category)(
                query,
                region=_region(language),
                timelimit=_TIMELIMIT.get((time_range or "").lower()),
                max_results=max_results,
                backend=BACKUP,
            )
    except Exception:  # noqa: BLE001 — ddgs raises for "no results" too; the caller says that nothing came
        return []
    return _records(raw or [], max_results)


class DdgSearchInput(BaseModel):
    query: str = Field(..., description="The search query.")
    max_results: int = Field(5, description="Maximum number of results to return.")
    categories: str = Field("general", description="Search category: general or news.")
    language: str = Field("all", description="Language code (e.g. 'en'), or 'all'.")
    time_range: str | None = Field(None, description="Optional recency filter: day, week, month, year.")


class DdgSearchTool(BaseTool):
    """Search the live web through DuckDuckGo (free, no API key, no server)."""

    name: str = "Web Search"
    description: str = (
        "Search the web for up-to-date information (articles, reports, news) on a topic. Returns a "
        "ranked list of results, each with a title, a URL you can cite, and a content snippet. Use it "
        "to find recent, sourced facts."
    )
    args_schema: type[BaseModel] = DdgSearchInput

    def _run(
        self,
        query: str,
        max_results: int = 5,
        categories: str = "general",
        language: str = "all",
        time_range: str | None = None,
    ) -> str:
        timelimit = _TIMELIMIT.get((time_range or "").lower()) if time_range else None
        # DuckDuckGo's region is country-language; 'wt-wt' is its worldwide/no-region default.
        region = _region(language)

        def search(reg: str, backend: str) -> list:
            DDGS = _ddgs()
            with DDGS() as ddgs:
                if categories == "news":
                    return list(
                        ddgs.news(query, region=reg, timelimit=timelimit, max_results=max_results, backend=backend)
                        or []
                    )
                return list(
                    ddgs.text(query, region=reg, timelimit=timelimit, max_results=max_results, backend=backend) or []
                )

        # ONE QUERY, A FEW WAYS, BEFORE THE AGENT HEARS "FAILED" (1.12.2026). Measured with ddgs 9.16.1: DuckDuckGo
        # alone often answers "No results found", and 'auto' sometimes picks the Wikipedia engine, which builds
        # wt.wikipedia.org from the worldwide region and fails on DNS. An agent told "failed" retries with other
        # words, and one Finnish weather question ran for ten minutes. The same query goes to the general engines
        # in the language's region, then worldwide, then to 'auto'; the first answer with results wins.
        engines = "bing,brave,mojeek,yahoo,duckduckgo"
        attempts = []
        for a in ((region, engines), ("wt-wt", engines), (region, "auto")):
            if a not in attempts:
                attempts.append(a)
        raw, last_error = [], None
        for reg, backend in attempts:
            try:
                raw = search(reg, backend)
            except Exception as exc:  # noqa: BLE001 — never crash the agent on a search failure
                last_error = exc
                continue
            if raw:
                break
        if not raw and last_error is not None:
            return f"[Web Search error] DuckDuckGo query {query!r} failed: {last_error}"

        results = _records(raw, max_results)
        if not results:
            return f"[Web Search] no results found for {query!r}."

        # Readable, citation-friendly block the agent can use directly — identical to SearXNG's.
        lines = [f'Web search results for "{query}" ({len(results)}):', ""]
        for i, res in enumerate(results, 1):
            snippet = res["content"] or "(no snippet)"
            lines.append(f"{i}. {res['title']}\n   URL: {res['url']}\n   {snippet}")
        return "\n".join(lines)
