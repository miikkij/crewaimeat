"""A morning report whose 07:00 run did not happen goes out later the same day, once."""

import datetime

import pytest

from crewaimeat import mail_contract as mc

DAY = datetime.datetime(2026, 12, 24, 13, 26, tzinfo=mc._TZ)
RID = "morning-2026-12-24"


def index(*ids):
    rows = [{"id": i, "published": True} for i in ids]
    return {"manifest": {"objectTypes": [{"name": mc.IN_SPACE}]}, "index": {mc.IN_SPACE: rows}, "objects": {}}


@pytest.fixture
def marks(monkeypatch):
    kept: set[tuple[str, str]] = set()
    monkeypatch.setattr(mc, "mark_local_run", lambda name, rid: kept.add((name, rid)))
    monkeypatch.setattr(mc, "last_local_run", lambda name, rid: DAY if (name, rid) in kept else None)
    return kept


def answers(monkeypatch, data):
    monkeypatch.setattr(mc, "read_workspace_objects", lambda *a, **k: data)


def test_the_fleet_started_at_noon_still_sends_today_s_report(monkeypatch, marks):
    answers(monkeypatch, index("morning-2026-12-23"))
    assert mc.morning_report_state(DAY) == "due"
    assert mc.morning_report_state(DAY.replace(hour=23, minute=59)) == "due"
    assert mc.morning_report_state(DAY.replace(hour=6, minute=59)) == "early"


def test_a_report_that_went_out_is_not_sent_later(monkeypatch, marks):
    answers(monkeypatch, index(RID))
    assert mc.morning_report_state(DAY) == "sent"


@pytest.mark.parametrize("data", [None, {}, {"error": "x"}])
def test_a_late_report_waits_for_a_read_that_answers(monkeypatch, marks, data):
    """Every wake of the day asks again: taking a failed read for "due" would mail at each of them."""
    answers(monkeypatch, data)
    assert mc.morning_report_state(DAY) == "unread"
    assert mc.morning_report_state(DAY.replace(hour=7, minute=5)) == "due"


def test_the_machine_s_mark_ends_the_day_when_the_record_was_not_saved(monkeypatch, marks):
    answers(monkeypatch, index())
    marks.add((mc._REPORT_MARK, RID))
    assert mc.morning_report_state(DAY) == "sent"


def _pass(monkeypatch, state, sent=1):
    built = []
    monkeypatch.setattr(mc, "morning_report_state", lambda now=None: state)
    out = {"sent": sent, "failed": 1 - sent}
    monkeypatch.setattr(mc, "build_morning_report", lambda: built.append(1) or out)
    monkeypatch.setattr("crewaimeat.subscriber_briefing.build_all", lambda **k: {"built": [], "failed": {}})
    monkeypatch.setattr(mc, "check_inbox", lambda: {})
    monkeypatch.setattr(mc, "process_mail", lambda: {"sent": 0, "failed": 0})
    return mc.idle_pass(), len(built)


def test_the_pass_says_what_became_of_the_report(monkeypatch):
    assert _pass(monkeypatch, "due") == ({"sent": 1, "failed": 0, "report": "today's report was sent now"}, 1)
    res, built = _pass(monkeypatch, "due", sent=0)
    assert res["failed"] == 1 and "could not be sent" in res["report"] and built == 1
    for state, word in (("early", "not due"), ("sent", "already"), ("unread", "NOT sent")):
        res, built = _pass(monkeypatch, state)
        assert word in res["report"] and built == 0 and res["sent"] == 0
