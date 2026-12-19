"""market-scan: the pages come from every query, only competitors are researched, an off-topic run fails.

What went wrong (owner, 2026-12-12). The weekly scan `aimeat-weekly` researched travel agencies and news
sites. Its settings were corrected that day; three faults stayed in the code:

  * `_sweep` stopped at twelve pages and took four per search, so the first two queries filled the
    whole sample and the other queries were never asked.
  * The prompt asked for EVERY company a source mentioned, and each one became a company research.
  * An analysis was published whatever the sources were about.
"""

from __future__ import annotations

import datetime

import pytest

from crewaimeat import market_contract as mc

LONG = "x" * 500  # a usable page is over 400 characters


def _web(monkeypatch, pages: dict[str, list[str]], unusable: set[str] = frozenset()) -> list[tuple[str, str]]:
    """A search engine that answers `pages[query]` and a fetch that reads every page but `unusable`."""
    asked: list[tuple[str, str]] = []

    def urls(query, lang, time_range, n=12):
        asked.append((query, time_range))
        found = pages.get(query, [])
        half = len(found) // 2
        return (found[:half] if time_range == "" else found[half:])[:n]

    monkeypatch.setattr("crewaimeat.fetch_pipeline._searxng_urls", urls)
    monkeypatch.setattr(mc, "_trafilatura_text", lambda u: "" if u in unusable else f"{u} {LONG}")
    return asked


