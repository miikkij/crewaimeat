"""crewaimeat.direct: a one-tool crew answers in code, and hands the model only what its rule cannot settle."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from crewaimeat import direct

TODAY = "2026-12-12"


def _task(text: str = "", **scope: str) -> dict:
    return {"id": "t1", "description": text, "scope": [{"name": k, "value": v} for k, v in scope.items()]}


# ── date + edition (the six Sanomat steps) ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("Write the Desk A category articles.", {"date": TODAY, "edition": "morning"}),
        ("Kirjoita iltapainoksen artikkelit", {"date": TODAY, "edition": "evening"}),
        ("Re-run 2026-12-10 evening edition", {"date": "2026-12-10", "edition": "evening"}),
        ("aja uudelleen 10.12.2026 aamun painos", {"date": "2026-12-10", "edition": "morning"}),
        ("eilinen iltapainos uudestaan", {"date": "2026-12-11", "edition": "evening"}),
        ("huomisen painos", {"date": "2026-12-13", "edition": "morning"}),
    ],
)
def test_the_rule_the_prompt_gave_the_model(text, want):
    assert direct.edition_args(_task(text), TODAY) == want


@pytest.mark.parametrize(
    "text",
    [
        "aja 10.12. iltapainos",  # a day with no year
        "joulukuun kolmannen painos",  # a month's name
        "perjantain painos",  # a weekday
        "toissapäivän painos",  # a relative day the rule does not name
        "2026-12-10 ja 2026-12-11",  # two dates
        "2026-02-30 painos",  # a date that does not exist
        "eilen tai huomenna",  # both
    ],
)
def test_what_the_rule_cannot_settle_goes_to_the_model(text):
    assert direct.edition_args(_task(text), TODAY) is None


def test_the_workflow_scope_wins_over_the_text():
    task = _task("Write the Desk A category articles (aamu).", **{"var.date": "2026-12-09", "var.edition": "evening"})
    assert direct.edition_args(task, TODAY) == {"date": "2026-12-09", "edition": "evening"}


def test_a_scope_value_the_engine_did_not_fill_is_not_taken():
    task = _task("ilta", **{"var.date": "<run-date>", "var.edition": "{edition}"})
    assert direct.edition_args(task, TODAY) == {"date": TODAY, "edition": "evening"}


# ── window and limit (some-listener, some-analyst) ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "want"),
    [("scan", 48), ("scan last 24h", 24), ("skannaa tänään", 24), ("scan the week", 168), ("scan 72 tuntia", 72)],
)
def test_window_hours(text, want):
    assert direct.window_hours(_task(text)) == {"hours": want}


def test_a_window_with_an_unread_number_goes_to_the_model():
    assert direct.window_hours(_task("scan top 10 since 3 days")) is None


@pytest.mark.parametrize(("text", "want"), [("draft", 5), ("draft 3 replies", 3), ("limit 8", 8)])
def test_draft_limit(text, want):
    assert direct.draft_limit(_task(text)) == {"limit": want}


def test_a_limit_with_an_unread_number_goes_to_the_model():
    assert direct.draft_limit(_task("draft for the top 2 of 7")) is None


# ── the tool is the crew's own ────────────────────────────────────────────────────────────────────


def _tool(name: str, seen: list):
    def func(**kw):
        seen.append(kw)
        return f"{name} report {kw}"

    return SimpleNamespace(name=name, func=func)


def test_one_tool_calls_the_crews_own_tool_once_and_returns_its_answer():
    seen: list = []
    on_task = direct.one_tool(lambda: [_tool("other", seen), _tool("scan_hn", seen)], "scan_hn", direct.window_hours)
    assert on_task(_task("scan last 24h")) == "scan_hn report {'hours': 24}"
    assert seen == [{"hours": 24}]


def test_one_tool_answers_none_without_calling_anything():
    seen: list = []
    on_task = direct.one_tool(lambda: [_tool("scan_hn", seen)], "scan_hn", direct.window_hours)
    assert on_task(_task("scan top 10 since 3 days")) is None and seen == []


def test_a_missing_tool_is_a_loud_failure():
    with pytest.raises(LookupError):
        direct.one_tool(lambda: [], "scan_hn", direct.no_args)(_task())


def test_edition_tool_uses_the_fleet_clock(monkeypatch):
    from crewaimeat import aimeat_crew

    monkeypatch.setattr(aimeat_crew, "today_local", lambda: TODAY)
    seen: list = []
    on_task = direct.edition_tool(lambda: [_tool("write_space_weather", seen)], "write_space_weather")
    on_task(_task("Space-weather article (NOAA/NASA)."))
    assert seen == [{"date": TODAY, "edition": "morning"}]


def test_adopt_task_is_answered_in_code(monkeypatch):
    from crewaimeat import contract_adopt

    calls: list = []
    monkeypatch.setattr(contract_adopt, "adopt_contract", lambda *a: calls.append(a) or "adopted")
    then = lambda _t: "not reached"  # noqa: E731
    on_task = direct.with_adopt("image-scout", {"id": "c"}, then)
    task = {
        "scope": [
            {"name": "kind", "value": "adopt-contract"},
            {"name": "organism_id", "value": "o"},
            {"name": "ws", "value": "w"},
        ]
    }
    assert on_task(task) == "adopted" and calls == [("image-scout", {"id": "c"}, "o", "w")]
    assert on_task(_task("scout")) == "not reached"


def test_adopt_task_without_a_workspace_goes_to_the_model():
    task = {"scope": [{"name": "kind", "value": "adopt-contract"}]}
    assert direct.with_adopt("a", {"id": "c"}, lambda _t: "x")(task) is None


# ── every wrapper crew declares it ────────────────────────────────────────────────────────────────

WRAPPERS = [
    "news_fetcher",
    "news_writer",
    "news_writer_b",
    "daily_features_writer",
    "space_weather_writer",
    "editorial_writer",
    "some_listener",
    "some_analyst",
    "activity_reporter",
    "cadence_followup",
    "image_scout",
]


@pytest.mark.parametrize("crew", WRAPPERS)
def test_every_one_tool_crew_runs_in_code(crew):
    """The crew file hands `on_task` to its CrewSpec (read statically: importing a crew starts nothing,
    but this keeps the test free of crewai)."""
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "crews" / f"{crew}_crew.py").read_text(encoding="utf-8")
    calls = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "CrewSpec"]
    assert calls, f"{crew}: no CrewSpec"
    assert any(kw.arg == "on_task" for c in calls for kw in c.keywords), f"{crew}: CrewSpec has no on_task"
