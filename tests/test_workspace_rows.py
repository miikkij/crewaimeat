"""A CRM whose records became rows: every reader and writer here goes to the rows, never to the old copy.

`Crm` answers as production did on 2026-12-23 (ws-mrkj9sbei68): the index with its manifest, counts and
locked schemas, `aimeat_workspace_read` refusing a row space, rows in pages under a cursor, one row by id
over REST (404 NOT_FOUND when there is none), and an append that refuses a field the schema does not have.
"""

from __future__ import annotations

import json

import pytest

from crewaimeat import cadence_contract, kauppa_crm, workspace_rows, workspace_tools

ME = "happydude500001@aimeat-finland-001-genesis"
COMMON = ["id", "luotu", "luonut", "version", "omistaja", "poistettu", "arkistoitu", "lisakentat", "paivitetty",
          "paivittanyt", "lahde_tunnisteet"]  # fmt: skip
KEYS = {
    "contacts": ["tila", "email", "lahde", "tagit", "etunimi", "sukunimi", "email_norm", "yritys_ref", "muistiinpano",
                 "nimi_nayttoon", "viimeisin_kosketus"],
    "companies": ["nimi", "domain"],
    "deals": ["otsikko", "arvo", "tila", "putki_ref", "vaihe_ref", "vaihe_nimi", "kontakti_ref"],
    "activities": ["tyyppi", "tila", "tulos", "ajankohta", "kontakti_ref"],
    "tasks": ["tila", "kuvaus", "tyyppi", "otsikko", "eranpaiva", "kontakti_ref", "deal_ref", "prioriteetti"],
}  # fmt: skip
OLD = {"contact": "crm.contacts", "company": "crm.companies", "deal": "crm.deals", "activity": "crm.activities",
       "crm-task": "crm.tasks"}  # fmt: skip