def _per_query(sources: list[tuple[str, str, str]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for query, _url, _text in sources:
        counts[query] = counts.get(query, 0) + 1
    return counts


# --- 1. the pages are shared between the queries --------------------------------------------------- #


def test_every_query_gets_its_share_of_the_pages(monkeypatch):
    queries = [f"q{i}" for i in range(6)]
    asked = _web(monkeypatch, {q: [f"https://{q}.example/{n}" for n in range(8)] for q in queries})
    sources = mc._sweep(queries, "fi")
    assert len(sources) == mc.MAX_SOURCES
    assert _per_query(sources) == dict.fromkeys(queries, 2), "two pages from each of six queries"
    assert {q for q, _ in asked} == set(queries), "every query was asked"


def test_a_query_that_runs_out_leaves_its_share_to_the_others(monkeypatch):
    _web(monkeypatch, {"thin": ["https://thin.example/1"], "rich": [f"https://rich.example/{n}" for n in range(8)]})
    counts = _per_query(mc._sweep(["thin", "rich"], "fi"))
    assert counts == {"thin": 1, "rich": 8}


def test_an_unusable_page_gives_the_querys_next_one_in_the_same_turn(monkeypatch):
    pages = {
        "a": ["https://a.example/bad", "https://a.example/good"],
        "b": ["https://b.example/1", "https://b.example/2"],
    }
    _web(monkeypatch, pages, unusable={"https://a.example/bad"})
    sources = mc._sweep(["a", "b"], "fi")
    assert [u for _q, u, _t in sources][:2] == ["https://a.example/good", "https://b.example/1"]


def test_a_page_two_queries_found_is_read_once(monkeypatch):
    shared = "https://both.example/page"
    _web(monkeypatch, {"a": [shared, "https://a.example/1"], "b": [shared, "https://b.example/1"]})
    urls = [u for _q, u, _t in mc._sweep(["a", "b"], "fi")]
    assert urls.count(shared) == 1 and len(urls) == 3


# --- 2. and 3. what the analyst says of the sources ------------------------------------------------ #

SOURCES = [(f"q{(i - 1) // 4}", f"https://s{i}.example", LONG) for i in range(1, 13)]  # 3 queries, 4 pages each


def test_more_than_half_off_topic_is_a_reason_that_names_each_query():
    reason = mc.off_topic_reason(SOURCES, {1, 2, 3, 4, 5, 6, 7})
    assert reason.startswith("7 of 12 sources were off the topic, so no analysis was published.")
    assert "'q0' 4 of 4" in reason and "'q1' 3 of 4" in reason and "'q2' 0 of 4" in reason


def test_half_off_topic_is_still_published():
    assert mc.off_topic_reason(SOURCES, {1, 2, 3, 4, 5, 6}) == ""


def test_a_source_number_that_is_no_source_is_not_counted():
    assert mc.off_topic_reason(SOURCES, {1, 2, 3, 4, 5, 6, 13, 99, 0}) == ""


class _Analyst:
    def __init__(self, answer: str):
        self.answer = answer
        self.prompts: list[str] = []

    def call(self, messages):
        self.prompts.append(messages[0]["content"])
        return self.answer


def _scan(monkeypatch, answer: str) -> tuple[tuple[str | None, str, dict], _Analyst]:
    analyst = _Analyst(answer)
    monkeypatch.setattr(mc, "_sweep", lambda queries, lang: SOURCES)
    monkeypatch.setattr(mc, "get_llm", lambda **kw: analyst)
    return mc.run_market_scan("AI-agenttialustat", queries=["q0", "q1", "q2"]), analyst


def _verdicts(off: set[int]) -> str:
    return "\n".join(f"SOURCE: {i} | {'off-topic' if i in off else 'on-topic'}" for i in range(1, 13))


def test_a_scan_of_mostly_off_topic_sources_publishes_nothing(monkeypatch):
    (md, err, facts), _ = _scan(
        monkeypatch, "## Ketkä täällä pelaavat\nMatkatoimistoja.\n" + _verdicts(set(range(1, 9)))
    )
    assert md is None and facts == {"queries": 3, "sources": 12, "off_topic": 8, "judged": True}
    assert err.startswith("8 of 12 sources were off the topic") and "'q0' 4 of 4" in err


def test_a_scan_with_a_few_off_topic_sources_is_published(monkeypatch):
    (md, err, facts), analyst = _scan(monkeypatch, "## Ketkä täällä pelaavat\nAnalyysi.\n" + _verdicts({3}))
    assert err == "" and md.startswith("## Ketkä täällä pelaavat") and facts["off_topic"] == 1
    assert "[1] https://s1.example" in analyst.prompts[0], "the sources are numbered for the analyst"


def test_an_analysis_with_no_verdicts_is_published_and_said_in_the_log(monkeypatch, capsys):
    (md, err, facts), _ = _scan(monkeypatch, "## Ketkä täällä pelaavat\nAnalyysi.")
    assert md and err == "" and facts["judged"] is False, "no word of a source is not a verdict against it"
    assert "marked no source on or off the topic" in capsys.readouterr().err


def test_only_a_company_from_an_on_topic_source_is_queued(capsys):
    md = (
        "## Ketkä täällä pelaavat\nAnalyysi.\n\n"
        "SOURCE: 1 | on-topic\nSOURCE: 2 | off-topic\nSOURCE: 3 | off-topic\n"
        "COMPANY: Kilpailija Oy | 1\n"
        "COMPANY: Matkatoimisto Oy | 2\n"
        "COMPANY: Molemmista Oy | 1, 2\n"
        "COMPANY: Lähteetön Oy\n"
        "COMPANY: Kilpailija Oy | 1"
    )
    clean, companies = mc._split_companies(md)
    assert companies == ["Kilpailija Oy", "Molemmista Oy"]
    assert clean == "## Ketkä täällä pelaavat\nAnalyysi.", "the lists are not part of the page"
    log = capsys.readouterr().err
    assert (
        "'Matkatoimisto Oy' comes from an off-topic source" in log and "'Lähteetön Oy' is listed with no source" in log
    )


# --- the refusal reaches the request record whole ---------------------------------------------------- #


def test_a_refused_scan_leaves_its_whole_reason_on_the_request(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    mc._PROCESSED.clear()
    last = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=8)).isoformat()
    req = {
        "id": "aimeat-weekly",
        "segment": "AI-agenttialustat",
        "status": "active",
        "period_hours": 168,
        "last_run": last,
    }
    calls: list[tuple[str, dict]] = []
    sources = [
        (f"a long query about something else entirely, number {i}", f"https://s{i}.example", LONG) for i in range(12)
    ]
    reason = mc.off_topic_reason(sources, set(range(1, 13)))
    assert len(reason) > 300, "longer than the cut the record's error once had"

    monkeypatch.setattr(
        mc,
        "read_workspace_objects",
        lambda _call, oid, wid, spaces=(): {"manifest": {}, "objects": {mc.IN_SPACE: [dict(req)], mc.OUT_SPACE: []}},
    )
    monkeypatch.setattr(mc, "_call", lambda tool, payload: calls.append((tool, payload)) or {"ok": True})
    facts = {"queries": 12, "sources": 12, "off_topic": 12, "judged": True}
    monkeypatch.setattr(mc, "run_market_scan", lambda *a, **k: (None, reason, facts))

    assert mc.process_market_scans(targets=[("org-1", "ws-1")]) == {"processed": 0, "failed": 1}
    written = [p for t, p in calls if t == "aimeat_workspace_write"]
    assert [p["space"] for p in written] == [mc.IN_SPACE, mc.IN_SPACE], "in-progress, then the failure; no analysis"
    final = written[-1]["value"]
    assert final["error"] == reason and final["status"] == "active" and final["last_run"] > last
    assert "report_error" not in final, "a request that names no watch reports nothing"


# --- what the scan did goes to the watch the request names ------------------------------------------- #

JUDGED = {"queries": 6, "sources": 12, "off_topic": 2, "judged": True}
WATCH = {"tool": "app-tool:owner/lifecycle-central.html:watch_report", "watch": "watch-market-scan"}


def test_a_published_scan_reads_green_with_what_it_did():
    state, reading = mc.scan_reading(
        "aimeat-weekly", JUDGED, out_id="scan-aimeat-weekly-2026-12-19", queued=3, mailed=True
    )
    assert state == "green"
    assert reading == (
        "aimeat-weekly: published scan-aimeat-weekly-2026-12-19. 12 source(s) from 6 query(ies), 2 off the topic. "
        "3 company research(es) queued. Mail requested."
    )


def test_a_scan_published_without_verdicts_reads_amber():
    state, reading = mc.scan_reading("r", {**JUDGED, "off_topic": 0, "judged": False}, out_id="scan-r")
    assert state == "amber" and "the off-topic check did not run" in reading


def test_an_off_topic_scan_reads_red_and_points_at_the_requests_error():
    facts = {"queries": 6, "sources": 12, "off_topic": 8, "judged": True}
    state, reading = mc.scan_reading("r", facts, error="8 of 12 sources were off the topic, ..." + "x" * 900)
    assert state == "red"
    assert reading == (
        "r: nothing published. 12 source(s) from 6 query(ies), 8 off the topic. "
        "The queries and what each brought are in the request's error field."
    )


def test_a_scan_that_failed_for_another_reason_reads_red_with_that_reason():
    state, reading = mc.scan_reading("r", {"queries": 6, "sources": 0}, error="no usable sources found")
    assert (state, reading) == ("red", "r: nothing published. no usable sources found")


def test_a_reading_never_passes_what_the_watch_takes():
    state, reading = mc.scan_reading("r", JUDGED, out_id="scan-" + "x" * 470, queued=2, mailed=True)
    assert len(reading) <= mc.READING_MAX and reading.startswith("r: published scan-x"), "whole parts, no cut word"


def _run_one(monkeypatch, tmp_path, req: dict, answer):
    """One due request through `process_market_scans`, with the app tool answering `answer`."""
    monkeypatch.chdir(tmp_path)
    mc._PROCESSED.clear()
    calls: list[tuple[str, dict]] = []
    reports: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        mc,
        "read_workspace_objects",
        lambda _call, oid, wid, spaces=(): {"manifest": {}, "objects": {mc.IN_SPACE: [dict(req)], mc.OUT_SPACE: []}},
    )
    monkeypatch.setattr(mc, "_call", lambda tool, payload: calls.append((tool, payload)) or {"ok": True})
    monkeypatch.setattr(mc, "run_market_scan", lambda *a, **k: ("## Ketkä täällä pelaavat\nAnalyysi.", "", JUDGED))

    def tool(agent, ref, payload):
        reports.append((agent, ref, payload))
        return answer

    monkeypatch.setattr("crewaimeat.app_tools.call_app_tool_ref", tool)
    result = mc.process_market_scans(targets=[("org-1", "ws-1")])
    final = [p for t, p in calls if t == "aimeat_workspace_write" and p["space"] == mc.IN_SPACE][-1]["value"]
    return result, reports, final


