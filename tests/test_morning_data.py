"""The morning report's data product sections: what counts as changed, what a failed read says, and that
the observations of one organism never reach the public mirror or another organism's record."""

import datetime
from urllib.parse import parse_qs, urlsplit

from crewaimeat import mail_contract as mc
from crewaimeat import morning_data as md

NOW = datetime.datetime(2026, 12, 25, 7, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=2)))


class Res:
    def __init__(self, rows=None, status=200, code=None):
        self.status_code = status
        self._doc = {"data": {"rows": rows}} if rows is not None else {"error": {"code": code}}

    def json(self):
        return self._doc


def level(day, iso, name, n):
    return {"snapshot_date": day, "iso2": iso, "name_fi": name, "level": n}


HISTORY = [
    level("2026-12-23", "BB", "Barbados", 1),
    level("2026-12-23", "TT", "Trinidad ja Tobago", 3),
    level("2026-12-24", "BB", "Barbados", 2),
    level("2026-12-24", "TT", "Trinidad ja Tobago", 3),
    level("2026-12-25", "BB", "Barbados", 2),
    level("2026-12-25", "TT", "Trinidad ja Tobago", 2),
]


def obs(day, saved, title, source="https://example.org/a", topic="Alustat"):
    return {"date": day, "saved_at": saved, "title": title, "source": source, "topic": topic}


