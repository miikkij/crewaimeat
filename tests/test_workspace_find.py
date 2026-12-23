"""read_workspace shows a model every record there is: it says when an index is cut, gives the next page,
and finds records by what is in them.

The double answers as aimeat.io did on 2026-12-22: 50 entries per space, 150 at most, `counts`,
`page.more` with a cursor, `not_opened`, and an unknown space or a made-up cursor refused in words."""

from __future__ import annotations

import json

import pytest

from crewaimeat import workspace_tools

KINDS = [
    {"name": "contact", "namespace": "crm.contacts", "backing": "memory", "mode": "records"},
    {"name": "crm-task", "namespace": "crm.tasks", "backing": "memory", "mode": "records"},
    {"name": "mail", "namespace": "crm.mail", "backing": "rows", "mode": "rows"},
]


class Node:
    def __init__(self, spaces: dict[str, dict[str, dict]], room: int = 1000):
        self.spaces, self.room, self.reads, self.broken = spaces, room, [], None

    def __call__(self, agent, tool, payload, **kw):
        if tool == "aimeat_organism_list":
            return {"organisms": [{"id": "o1", "name": "Koe Oy"}]}
        if tool == "aimeat_workspace_list":
            return {"workspaces": [{"id": "ws-1", "name": "CADENCE"}]}
        if tool == "aimeat_workspace_rows_read":
            rows = [{"rowId": i, "updatedAt": "2026-12-20", "body": b} for i, b in self.spaces.get("mail", {}).items()]
            return {"space": "mail", "rows": rows, "cursor": None}
        assert tool == "aimeat_workspace_read"
        self.reads.append(payload)
        if self.broken and self.broken(payload):
            return None
        space = next((k["name"] for k in KINDS if payload.get("space") in (k["name"], k["namespace"])), None)
        if payload.get("space") and not space:
            return self.no(f'This workspace has no records or document space "{payload["space"]}".')
        if payload.get("ids"):
            asked = [(n, i) for n, rs in self.spaces.items() for i in payload["ids"] if i in rs and space in (None, n)]
            items = [
                {"space": n, "id": i, "value": self.spaces[n][i], "published": True} for n, i in asked[: self.room]
            ]
            rest = [i for _n, i in asked[self.room :]]
            return {"mode": "content", "items": items, **({"not_opened": rest} if rest else {})}
        start = 0
        if payload.get("cursor"):
            if not payload["cursor"].startswith("at-"):
                return self.no("`cursor` is not a next_cursor this read gave.")
            start = int(payload["cursor"][3:])
        limit = payload.get("limit", 50)
        index, more = {}, {}
        for name, records in self.spaces.items():
            if space not in (None, name):
                continue
            ids = list(records)[start : start + limit]
            index[name] = [
                {"id": i, "title": i, "updated": f"2026-12-{28 - list(records).index(i) // 20:02d}", "published": True}
                for i in ids
            ]
            left = len(records) - start - len(ids)
            if left > 0:
                more[name] = {"remaining": left, "next_cursor": f"at-{start + limit}"}
        return {
            "mode": "index",
            "manifest": {"objectTypes": KINDS},
            "counts": {n: len(r) for n, r in self.spaces.items()},
            "index": index,
            "page": {"limit": limit, "shown": {n: len(r) for n, r in index.items()}, "more": more},
            "hint": 'aimeat_workspace_read(ids:["<id>"])',
        }

    @staticmethod
    def no(message):
        return {"ok": False, "error": {"code": "INVALID_INPUT", "message": message}}


def contacts(n: int) -> dict[str, dict]:
    return {f"c-{i}": {"id": f"c-{i}", "etunimi": f"Nimi{i}", "sukunimi": "Testaaja"} for i in range(n)}


@pytest.fixture
def crm(monkeypatch):
    def install(spaces, **kw):
        node = Node(spaces, **kw)
        monkeypatch.setattr(workspace_tools, "_aimeat_call", node)
        tool = {t.name: t for t in workspace_tools.make_workspace_tools("crm")}["read_workspace"]
        return node, lambda **a: tool.run(workspace="CADENCE", **a)

    return install


def body(out: str) -> dict:
    return json.loads(out[out.index("{") :])


def test_a_cut_index_says_so_and_names_the_ways_on(crm):
    _node, read = crm({"contact": contacts(266), "crm-task": {"t-1": {"id": "t-1"}}})
    out = read()
    first = out.splitlines()[0]
    assert "contact (50 of 266 shown)" in first and "find=" in first and "cursor=" in first
    assert "crm-task" not in first, "a space that is all there is not named"
    assert "aimeat_workspace_read" not in out, "the node's hint names arguments this tool does not take"