REQUEST = {"id": "one-shot", "segment": "AI-agenttialustat", "status": "requested"}


def test_a_scan_reports_its_round_to_the_watch_the_request_names(monkeypatch, tmp_path):
    result, reports, final = _run_one(
        monkeypatch,
        tmp_path,
        {**REQUEST, "watch_report": WATCH},
        '{"id": "watch-market-scan", "state": "green", "rounds": 1}',
    )
    assert result == {"processed": 1, "failed": 0}
    [(agent, ref, payload)] = reports
    assert (agent, ref) == (mc.AGENT, WATCH["tool"])
    assert payload == {
        "watch": "watch-market-scan",
        "state": "green",
        "reading": "one-shot: published scan-one-shot. 12 source(s) from 6 query(ies), 2 off the topic.",
        "agent": mc.AGENT,
    }
    assert final["status"] == "done" and final["report_error"] == ""


def test_a_refused_report_does_not_fail_the_scan_and_is_written_down(monkeypatch, tmp_path, capsys):
    refusal = (
        "app-tool:owner/lifecycle-central.html:watch_report did NOT run. The node answered SCOPE_DENIED (HTTP 403)"
    )
    result, _, final = _run_one(monkeypatch, tmp_path, {**REQUEST, "watch_report": WATCH}, refusal)
    assert result == {"processed": 1, "failed": 0}, "the analysis is published all the same"
    assert final["status"] == "done" and final["report_error"] == refusal
    assert "the round was NOT reported" in capsys.readouterr().err


def test_a_request_without_a_watch_calls_no_tool(monkeypatch, tmp_path):
    _, reports, final = _run_one(monkeypatch, tmp_path, dict(REQUEST), "{}")
    assert reports == [] and "report_error" not in final


def test_a_watch_report_without_its_two_names_is_said(monkeypatch, tmp_path):
    _, reports, final = _run_one(monkeypatch, tmp_path, {**REQUEST, "watch_report": {"watch": "w"}}, "{}")
    assert reports == [] and final["report_error"].startswith("watch_report needs")


@pytest.mark.parametrize("line", ["SOURCE: [4] | Off-Topic", "SOURCE:4|off-topic", "SOURCE: 4 | off-topic  "])
def test_a_source_line_is_read_in_the_shapes_a_model_writes_it(line):
    assert mc._source_verdicts(f"Analyysi.\n{line}\n") == {4: False}
