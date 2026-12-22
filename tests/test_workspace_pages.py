"""A workspace larger than one answer is read whole (crewaimeat.workspace_pages).

The double cuts its answers as the node does (aimeat-protocol 6a0784cad1: services/workspace/read-page.ts
and tool-ops.ts): the read without ids gives `limit` entries per space (50 when none is asked, 150 at
most), newest change first, with every space's total in `counts` and the rest in `page.more`; the read
with ids stops at the size of one answer and names the rest in `not_opened`. Offline.
"""

from __future__ import annotations

import pytest

from crewaimeat import cadence_contract as cc
from crewaimeat import record_wake as rw
from crewaimeat import some_listener as sl
from crewaimeat import workspace_tools as wt


class BigNode:
    """`records` is {space: {id: {"updated", "value", "published"}}}."""

    def __init__(self, records: dict, *, opens: int = 1000) -> None:
        self.records = records
        self.opens = opens  # records one answer has room for
        self.reads: list[dict] = []
        self.writes: list[dict] = []
        self.after_read = lambda n: None  # called with the number of reads so far

    def _entries(self, space: str) -> list[dict]:
        rows = [
            {"id": i, "title": i, "updated": r["updated"], "published": r.get("published", True),
             "has_draft": not r.get("published", True)}
            for i, r in self.records[space].items()
        ]  # fmt: skip
        return sorted(sorted(rows, key=lambda r: r["id"]), key=lambda r: r["updated"], reverse=True)

    def __call__(self, tool: str, payload: dict, **_kw):
        if tool != "aimeat_workspace_read":
            self.writes.append({"tool": tool, **payload})
            return {"ok": True}
        self.reads.append(payload)
        answer = self._open(payload) if "ids" in payload else self._index(payload)
        self.after_read(len(self.reads))
        return answer

    def _open(self, payload: dict) -> dict:
        have = [i for i in payload["ids"] if i in self.records[payload["space"]]]
        items = [
            {"space": payload["space"], "id": i, "published": r.get("published", True), "value": r["value"]}
            for i in have[: self.opens]
            for r in [self.records[payload["space"]][i]]
        ]
        left = have[self.opens :]
        return {"mode": "content", "items": items, **({"not_opened": left} if left else {})}

    def _index(self, payload: dict) -> dict:
        limit = min(payload.get("limit", 50), 150)
        index, more = {}, {}
        for space in [payload["space"]] if "space" in payload else self.records:
            rows = self._entries(space)
            if payload.get("cursor"):
                at, rid = payload["cursor"].split("|")
                rows = [r for r in rows if r["updated"] < at or (r["updated"] == at and r["id"] > rid)]
            index[space] = rows[:limit]
            if rows[limit:]:
                last = rows[limit - 1]
                more[space] = {"remaining": len(rows) - limit, "next_cursor": f"{last['updated']}|{last['id']}"}
        return {
            "mode": "index",
            "manifest": {
                "name": "W",
                "objectTypes": [{"name": s, "namespace": f"ns.{s}", "mode": "records"} for s in self.records],
            },
            "counts": {s: len(r) for s, r in self.records.items()},
            "index": index,
            "page": {"limit": limit, "shown": {}, "more": more},
        }


def _at(n: int) -> str:
    return f"2026-12-{1 + n // 1440:02d}T{n // 60 % 24:02d}:{n % 60:02d}:00.000Z"


def _many(n: int, prefix: str = "r", **fields) -> dict:
    return {f"{prefix}-{i:04d}": {"updated": _at(i), "value": {"n": i, **fields}} for i in range(n)}


# ── the reader ───────────────────────────────────────────────────────────────
def test_every_page_of_every_space_is_read():
    node = BigNode({"contact": _many(266, "c"), "task": _many(284, "t"), "note": _many(3, "n")})

    data = wt.read_workspace_objects(node, "org", "w")

    assert {s: len(r) for s, r in data["objects"].items()} == {"contact": 266, "task": 284, "note": 3}
    assert {s: len(r) for s, r in data["index"].items()} == {"contact": 266, "task": 284, "note": 3}
    assert data["objects"]["contact"][0]["n"] == 265, "newest change first, as the node orders it"
    assert data["page"]["more"] == {}


def test_the_ids_of_a_space_that_is_not_opened_are_whole_too():
    node = BigNode({"opportunity": _many(1429, "o")})
    data = wt.read_workspace_objects(node, "org", "w", spaces=[])
    assert len(wt.published_ids(data, "opportunity")) == 1429
    assert not [r for r in node.reads if "ids" in r]


def test_a_workspace_of_one_page_costs_one_index_read():
    node = BigNode({"contact": _many(50, "c")})
    wt.read_workspace_objects(node, "org", "w", spaces=[])
    assert len(node.reads) == 1


