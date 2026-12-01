"""The web search's DuckDuckGo region (1.12.2026): ddgs refused a bare language code ('fi') with "not enough values
to unpack (expected 2, got 1)", so a crew searching in Finnish failed every search and ran for ten minutes. A bare
language maps to its region, a refused region retries worldwide once, and no search reaches ddgs with a bare code."""

from __future__ import annotations

import crewaimeat.ddg_search as ds
from crewaimeat.ddg_search import DdgSearchTool, _region


def test_region_forms():
    assert _region(None) == "wt-wt"
    assert _region("all") == "wt-wt"
    assert _region("") == "wt-wt"
    assert _region("fi") == "fi-fi"
    assert _region("FI") == "fi-fi"
    assert _region("en") == "us-en"
    assert _region("sv") == "se-sv"
    assert _region("fi-FI") == "fi-fi"
    assert _region("en-us") == "us-en"
    assert _region("us-en") == "us-en"
    assert _region("de_de") == "de-de"
    assert _region("finnish") == "wt-wt"


class _FakeDDGS:
    """ddgs 9.x as measured: a region without a '-' is refused with the unpack error."""

    calls: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def text(self, query, region="wt-wt", timelimit=None, max_results=5, backend="auto"):
        _FakeDDGS.calls.append(region)
        if "-" not in region or region == "xx-xx":
            raise ValueError("not enough values to unpack (expected 2, got 1)")
        return [{"title": "Lappeenranta", "href": "https://example.org/saa", "body": "Pilvistä"}]

    news = text


def test_finnish_search_answers(monkeypatch):
    monkeypatch.setattr(ds, "_ddgs", lambda: _FakeDDGS)
    _FakeDDGS.calls = []
    out = DdgSearchTool()._run("Lappeenranta sää", language="fi")
    assert out.startswith('Web search results for "Lappeenranta sää" (1)')
    assert _FakeDDGS.calls == ["fi-fi"], "a bare code never reaches ddgs"


def test_refused_region_retries_worldwide_once(monkeypatch):
    monkeypatch.setattr(ds, "_ddgs", lambda: _FakeDDGS)
    monkeypatch.setattr(ds, "_region", lambda language: "xx-xx")
    _FakeDDGS.calls = []
    out = DdgSearchTool()._run("Lappeenranta sää", language="xx")
    assert "Web search results" in out
    assert _FakeDDGS.calls == ["xx-xx", "wt-wt"]


class _FlakyDDGS(_FakeDDGS):
    """As measured: the general engines say "No results found" in the region, worldwide they answer."""

    def text(self, query, region="wt-wt", timelimit=None, max_results=5, backend="auto"):
        _FakeDDGS.calls.append((region, backend))
        if region != "wt-wt":
            raise RuntimeError("No results found.")
        return [{"title": "Sää", "href": "https://example.org", "body": "x"}]

    news = text


def test_no_results_tries_the_next_way(monkeypatch):
    monkeypatch.setattr(ds, "_ddgs", lambda: _FlakyDDGS)
    _FakeDDGS.calls = []
    out = DdgSearchTool()._run("Lappeenranta sää", language="fi")
    assert "Web search results" in out
    assert _FakeDDGS.calls == [
        ("fi-fi", "bing,brave,mojeek,yahoo,duckduckgo"),
        ("wt-wt", "bing,brave,mojeek,yahoo,duckduckgo"),
    ]