def node(history=(), observations=(), fail=None):
    """The rows endpoint for the searches the module makes: a period, one condition, an order, a limit."""

    def request(method, path):
        assert method == "GET"
        url = urlsplit(path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        name = url.path.split("/")[4]
        if fail and name == fail[0]:
            return fail[1]
        time = "snapshot_date" if name == md.WARNINGS[0] else "saved_at"
        rows = list(history if name == md.WARNINGS[0] else observations)
        rows = [r for r in rows if q.get("from", "") <= r[time] and ("to" not in q or r[time] <= q["to"])]
        if "filter" in q:
            col, op, val = q["filter"].split(" ")
            rows = [r for r in rows if (r[col] < val if op == "lt" else r[col] > val)]
        if "orderby" in q:
            rows.sort(key=lambda r: r[time], reverse=True)
        return Res(rows[: int(q["limit"])])

    return request


def test_the_first_report_compares_the_two_newest_days():
    s = md.warnings_section(node(HISTORY), {}, NOW.date())
    assert "Trinidad ja Tobago: taso laski 3 (vain välttämättömät matkat) → 2 (lisääntynyt varovaisuus)" in s.markdown
    assert "Barbados" not in s.markdown and "24.12. → 25.12." in s.markdown
    assert s.seen == {"warnings_day": "2026-12-25"}


def test_a_day_without_a_report_is_not_lost():
    s = md.warnings_section(node(HISTORY), {"warnings_day": "2026-12-23"}, NOW.date())
    assert s.markdown.index("**Barbados**: taso nousi 1") < s.markdown.index("Trinidad ja Tobago: taso laski")


def test_no_change_one_day_and_an_old_state_are_each_said():
    same = md.warnings_section(node(HISTORY[2:4] + [level("2026-12-25", "BB", "Barbados", 2)]), {}, NOW.date())
    assert "Minkään maan taso ei muuttunut (24.12. → 25.12.)" in same.markdown
    one = md.warnings_section(node(HISTORY[:2]), {}, datetime.date(2026, 12, 24))
    assert "Historia alkoi 23.12." in one.markdown and one.seen == {"warnings_day": "2026-12-23"}
    old = md.warnings_section(node(HISTORY), {"warnings_day": "2026-12-25"}, datetime.date(2026, 12, 30))
    assert "kartta ei ole päivittynyt" in old.markdown and old.seen == {}


def test_only_the_observations_after_the_last_report():
    rows = [
        obs("2026-12-20", "2026-12-23T05:05:13.932Z", "Vanha"),
        obs("2026-12-19", "2026-12-24T05:05:13.932Z", "Uusi [beta]"),
        obs("2026-12-24", "2026-12-24T05:05:13.932Z", "Outo osoite", source="javascript:alert(1)"),
    ]
    s = md.observations_section(node(observations=rows), {"observations_at": "2026-12-23T05:05:13.932Z"}, NOW)
    assert "Vanha" not in s.markdown
    assert "- 19.12. [Uusi (beta)](https://example.org/a)" in s.markdown
    assert "Outo osoite" in s.markdown and "javascript" not in s.markdown
    assert s.seen == {"observations_at": "2026-12-24T05:05:13.932Z"} and s.shareable is False
    none = md.observations_section(node(observations=rows), s.seen, NOW)
    assert "Ei uusia havaintoja" in none.markdown and none.seen == {}


def test_the_first_report_takes_one_day_and_counts_what_it_leaves_out():
    rows = [obs("2026-12-24", f"2026-12-24T05:06:{i:02d}.000Z", f"Havainto {i}") for i in range(20)]
    rows.append(obs("2026-12-01", "2026-12-01T05:05:00.000Z", "Viikkoja vanha"))
    text = md.observations_section(node(observations=rows), {}, NOW).markdown
    assert text.count("- 24.12.") == md.SHOWN and "Lisäksi 5 muuta." in text and "Viikkoja" not in text


def test_a_product_that_was_not_read_is_never_nothing_new():
    refused = (md.OBSERVATIONS[0], Res(status=404, code="NOT_FOUND"))
    warn, watch = md.sections(node(HISTORY, fail=refused), None, NOW)
    assert "Trinidad" in warn.markdown
    assert "tietoja ei saatu luettua: HTTP 404 NOT_FOUND" in watch.markdown and watch.seen == {}
    assert watch.shareable is False
    warn, _ = md.sections(node(fail=(md.WARNINGS[0], None)), None, NOW)
    assert "palvelin ei vastannut" in warn.markdown


def _report(monkeypatch, err):
    mails, records, writes = [], [], []
    for name in ("_activity_section", "_radar_section", "_grok_section", "_competitor_section", "_insights_section"):
        monkeypatch.setattr(mc, name, lambda *a, **k: "")
    monkeypatch.setattr(mc, "_extra_sections", lambda *a, **k: "")
    monkeypatch.setattr(mc, "_radar_items", lambda: [])
    monkeypatch.setattr(mc, "_day_image", lambda: None)
    monkeypatch.setattr(mc, "mail_road", lambda: "notify")
    monkeypatch.setattr(mc, "send_mail", lambda subject, body, **k: mails.append(body) or err)
    monkeypatch.setattr(mc, "_advance", lambda oid, wid, rec, **k: records.append(rec))

    def call(tool, payload):
        if tool == "aimeat_memory_write":
            writes.append(payload)
            return {"ok": True}
        return {"value": {"observations_at": "2000-01-01T00:00:00Z", "kept": 1}}

    monkeypatch.setattr(mc, "_call", call)
    rows = [obs("2026-12-24", "2026-12-24T05:05:13.932Z", "Vain jäsenille")]
    monkeypatch.setattr(mc, "_aimeat_request", lambda agent, method, path: node(HISTORY, rows)(method, path))
    monkeypatch.setattr("crewaimeat.activity_contract._gather", lambda *a, **k: [])
    monkeypatch.setattr("crewaimeat.grok_inbox.drain", lambda *a, **k: {})
    monkeypatch.setattr("crewaimeat.pulse.publish", lambda *a, **k: None)
    monkeypatch.setattr("crewaimeat.review_queue.publish", lambda *a, **k: None)
    monkeypatch.setattr("crewaimeat.share_public.sync", lambda *a, **k: None)
    monkeypatch.setattr(mc, "mark_local_run", lambda name, rid: None)  # never the machine's own mark
    mc.build_morning_report()
    return mails, records, {w["key"]: w for w in writes}


def test_the_observations_are_in_the_mail_and_nowhere_else(monkeypatch):
    mails, records, writes = _report(monkeypatch, None)
    assert "Vain jäsenille" in mails[0] and "Trinidad ja Tobago" in mails[0]
    assert "Vain jäsenille" not in records[0]["body_md"] and "Trinidad ja Tobago" in records[0]["body_md"]
    public = [w for w in writes.values() if w["visibility"] == "public"]
    assert len(public) == 2
    for w in public:
        assert "Vain jäsenille" not in str(w["value"]) and "Trinidad ja Tobago" in w["value"]["body_md"]
    seen = writes[md.SEEN_KEY]
    assert seen["visibility"] == "private"
    assert seen["value"] == {"observations_at": "2026-12-24T05:05:13.932Z", "warnings_day": "2026-12-25", "kept": 1}


def test_a_mail_that_failed_is_told_again_the_next_time(monkeypatch):
    _, _, writes = _report(monkeypatch, "SMTP send failed")
    assert md.SEEN_KEY not in writes