class Response:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class Crm:
    def __init__(self, rows=None, records=None, done=True, page=2):
        self.rows = {s: dict((rows or {}).get(s) or {}) for s in KEYS}
        self.records = {s: dict((records or {}).get(s) or {}) for s in OLD}
        self.done, self.page, self.calls = done, page, []
        self.config_answers = self.row_answers = True
        self.imported: list[dict] = []
        self.deny_import = False

    def types(self):
        old = [{"name": n, "namespace": ns, "backing": "memory", "mode": "records"} for n, ns in OLD.items()]
        new = [{"name": n, "namespace": f"crm.rows.{n}", "backing": "rows"} for n in KEYS]
        return [*old, {"name": "stride-config", "namespace": "crm.strideconfig", "backing": "memory"}, *new]

    @staticmethod
    def no(code, message):
        return {"ok": False, "error": {"code": code, "message": message}}

    def __call__(self, agent, tool, payload, **kw):
        self.calls.append((tool, payload))
        if tool == "aimeat_organism_list":
            return {"organisms": [{"id": "o1", "name": "CADENCE"}]}
        if tool == "aimeat_workspace_list":
            return {"workspaces": [{"id": "ws-1", "name": "CRM"}]}
        if tool == "aimeat_agents_list":
            return {"agents": []}
        if tool == "aimeat_workspace_read":
            space = payload.get("space")
            if space in KEYS:
                return self.no("INVALID_INPUT", f'This workspace has no records or document space "{space}".')
            if payload.get("ids"):
                if space == "stride-config":
                    if not self.config_answers:
                        return None
                    value = {"id": "config", "migration": {"done": self.done}}
                    return {"items": [{"space": space, "id": "config", "value": value, "published": True}]}
                items = [
                    {"space": s, "id": i, "value": r[i], "published": True}
                    for s, r in self.records.items()
                    for i in payload["ids"]
                    if i in r and space in (None, s)
                ]
                found = {i["id"] for i in items}
                return {"items": items, "missing": [i for i in payload["ids"] if i not in found]}
            index = {s: [{"id": i, "title": i, "published": True} for i in r] for s, r in self.records.items()}
            return {
                "mode": "index",
                "manifest": {"objectTypes": self.types()},
                "schemas": {f"crm.rows.{n}": {"properties": dict.fromkeys([*COMMON, *k], {})} for n, k in KEYS.items()},
                "counts": {n: len(r) for n, r in {**self.records, **self.rows}.items()},
                "index": index,
            }
        if tool == "aimeat_workspace_rows_read":
            if not self.row_answers:
                return None
            start = int(payload.get("cursor") or 0)
            listed = list(self.rows[payload["space"]].items())
            end = start + min(self.page, payload.get("limit", 100))
            rows = [{"rowId": i, "occurredAt": "2026-11-01T00:00:00.000Z", "body": b} for i, b in listed[start:end]]
            return {"space": payload["space"], "rows": rows, "cursor": str(end) if end < len(listed) else None}
        if tool == "aimeat_workspace_rows_append":
            for r in payload["rows"]:
                extra = set(r["body"]) - {*COMMON, *KEYS[payload["space"]]}
                if extra:
                    return self.no("SCHEMA_VALIDATION_FAILED", f"unknown {sorted(extra)}")
                self.rows[payload["space"]][r["row_id"]] = json.loads(json.dumps(r["body"]))
            return {"written": len(payload["rows"]), "row_ids": [r["row_id"] for r in payload["rows"]]}
        if tool == "aimeat_extension_invoke":
            if self.deny_import:
                return self.no("SCOPE_DENIED", 'Scope "ext:invoke" required.')
            row = payload["input"]["rows"][0]
            self.imported.append(row)
            body = {**{k: v for k, v in row.items() if k != "source_id"}, "id": "x-" + row["source_id"]}
            body["lahde_tunnisteet"] = [{"system": payload["input"]["sourceSystem"], "id": row["source_id"]}]
            self.rows["deals"][body["id"]] = body
            return {"ok": True, "counts": {"create": 1, "update": 0, "skip": 0, "invalid": 0}, "problems": []}
        raise AssertionError(f"the old copy was written: {tool} {payload}")

    def request(self, agent, method, path, **kw):
        space, row_id = path.split("?")[0].split("/")[-2:]
        if not self.row_answers:
            return Response(503, self.no("UNAVAILABLE", "later"))
        body = self.rows[space.removeprefix("crm.rows.")].get(row_id)
        if body is None:
            return Response(404, self.no("NOT_FOUND", f'No row "{row_id}" in {space}.'))
        return Response(200, {"ok": True, "data": {"row": {"rowId": row_id, "occurredAt": "2026-11-01", "body": body}}})


@pytest.fixture
def crm(monkeypatch):
    def install(**kw):
        node = Crm(**kw)
        monkeypatch.setattr(workspace_tools, "_aimeat_call", node)
        monkeypatch.setattr(workspace_tools, "_aimeat_request", node.request)
        monkeypatch.setattr(cadence_contract, "_aimeat_call", node)
        monkeypatch.setattr(cadence_contract, "_PROCESSED", set())
        monkeypatch.setattr(cadence_contract, "_GAII_CACHE", {})
        return node

    return install


def write(space, fields, record_id=""):
    return workspace_tools.write_record("me#o@n", "o1", "ws-1", space, fields, record_id)


def tools(name):
    tool = {t.name: t for t in workspace_tools.make_workspace_write_tools("me")}[name]
    return lambda **a: tool.run(workspace="CRM", **a)


TASK = {"id": "t-1", "tila": "open", "otsikko": "Soita Kallelle", "tyyppi": "call", "luotu": "2026-12-01", "version": 3}