def test_the_records_one_answer_had_no_room_for_are_asked_for_again():
    node = BigNode({"contact": _many(40, "c")}, opens=7)
    data = wt.read_workspace_objects(node, "org", "w")
    assert sorted(r["n"] for r in data["objects"]["contact"]) == list(range(40))


def test_a_record_changed_between_two_pages_is_not_lost():
    """It moves to the first page, which is already read; the total says one is missing."""
    node = BigNode({"contact": _many(260, "c")})

    def touch(reads: int) -> None:
        if reads == 1:
            node.records["contact"]["c-0003"]["updated"] = _at(5000)

    node.after_read = touch
    data = wt.read_workspace_objects(node, "org", "w", spaces=[])
    assert "c-0003" in wt.published_ids(data, "contact") and len(data["index"]["contact"]) == 260


def test_a_space_that_cannot_be_read_whole_makes_the_workspace_not_read(capsys):
    node = BigNode({"contact": _many(260, "c")})
    real = node._index
    node._index = lambda p: None if p.get("cursor") else real(p)
    assert wt.read_workspace_objects(node, "org", "w") is None

    node._index = lambda p: {**real(p), "counts": {"contact": 999}}
    assert wt.read_workspace_objects(node, "org", "w") is None
    assert capsys.readouterr().err.count("could not be read whole") == 2


def test_a_batch_that_opens_nothing_ends():
    node = BigNode({"contact": _many(5, "c")}, opens=0)
    assert wt.read_workspace_objects(node, "org", "w") is None


# ── the readers that decide by it ────────────────────────────────────────────
def test_the_radar_does_not_write_over_an_opportunity_past_the_first_page(monkeypatch):
    """A person's triage lives on the record; a hit that comes back is skipped by its id."""
    node = BigNode({"opportunity": _many(300, "o"), "reply-draft": {}})
    monkeypatch.setattr(sl, "_aimeat_call", lambda agent, tool, payload, **kw: node(tool, payload))
    hit = {"key": "o-0001", "source": "hn", "url": "u", "title": "t"}

    done = sl._sync_to_radar([hit], "2026-12-22", sl._radar_index())

    assert (done["added"], done["skipped"], node.writes) == (0, 1, [])


def test_a_backfill_starts_from_the_oldest_record_there():
    node = BigNode({"requests": _many(120, "q")})
    wake = rw.RecordWake.__new__(rw.RecordWake)
    wake.agent_name = "a"
    wake._call = lambda agent, tool, payload, **kw: node(tool, payload)
    _, _, rows = wake._index({"organism_id": "org", "ws": "w", "space": "ns.requests"})
    fresh, _ = rw.new_records(rows, {"mark": "", "recent": {}})
    assert len(fresh) == 120 and fresh[0]["id"] == "q-0000"


# ── cadence-followup leaves its drafts alone ─────────────────────────────────
@pytest.fixture
def crm(monkeypatch):
    def lead(i: int) -> dict:
        return {"updated": _at(i), "value": {"id": f"c-{i:03d}", "tila": "uusi", "luotu": "2026-10-01"}}

    node = BigNode({
        "contact": {f"c-{i:03d}": lead(i) for i in range(60)},
        "company": {}, "deal": {}, "activity": {}, "crm-task": {},
    })  # fmt: skip
    monkeypatch.setattr(cc, "_call", lambda tool, payload, **kw: node(tool, payload))
    monkeypatch.setattr(cc, "_own_gaii", lambda: "cadence-followup#o@n")
    monkeypatch.setattr(cc, "_PROCESSED", set())
    return node


def _run() -> dict:
    cc._PROCESSED.clear()  # a new worker
    return cc.process_cadence_followups(max_items=100, targets=[("org", "w")], band="propose")


def test_a_draft_that_is_there_is_not_written_again(crm):
    for i in range(60):
        tid = cc.dedup_id(f"new_contact_no_task:c-{i:03d}")
        crm.records["crm-task"][tid] = {"updated": _at(i), "published": False, "value": {"id": tid}}

    assert _run()["created"] == 0 and crm.writes == []

    del crm.records["crm-task"]["cf-new_contact_no_task-c-007"]
    assert _run()["created"] == 1
    assert [w["id"] for w in crm.writes] == ["cf-new_contact_no_task-c-007"]


def test_an_open_task_past_the_first_page_still_holds_its_contact(crm):
    crm.records["crm-task"] = {
        f"d-{i:03d}": {"updated": _at(100 + i), "published": False, "value": {}} for i in range(80)
    }
    crm.records["crm-task"]["t-old"] = {
        "updated": _at(1), "value": {"id": "t-old", "tila": "open", "kontakti_ref": "c-005"},
    }  # fmt: skip

    _run()

    assert len(crm.writes) == 59 and "cf-new_contact_no_task-c-005" not in {w["id"] for w in crm.writes}
