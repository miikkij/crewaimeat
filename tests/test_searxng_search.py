"""The web search says when it was blocked. SearXNG answers 200 with an empty list both when there is
nothing and when the engines behind it refused; the difference is `unresponsive_engines`.

The answers below have the shape a real SearXNG 2026.5.31 gave on 2026-12-22."""

from __future__ import annotations

import pytest

from crewaimeat import searxng_search as ss

REFUSED = [["brave", "Suspended: too many requests"], ["duckduckgo", "CAPTCHA"], ["startpage", "Suspended: CAPTCHA"]]
HIT = {"title": "Acme", "url": "https://acme.example", "content": "Managed IT"}


@pytest.fixture
def search(monkeypatch):
    ss._ROW.clear()
    answer: dict = {}

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return answer

    monkeypatch.setattr(ss.requests, "get", lambda *a, **k: _Resp())

    def run(results=(), unresponsive=(), **kw) -> str:
        answer.clear()
        answer.update(results=list(results), unresponsive_engines=list(unresponsive))
        return ss.SearxngSearchTool()._run("managed IT services", **kw)

    yield run
    ss._ROW.clear()


def test_a_blocked_search_is_not_called_empty(search):
    out = search(unresponsive=REFUSED)
    assert out.startswith(ss.BLOCKED) and "no results found" not in out
    assert "brave (Suspended: too many requests)" in out and "duckduckgo (CAPTCHA)" in out


@pytest.mark.parametrize("why", ["CAPTCHA", "too many requests", "access denied", "Suspended: access denied"])
def test_one_engine_that_refused_is_enough(search, why):
    """Bing and Google gave nothing and were not named, so 'all refused' cannot be seen."""
    assert search(unresponsive=[["brave", why]]).startswith(ss.BLOCKED)


def test_nothing_there_is_still_no_results(search):
    assert search() == "[Web Search] no results found for 'managed IT services'."


def test_an_engine_that_is_only_broken_is_named_and_is_not_a_block(search):
    out = search(unresponsive=[["reuters", "HTTP error"], ["wikinews", "timeout"]])
    assert out.startswith("[Web Search] no results found") and "reuters (HTTP error), wikinews (timeout)" in out


def test_results_are_given_whoever_refused(search):
    out = search(results=[HIT], unresponsive=REFUSED)
    assert out.startswith("Web search results for") and "https://acme.example" in out and "BLOCKED" not in out


def test_the_advice_to_finish_comes_only_after_enough_in_a_row(search):
    outs = [search(unresponsive=REFUSED) for _ in range(ss.ENOUGH_BLOCKED)]
    assert not any("Finish with what you have" in o for o in outs[:-1])
    assert f"number {ss.ENOUGH_BLOCKED} in a row. Finish with what you have" in outs[-1]


def test_a_search_that_worked_starts_the_count_again(search):
    for _ in range(ss.ENOUGH_BLOCKED - 1):
        search(unresponsive=REFUSED)
    search(results=[HIT])
    assert "Finish with" not in search(unresponsive=REFUSED)


def test_the_news_engines_are_counted_apart_from_the_general_ones(search):
    for _ in range(ss.ENOUGH_BLOCKED):
        search(unresponsive=REFUSED)
    assert "Finish with" not in search(unresponsive=REFUSED, categories="news")


def test_an_old_row_is_over(search, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ss.time, "monotonic", lambda: clock[0])
    for _ in range(ss.ENOUGH_BLOCKED):
        search(unresponsive=REFUSED)
    clock[0] += ss._ROW_ENDS_AFTER_S + 1
    assert "Finish with" not in search(unresponsive=REFUSED)


def test_only_results_are_kept_for_a_repeat(search):
    keep = ss.SearxngSearchTool().cache_function
    assert keep({}, search(results=[HIT]))
    assert not keep({}, search(unresponsive=REFUSED)) and not keep({}, search())


@pytest.mark.parametrize("odd", [None, [], ["brave"], [["brave"]], [[None, None]]])
def test_an_unknown_shape_of_the_field_does_not_break_the_search(search, odd):
    assert "no results found" in search(unresponsive=odd or ())