# ── writing ────────────────────────────────────────────────────────────────────────────────────
def test_a_change_to_a_row_keeps_what_it_does_not_name_and_raises_the_version(crm):
    n = crm(rows={"tasks": {"t-1": {**TASK, "lahde_tunnisteet": [{"system": "cadence", "id": "t-1"}]}}})
    done = write("tasks", {"tila": "done"}, "t-1")
    row = n.rows["tasks"]["t-1"]
    assert done["created"] is False
    assert (row["tila"], row["otsikko"], row["version"], row["paivittanyt"]) == ("done", "Soita Kallelle", 4, "me#o@n")
    assert row["lahde_tunnisteet"], "a field nobody named stays"
    sent = [p for t, p in n.calls if t == "aimeat_workspace_rows_append"][0]["rows"][0]
    assert sent["occurred_at"] == "2026-11-01", "a changed row keeps its place in the order"


def test_a_new_row_says_who_made_it_and_starts_at_version_one(crm):
    n = crm()
    done = write("tasks", {"otsikko": "Kumppaniehdokas", "tyyppi": "muu", "tila": "open"}, "partner-x-com")
    row = n.rows["tasks"]["partner-x-com"]
    assert done["created"] and row["id"] == "partner-x-com" and row["version"] == 1
    assert row["luonut"] == "me#o@n" and row["luotu"]


@pytest.mark.parametrize("space, new", [("crm-task", "tasks"), ("contact", "contacts"), ("crm.contacts", "contacts")])
def test_the_old_copy_is_refused_with_the_name_of_the_new_space(crm, space, new):
    n = crm()
    with pytest.raises(workspace_tools.WorkspaceWriteError, match=f"'{new}'"):
        write(space, {"otsikko": "x"}, "t-9")
    assert not any(t == "aimeat_workspace_write" for t, _ in n.calls)


def test_a_crm_that_has_not_moved_keeps_its_records(crm):
    crm(done=False)
    with pytest.raises(workspace_tools.WorkspaceWriteError, match="has not moved"):
        write("tasks", {"otsikko": "x"}, "t-9")
    with pytest.raises(AssertionError, match="aimeat_workspace_write"):  # it goes on to the record, as before
        write("crm-task", {"otsikko": "x"}, "t-9")


def test_nothing_is_written_when_the_crm_does_not_say_which_copy_is_live(crm):
    n = crm()
    n.config_answers = False
    for space in ("crm-task", "tasks"):
        with pytest.raises(workspace_tools.WorkspaceWriteError, match="Nothing was written"):
            write(space, {"otsikko": "x"}, "t-9")


def test_a_row_that_cannot_be_read_is_not_replaced(crm):
    n = crm(rows={"tasks": {"t-1": dict(TASK)}})
    n.row_answers = False
    with pytest.raises(workspace_tools.WorkspaceWriteError, match="could not be read"):
        write("tasks", {"tila": "done"}, "t-1")
    assert n.rows["tasks"]["t-1"] == TASK


def test_a_removed_row_stays_removed(crm):
    n = crm(rows={"tasks": {"t-1": {**TASK, "poistettu": "2026-12-05"}}})
    with pytest.raises(workspace_tools.WorkspaceWriteError, match="stays removed"):
        write("tasks", {"tila": "open"}, "t-1")
    assert n.rows["tasks"]["t-1"]["version"] == 3


def test_deals_are_not_written_as_rows(crm):
    n = crm()
    with pytest.raises(workspace_tools.WorkspaceWriteError, match="Sales Pipeline"):
        write("deals", {"otsikko": "x"}, "d-1")
    assert "Sales Pipeline" in tools("append_workspace_rows")(space="deals", rows_json='[{"body": {"id": "d-1"}}]')
    assert n.rows["deals"] == {}


