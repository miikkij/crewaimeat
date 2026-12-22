"""Code that searches the web itself tells a search that was not made from one that found nothing, and
says so to the person or the agent that reads its result.

The refused answer has the shape a real SearXNG gave on 2026-12-22: HTTP 200, no results, and the engines
that turned the search away in `unresponsive_engines`."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from crewaimeat import ddg_search, web_source

REFUSED = {"results": [], "unresponsive_engines": [["brave", "too many requests"], ["duckduckgo", "CAPTCHA"]]}
EMPTY = {"results": [], "unresponsive_engines": []}
PAGE = {"title": "Acme", "url": "https://acme.example/a", "content": "x"}


class Web:
    """SearXNG and Yahoo: what each answers, and what each was asked."""

    def __init__(self):
        self.answer, self.status, self.down, self.yahoo = EMPTY, 200, False, []
        self.asked: list[dict] = []
        self.asked_yahoo: list[tuple] = []

    def get(self, url, params=None, timeout=None, **_kw):
        self.asked.append(params)
        if self.down:
            raise ConnectionError("refused")
        web = self

        class _Resp:
            status_code = web.status

            @staticmethod
            def json():
                return web.answer

        return _Resp()

    def backup(self, *args):
        self.asked_yahoo.append(args)
        return list(self.yahoo)


@pytest.fixture
def web(monkeypatch):
    w = Web()
    monkeypatch.setattr(web_source.requests, "get", w.get)
    monkeypatch.setattr(ddg_search, "backup_results", w.backup)
    return w


def test_results_are_given_as_they_are_and_cut_to_n(web):
    web.answer = {
        "results": [PAGE, {"title": "no address"}, PAGE, PAGE],
        **{"unresponsive_engines": [["x", "CAPTCHA"]]},
    }
    got = web_source.search("q", 2)
    assert got == [PAGE, PAGE] and got.not_searched == "" and web.asked_yahoo == []


def test_only_what_the_caller_gave_is_sent(web):
    web_source.search("q", 5, language="fi")
    assert web.asked == [{"q": "q", "format": "json", "language": "fi"}]


def test_nothing_there_is_an_empty_list_with_no_reason(web):
    got = web_source.search("q", 5)
    assert got == [] and web_source.not_searched(got) == "" and web.asked_yahoo == []


def test_a_refused_search_is_asked_once_from_yahoo(web):
    web.answer, web.yahoo = REFUSED, [PAGE]
    got = web_source.search("q", 5, language="fi", time_range="week")
    assert got == [PAGE] and got.not_searched == ""
    assert web.asked_yahoo == [("q", 5, "general", "fi", "week")]


def test_refused_and_nothing_from_yahoo_says_why(web, capsys):
    web.answer = REFUSED
    got = web_source.search("q", 5)
    assert got == [] and "blocked" in got.not_searched and "duckduckgo: CAPTCHA" in got.not_searched
    assert "NOT SEARCHED 'q'" in capsys.readouterr().err


def test_an_image_search_is_not_asked_from_yahoo(web):
    web.answer, web.yahoo = REFUSED, [PAGE]
    got = web_source.search("q", 5, categories="images")
    assert got == [] and got.not_searched and web.asked_yahoo == []


def test_a_search_engine_that_is_down_is_not_an_empty_answer(web):
    web.down = True
    assert "did not answer" in web_source.search("q", 5).not_searched
    web.down, web.status = False, 500
    assert "HTTP 500" in web_source.search("q", 5).not_searched


def test_a_plain_list_has_no_reason():
    assert web_source.not_searched([], None, web_source.Hits()) == ""


# ── what each reader is told ────────────────────────────────────────────────────────────────


def test_the_addresses_keep_the_reason(web):
    from crewaimeat.fetch_pipeline import _searxng_urls

    web.answer = {"results": [PAGE]}
    assert _searxng_urls("q", "fi", "week") == [PAGE["url"]]
    web.answer = REFUSED
    assert "blocked" in _searxng_urls("q", "fi", "week").not_searched


def test_the_images_keep_the_reason(web):
    from crewaimeat.image_contract import _searxng_images

    web.answer = {"results": [{"url": "https://p.example", "img_src": "https://p.example/i.jpg", "title": "T"}, PAGE]}
    assert _searxng_images("q", 5) == [{"img_src": "https://p.example/i.jpg", "url": "https://p.example", "title": "T"}]
    web.answer = REFUSED
    assert "blocked" in _searxng_images("q", 5).not_searched


def test_the_market_scan_says_blocked_and_not_that_there_are_no_sources(web):
    from crewaimeat.market_contract import run_market_scan

    web.answer = REFUSED
    md, err, _facts = run_market_scan("tilitoimistot", "Lappeenranta", queries=["a"])
    assert md is None and "blocked" in err and "no usable sources" not in err
    web.answer = EMPTY
    assert "no usable sources" in run_market_scan("tilitoimistot", queries=["a"])[1]


def test_the_research_note_says_blocked(web):
    from crewaimeat.research_contract import do_research

    web.answer = REFUSED
    assert "blocked" in do_research("brief")[2]
    web.answer = EMPTY
    assert do_research("brief") == (None, [], "no usable sources found")


def test_the_mail_and_the_briefing_do_not_say_that_there_was_nothing_today(web):
    from crewaimeat.mail_contract import _competitor_section
    from crewaimeat.subscriber_briefing import _topic_section

    for section in (_competitor_section, _topic_section):
        web.answer = REFUSED
        assert "ei voitu tarkistaa" in section(["a"]) and "ei tuoreita osumia" not in section(["a"])
        web.answer = EMPTY
        assert "ei tuoreita osumia" in section(["a"])


@pytest.fixture
def company(monkeypatch):
    from crewaimeat import company_contract as cc

    said: list[str] = []

    class _Llm:
        def call(self, messages):
            said.append(messages[0]["content"])
            return "# profile"

    monkeypatch.setattr(cc, "get_llm", lambda **_k: _Llm())
    monkeypatch.setattr(cc, "_xbrl_financials", lambda _id: "")
    monkeypatch.setattr(cc, "_ytj_lookup", lambda *_a: {"name": "Acme Oy"})
    return cc, said


def test_the_company_profile_does_not_claim_there_are_no_figures(web, company):
    cc, said = company
    web.answer = REFUSED
    cc.run_company_research("Acme Oy")
    assert "verkkohaku ei toiminut" in said[-1] and "Talouslähteitä ei löytynyt" not in said[-1]
    web.answer = EMPTY
    cc.run_company_research("Acme Oy")
    assert "Talouslähteitä ei löytynyt" in said[-1] and "verkkohaku ei toiminut" not in said[-1]


def test_a_company_nobody_could_look_up_is_not_called_unknown(web, company, monkeypatch):
    cc, _said = company
    monkeypatch.setattr(cc, "_ytj_lookup", lambda *_a: {})
    web.answer = REFUSED
    assert "were not read" in cc.run_company_research("Acme Oy")[1]


@pytest.fixture
def concierge():
    spec = importlib.util.spec_from_file_location(
        "concierge_crew_ws", Path(__file__).parent.parent / "crews" / "concierge_crew.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {t.name: t for t in module._concierge_tools({})}


@pytest.mark.parametrize("name", ["find_images", "find_file"])
def test_the_concierge_does_not_say_that_nothing_exists(web, concierge, name):
    web.answer = REFUSED
    out = concierge[name].run(query="hakemus")
    assert out.startswith("NOT SEARCHED") and "not that nothing exists" in out
    web.answer = EMPTY
    assert out != (empty := concierge[name].run(query="hakemus")) and "NOT SEARCHED" not in empty


# ── Bing's pages that have nothing to do with the search ────────────────────────────────────


def _bing(title, url="https://x.example/", engines=("bing",)):
    return {"title": title, "url": url, "content": "", "engines": list(engines)}


JUNK = [_bing("Gemini daily horoscope"), _bing("A forum on Germany's trains")]


def test_unrelated_bing_pages_do_not_hide_a_refusal(web):
    web.answer = {**REFUSED, "results": JUNK}
    web.yahoo = [PAGE]
    assert web_source.search("Germany AI agent consultancy", 5) == [PAGE]
    web.yahoo = []
    got = web_source.search("Germany AI agent consultancy", 5)
    assert got == [] and "bing: answered with pages that have nothing to do" in got.not_searched


@pytest.mark.parametrize(
    ("query", "title"),
    [
        ("sähkön hinta huomenna", "Pörssisähkön hintatiedot"),
        ("site:finder.fi Overscale Solutions", "Overscale Solutions Oy"),
        ("OpenAI", "OpenAI news"),
        ("Suomen kiinteistömarkkinat 2026", "Kiinteistömarkkinoiden katsaus, Suomi: suomen talous"),
    ],
)
def test_a_bing_page_that_matches_is_kept(web, query, title):
    web.answer = {**REFUSED, "results": [*JUNK, _bing(title)]}
    assert [r["title"] for r in web_source.search(query, 5)] == [title] and web.asked_yahoo == []


def test_a_year_and_one_word_are_not_a_match(web):
    web.answer = {**REFUSED, "results": [_bing("Suomen jääkiekko 2026")]}
    assert web_source.search("Suomen kiinteistömarkkinat 2026", 5) == []


def test_only_pages_that_bing_alone_gave_are_judged(web):
    others = [
        _bing("Kone", engines=["startpage"]),
        _bing("Kone", engines=["bing", "brave"]),
        {"title": "K", "url": "u"},
    ]
    web.answer = {**EMPTY, "results": others}
    assert web_source.search("Germany AI agent consultancy", 5) == others


def test_the_agents_tool_does_not_hand_over_unrelated_pages(web, monkeypatch):
    from crewaimeat import searxng_search

    monkeypatch.setattr(searxng_search, "backup_results", web.backup)
    web.answer = {**REFUSED, "results": JUNK}
    out = searxng_search.SearxngSearchTool()._run("Germany AI agent consultancy")
    assert out.startswith(searxng_search.BLOCKED) and "horoscope" not in out