def test_a_whole_index_carries_no_warning(crm):
    _node, read = crm({"contact": contacts(3)})
    assert read().startswith("{")


def test_every_record_is_reached_page_by_page(crm):
    _node, read = crm({"contact": contacts(400), "crm-task": {}})
    seen, cursor = [], ""
    for _ in range(3):
        got = body(read(space="contact", cursor=cursor))
        seen += [r["id"] for r in got["index"]["contact"]]
        cursor = (got["page"]["more"].get("contact") or {}).get("next_cursor", "")
    assert len(set(seen)) == 400 and cursor == ""


def test_a_person_past_page_one_is_found_by_name(crm):
    # The first name and the last name are two fields, the title is the id, and the record is entry 401.
    people = contacts(400)
    people["c-x"] = {"id": "c-x", "etunimi": "Kalle", "sukunimi": "Mäkinen", "muistiinpano": "x" * 900}
    _node, read = crm({"contact": people, "crm-task": {"t-1": {"id": "t-1", "otsikko": "Soita: Kalle"}}})
    out = read(find="kalle mäkinen")
    got = body(out)
    assert [r["id"] for r in got["records"]] == ["c-x"]
    assert got["records"][0]["found_in"] == {"etunimi": "Kalle", "sukunimi": "Mäkinen"}
    assert out.startswith("1 record(s)") and "401 contact, 1 crm-task" in out
    assert {r["id"] for r in body(read(find="Kalle"))["records"]} == {"c-x", "t-1"}
    assert {r["id"] for r in body(read(find="Kalle", space="crm.contacts"))["records"]} == {"c-x"}


def test_the_nodes_warning_follows_a_marked_record_only(crm, monkeypatch):
    node, read = crm({"contact": contacts(2)})

    def with_risk(agent, tool, payload, **kw):
        got = node(agent, tool, payload, **kw)
        for item in got.get("items") or []:
            item["content_risk"] = {"marked": item["id"] == "c-1", "marks": []}
        return got

    monkeypatch.setattr(workspace_tools, "_aimeat_call", with_risk)
    marked = {r["id"]: "content_risk" in r for r in body(read(find="Testaaja"))["records"]}
    assert marked == {"c-0": False, "c-1": True}


def test_a_long_field_is_shown_around_the_word(crm):
    note = "a" * 5000 + " tarjous lähti " + "b" * 5000
    _node, read = crm({"contact": {"c-1": {"id": "c-1", "muistiinpano": {"fi": [note]}}}})
    found = body(read(find="tarjous"))["records"][0]["found_in"]
    assert list(found) == ["muistiinpano.fi"] and "tarjous lähti" in found["muistiinpano.fi"]
    assert len(found["muistiinpano.fi"]) < 300


def test_records_the_answer_had_no_room_for_are_searched_too(crm):
    _node, read = crm({"contact": contacts(120)}, room=25)
    assert body(read(find="Nimi119"))["matches"] == 1


def test_more_matches_than_are_shown_are_counted(crm):
    _node, read = crm({"contact": contacts(400)})
    out = read(find="Testaaja")
    assert out.startswith("400 record(s)") and "The newest 150 are shown" in out
    assert len(body(out)["records"]) == 150


def test_no_match_is_said_of_records_that_were_all_read(crm):
    node, read = crm({"contact": contacts(400), "mail": {}})
    out = read(find="Kalle")
    assert out.startswith("0 record(s)") and "400 contact" in out and "0 mail" in out
    for broken in (lambda p: "ids" in p, lambda p: "cursor" in p):
        node.broken = broken
        out = read(find="Kalle")
        assert "says nothing about what is in it" in out and "0 record" not in out


def test_ids_that_did_not_fit_are_named(crm):
    _node, read = crm({"contact": contacts(5)}, room=3)
    out = read(ids="c-0, c-1, c-2, c-3, c-4")
    assert out.splitlines()[0].endswith("ids=c-3, c-4") and len(body(out)["items"]) == 3


def test_a_refusal_is_given_in_the_nodes_own_words(crm):
    node, read = crm({"contact": contacts(1)})
    assert 'no records or document space "deals"' in read(space="deals")
    assert 'no records or document space "deals"' in read(space="deals", find="x")
    assert "is not a next_cursor" in read(space="contact", cursor="made-up")
    before = len(node.reads)
    assert "`cursor` needs `space`" in read(cursor="at-50") and len(node.reads) == before