def test_a_contact_gets_its_company_by_id_and_unknown_fields_a_place_of_their_own(crm):
    n = crm(rows={"companies": {"co-1": {"id": "co-1", "nimi": "Acme Oy", "domain": "acme.fi"}}})
    write("contacts", {"etunimi": "Kaisa", "email": "K@Acme.fi", "yritys_ref": "acme oy", "kieli": "fi"}, "c-1")
    write("contacts", {"etunimi": "Ossi", "yritys_ref": "Tuntematon Oy"}, "c-2")
    a, b = n.rows["contacts"]["c-1"], n.rows["contacts"]["c-2"]
    assert (a["yritys_ref"], a["email_norm"], a["nimi_nayttoon"]) == ("co-1", "k@acme.fi", "Kaisa")
    assert a["lisakentat"] == {"kieli": "fi"}
    assert "yritys_ref" not in b and b["lisakentat"] == {"yritys_teksti": "Tuntematon Oy"}


# ── reading ────────────────────────────────────────────────────────────────────────────────────
def test_the_index_leaves_the_old_copy_out_and_names_the_spaces_with_rows(crm):
    crm(rows={"tasks": {"t-1": dict(TASK)}}, records={"crm-task": {"t-0": {"id": "t-0"}}})
    out = tools("read_workspace")()
    assert "tasks (1)" in out.splitlines()[0]
    assert '"crm-task"' not in out and "t-0" not in out


def test_a_row_space_is_listed_with_long_texts_cut_and_ids_give_them_whole(crm):
    long = "alku " + "x" * 900
    crm(rows={"tasks": {"t-1": {**TASK, "kuvaus": long}, "t-2": {**TASK, "id": "t-2", "poistettu": "2026-12-02"}}})
    read = tools("read_workspace")
    out = read(space="tasks")
    assert "Soita Kallelle" in out and "alku" in out and long not in out and '"t-2"' not in out
    assert long in read(space="tasks", ids="t-1,nope") and '"missing": ["nope"]' in read(space="tasks", ids="t-1,nope")


def test_the_next_page_of_rows_is_named(crm):
    crm(rows={"tasks": {f"t-{i}": {**TASK, "id": f"t-{i}"} for i in range(3)}}, page=2)
    read = tools("read_workspace")
    assert "cursor=2" in read(space="tasks").splitlines()[0]
    assert '"t-2"' in read(space="tasks", cursor="2")


def test_asking_for_the_old_copy_names_the_new_one(crm):
    crm(records={"contact": {"c-1": {"id": "c-1", "etunimi": "Vanha"}}})
    read = tools("read_workspace")
    assert "'contacts'" in read(space="contact")
    out = read(ids="c-1")
    assert "Vanha" not in out and "space=contacts" in out


def test_find_looks_through_the_rows_and_not_the_old_copy(crm):
    rows = {f"c-{i}": {"id": f"c-{i}", "etunimi": "Kalle" if i == 4 else "Muu"} for i in range(5)}
    crm(rows={"contacts": rows}, records={"contact": {"c-old": {"id": "c-old", "etunimi": "Kalle"}}})
    out = tools("read_workspace")(find="kalle")
    assert out.startswith("1 record(s)") and '"c-4"' in out and '"id": "c-old"' not in out
    assert "5 contacts" in out and "contact (an old copy, now contacts)" in out


def test_find_says_which_rows_it_could_not_read(crm):
    n = crm(rows={"contacts": {"c-1": {"id": "c-1"}}})
    n.row_answers = False
    assert "contacts (its rows could not be read)" in tools("read_workspace")(find="kalle")


# ── cadence-followup ───────────────────────────────────────────────────────────────────────────
COLD = {"id": "c-1", "tila": "asiakas", "etunimi": "Kaisa", "luotu": "2026-01-01", "omistaja": ME}


def follow_up():
    return cadence_contract.process_cadence_followups(targets=[("o1", "ws-1")])


def test_follow_ups_come_from_the_rows_and_go_to_the_rows_once(crm):
    n = crm(rows={"contacts": {"c-1": COLD}}, records={"contact": {"c-old": {**COLD, "id": "c-old"}}})
    assert follow_up()["created"] == 1
    task = n.rows["tasks"]["cf-cold_contact-c-1"]
    assert (task["tila"], task["kontakti_ref"], task["version"]) == ("open", "c-1", 1)
    cadence_contract._PROCESSED.clear()
    assert follow_up()["created"] == 0


