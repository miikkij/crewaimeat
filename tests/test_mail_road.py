"""postman's two mail roads (suositus 11, osa D; the owner's decision of 2026-12-21).

All four SMTP settings in .env: SMTP, as before. None of them (a hosted place): the owner's own address
through the node, aimeat_notify with email true. Some but not all: a broken setup, said and not guessed.
"""

from __future__ import annotations

import pytest

from crewaimeat import mail_contract as mc
from crewaimeat import notify_tool

SMTP_ENV = {
    "AIMEAT_SMTP_HOST": "smtp.example.org",
    "AIMEAT_SMTP_USER": "postman@example.org",
    "AIMEAT_SMTP_PASS": "x",
    "AIMEAT_MAIL_TO": "owner@example.org",
}


@pytest.fixture
def env(monkeypatch):
    for k in (*SMTP_ENV, "AIMEAT_SMTP_FROM", "AIMEAT_SMTP_PORT"):
        monkeypatch.delenv(k, raising=False)

    def put(**values):
        for k, v in values.items():
            monkeypatch.setenv(k, v)

    return put


@pytest.fixture
def notified(monkeypatch):
    """The node double: records each aimeat_notify and answers `emailed` as told."""
    calls: list[dict] = []
    answer = {"emailed": "sent"}

    def call(agent, tool, payload, **kw):  # noqa: ANN001, ANN003
        assert tool == "aimeat_notify"
        calls.append({"agent": agent, **payload})
        return answer.get("value", {"created": True, "muted": False, **answer})

    monkeypatch.setattr(notify_tool, "_aimeat_call", call)
    return calls, answer


def test_all_four_settings_choose_smtp_and_none_choose_the_node(env):
    assert mc.mail_road() == "notify"
    env(**SMTP_ENV)
    assert mc.mail_road() == "smtp"


def test_a_half_set_up_smtp_is_refused_by_name_and_sends_nothing(env, notified):
    env(AIMEAT_SMTP_HOST="smtp.example.org", AIMEAT_SMTP_USER="u")
    with pytest.raises(RuntimeError, match="AIMEAT_SMTP_PASS, AIMEAT_MAIL_TO missing"):
        mc.mail_road()
    err = mc.send_mail("Aihe", "Teksti")
    assert err and "half set up" in err
    assert notified[0] == [], "a broken setup is not quietly sent another way"


def test_without_smtp_the_owner_is_mailed_through_the_node(env, notified):
    calls, _ = notified
    assert mc.send_mail("Market scan", "# Tulokset\n\nRivi.") is None
    assert calls == [{"agent": "postman", "title": "Market scan", "body": "# Tulokset\n\nRivi.", "email": True}]


def test_a_mail_the_node_did_not_email_is_a_failure_with_its_reason(env, notified):
    _, answer = notified
    answer["emailed"] = "mail_off"
    err = mc.send_mail("Aihe", "Teksti")
    assert err and err.startswith("not emailed (mail_off)") and "this node sends no mail" in err


def test_a_refusal_carries_the_owner_s_allow_address(env, notified):
    _, answer = notified
    answer["value"] = {
        "ok": False,
        "error": {
            "code": "SCOPE_DENIED",
            "message": 'Scope "notifications:send" required.',
            "details": {"allow_url": "https://node.example/v1/allow?agent=postman&need=notifications%3Asend"},
        },
    }
    err = mc.send_mail("Aihe", "Teksti")
    assert err and "(refused)" in err and "https://node.example/v1/allow?agent=postman" in err


def test_a_named_recipient_is_not_sent_by_a_road_that_reaches_only_the_owner(env, notified):
    err = mc.send_mail("Aihe", "Teksti", to="someone@example.org")
    assert err and "reaches only the owner" in err
    assert notified[0] == []


def test_the_image_is_left_out_and_the_text_still_goes(env, notified):
    calls, _ = notified
    assert mc.send_mail("Aamuraportti", "Huomenta", image=b"\xff\xd8", image_mime="image/jpeg") is None
    assert calls[0]["body"] == "Huomenta"


def test_a_text_over_the_node_s_limit_is_cut_at_a_line_and_says_so(env, notified):
    calls, _ = notified
    body = "\n".join(f"rivi {i} " + "x" * 80 for i in range(400))  # ~35 000 characters
    assert mc.send_mail("Pitkä", body) is None
    sent = calls[0]["body"]
    assert len(sent) <= notify_tool.BODY_MAX
    assert sent.endswith(f"(The rest was cut here: the node's mail takes at most {notify_tool.BODY_MAX} characters.)")
    assert "\nrivi " in sent and not sent.split("\n\n(The rest")[0].endswith("x" * 81)


def test_the_morning_report_fetches_no_image_for_the_node_s_road(env, notified, monkeypatch):
    """The day image costs a search and a vision call; on the node's road it could not be carried."""
    looked: list[bool] = []
    monkeypatch.setattr(mc, "_day_image", lambda: looked.append(True) or (b"img", "image/jpeg"))
    for name in ("_activity_section", "_radar_section", "_grok_section", "_competitor_section"):
        monkeypatch.setattr(mc, name, lambda *a, **k: "")
    monkeypatch.setattr(mc, "_insights_section", lambda *a, **k: "")
    monkeypatch.setattr(mc, "_extra_sections", lambda *a, **k: "")
    monkeypatch.setattr(mc, "_radar_items", lambda: [])
    monkeypatch.setattr(mc, "_advance", lambda *a, **k: None)
    monkeypatch.setattr(mc, "_call", lambda *a, **k: None)
    monkeypatch.setattr("crewaimeat.activity_contract._gather", lambda *a, **k: [])
    monkeypatch.setattr("crewaimeat.grok_inbox.drain", lambda *a, **k: {})
    monkeypatch.setattr("crewaimeat.pulse.publish", lambda *a, **k: None)
    monkeypatch.setattr("crewaimeat.review_queue.publish", lambda *a, **k: None)
    monkeypatch.setattr("crewaimeat.share_public.sync", lambda *a, **k: None)
    monkeypatch.setattr("crewaimeat.aimeat_crew._aimeat_call", lambda *a, **k: None)  # the public mirror write
    monkeypatch.setattr(mc, "mark_local_run", lambda name, rid: None)  # never the machine's own mark
    mc.build_morning_report()
    assert looked == []
    assert notified[0] and "kuva:" not in notified[0][0]["body"]