@pytest.mark.parametrize("left", [{"poistettu": "2026-12-05"}, {"tila": "done"}])
def test_a_follow_up_a_person_removed_or_closed_is_not_made_again(crm, left):
    tid = "cf-cold_contact-c-1"
    n = crm(rows={"contacts": {"c-1": COLD}, "tasks": {tid: {**TASK, "id": tid, "kontakti_ref": "c-1", **left}}})
    assert follow_up()["created"] == 0 and n.rows["tasks"][tid]["version"] == 3


def test_nothing_is_proposed_from_rows_that_were_not_all_read(crm):
    n = crm(rows={"contacts": {"c-1": COLD}})
    n.row_answers = False
    assert follow_up()["created"] == 0


def test_a_deal_row_reads_as_the_record_the_watch_logic_knows():
    body = {"id": "d-1", "arvo": {"minor": 1550, "currency": "EUR"}, "vaihe_nimi": "tarjous", "tila": "open"}
    rec = workspace_rows.as_record("crm.rows.deals", body)
    assert (rec["arvo"], rec["valuutta"], rec["vaihe"], rec["tila"]) == (15.5, "EUR", "tarjous", "open")


# ── kauppa-crm ─────────────────────────────────────────────────────────────────────────────────
SALE = {"saleId": "ord-1", "order": "ord-1", "product": "Solo", "tier": "solo", "amountEur": 15.2, "currency": "EUR",
        "paidAt": "2026-12-01T18:42:30.413Z",
        "buyer": {"name": "Jani Testaaja", "company": "Myrsky Oy", "email": "jani@example.fi"}}  # fmt: skip


def sales(*listed):
    env = {"KAUPPA_STORE_PAT": "p", "KAUPPA_CRM_FEED_TOKEN": "t"}
    return kauppa_crm.sync_store_sales(env=env, fetch=lambda *a: list(listed))


def test_a_sale_becomes_a_contact_row_and_a_deal_sales_pipeline_makes_once(crm):
    n = crm(records={"deal": {"kauppa-ord-1": {"id": "kauppa-ord-1"}}})  # in the old copy only: not there
    report = sales(SALE)
    assert report["deals"] == ["kauppa-ord-1"] and report["failed"] == []
    deal = n.imported[0]
    assert deal["arvo"] == {"minor": 1520, "currency": "EUR"}
    assert (deal["putki_ref"], deal["vaihe_ref"], deal["tila"]) == ("cadence", "voitettu", "won")
    assert deal["voitettu"] == SALE["paidAt"] and deal["yritys_teksti"] == "Myrsky Oy"
    assert not {"vaihe", "valuutta", "id"} & set(deal)
    contact = n.rows["contacts"][deal["kontakti_ref"]]
    assert contact["email_norm"] == "jani@example.fi" and contact["lisakentat"] == {"yritys_teksti": "Myrsky Oy"}
    assert sales(SALE)["skipped"] == {"already in CADENCE": 1} and len(n.imported) == 1


def test_a_deal_that_moved_with_the_crm_is_known_by_its_own_id(crm):
    n = crm(rows={"deals": {"kauppa-ord-1": {"id": "kauppa-ord-1", "poistettu": "2026-12-03"}}})
    assert sales(SALE)["skipped"] == {"already in CADENCE": 1} and n.imported == []


def test_a_refused_import_is_reported_in_its_own_words(crm):
    n = crm()
    n.deny_import = True
    report = sales(SALE)
    assert report["deals"] == [] and "ext:invoke" in kauppa_crm.describe(report)


def test_no_sale_is_written_when_the_live_deals_cannot_be_read(crm):
    n = crm()
    n.row_answers = False
    assert "nothing was written" in sales(SALE)["error"] and n.imported == []
