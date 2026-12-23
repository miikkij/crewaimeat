"""Rows of a workspace's ROW space, and the CRM whose records became rows.

A row space holds no records: `aimeat_workspace_read` counts its rows and refuses to open them, and
`aimeat_workspace_rows_read` gives them in pages. This module is the reading and the rules; the writing
is `workspace_tools.write_record`, which every caller uses for a record and a row alike.

THE CRM MOVED, AND ITS OLD RECORDS STAYED BEHIND. Sales Pipeline's migration (aimeat-apps, stride-engine
`migrate.cadence`) copies CADENCE's contacts, companies, deals, activities, tasks and notes into row
spaces under the same ids, and writes `migration: {done: true}` into the record `config` of
`crm.strideconfig`. From then on both apps read and write the rows, and the record spaces are an old copy
that nobody opens. The owner's CRM moved on 2026-11-26. Six agents went on with the old copy for four
weeks with no error anywhere: a partner search reported tasks nobody could see, and two paid sales never
reached the live deals (found 2026-12-23). Whether a CRM has moved is therefore read from the CRM
(`moved_spaces`), each time, and a CRM that has not moved keeps its records.

Everything here takes `read(tool, payload)`, the caller's own node call.
"""

from __future__ import annotations

import datetime

READ, ROWS = "aimeat_workspace_read", "aimeat_workspace_rows_read"
ROWS_PAGE = 500  # the node's own largest page
CONFIG = "crm.strideconfig"
DEALS = "crm.rows.deals"

# The namespace a CRM record had -> the row space its records moved to (stride-engine, StrideSpaces.LEGACY).
MOVED = {
    "crm.contacts": "crm.rows.contacts",
    "crm.companies": "crm.rows.companies",
    "crm.deals": DEALS,
    "crm.activities": "crm.rows.activities",
    "crm.tasks": "crm.rows.tasks",
    "crm.notes": "crm.rows.notes",
    "crm.notebodies": "crm.rows.notebodies",
    "crm.insights": "crm.rows.insights",
}
CRM_ROWS = frozenset(MOVED.values())
# A field that has another name in the row than it had in the record.
_RENAMED = {
    "crm.rows.activities": {"kesto": "kesto_min", "muistiinpano": "muistiinpano_sisainen"},
    "crm.rows.tasks": {"assignoitu": "omistaja"},
}


def object_types(index) -> list[dict]:
    """The spaces a workspace's manifest declares."""
    manifest = index.get("manifest") if isinstance(index, dict) else None
    return [k for k in (manifest or {}).get("objectTypes") or [] if isinstance(k, dict) and k.get("name")]


def is_rows(kind: dict) -> bool:
    return "rows" in (kind.get("backing"), kind.get("mode"))


def moved_spaces(read, organism_id: str, ws: str, index) -> dict[str, str] | None:
    """`{old record space: the row space it moved to}`, by name, for a CRM that has moved; `{}` for a CRM
    that has not and for every other workspace. None when the CRM's own word on it could not be read:
    guessing either way sends a caller to the wrong copy."""
    names = {k.get("namespace"): k["name"] for k in object_types(index)}
    moved = {names[old]: names[new] for old, new in MOVED.items() if old in names and new in names}
    if CONFIG not in names or not moved:
        return {}
    got = read(READ, {"organism_id": organism_id, "ws": ws, "space": names[CONFIG], "ids": ["config"]})
    items = got.get("items") if isinstance(got, dict) else None
    if not isinstance(items, list):
        return None
    for item in items:
        value = item.get("value") if isinstance(item, dict) else None
        if isinstance(value, dict) and (value.get("migration") or {}).get("done") is True:
            return moved
    return {}


def all_rows(read, organism_id: str, ws: str, space: str, most: int | None = None) -> tuple[list[dict], bool] | None:
    """`(the node's rows of one space, newest first, whether that is all of them)`. `most` ends the reading
    once that many are in hand. None when a page does not come back."""
    rows: list[dict] = []
    seen: set[str] = set()
    cursor = None
    while True:
        payload = {"organism_id": organism_id, "ws": ws, "space": space, "limit": ROWS_PAGE}
        got = read(ROWS, {**payload, "cursor": cursor} if cursor else payload)
        page = got.get("rows") if isinstance(got, dict) else None
        if not isinstance(page, list):
            return None
        rows += [r for r in page if isinstance(r, dict) and isinstance(r.get("body"), dict)]
        cursor = got.get("cursor")
        if not cursor or cursor in seen:
            return rows, not cursor
        seen.add(cursor)
        if most is not None and len(rows) >= most:
            return rows, False


def body_of(row: dict) -> dict:
    return {**row["body"], "id": row["body"].get("id") or row.get("rowId")}


def is_removed(body: dict) -> bool:
    """The CRM removes a row by dating it, so a removed one is still among the rows."""
    return bool(body.get("poistettu"))


def as_record(namespace: str, body: dict) -> dict:
    """A CRM row in the words its record had, for logic written for the records."""
    rec = {k: v for k, v in body.items() if k != "lisakentat"}
    for old, new in _RENAMED.get(namespace, {}).items():
        if new in rec:
            rec[old] = rec[new]
    if namespace == DEALS:
        money = body.get("arvo") if isinstance(body.get("arvo"), dict) else {}
        rec["arvo"] = money["minor"] / 100 if isinstance(money.get("minor"), (int, float)) else None
        rec["valuutta"] = money.get("currency") or "EUR"
        rec["vaihe"] = body.get("vaihe_nimi") or body.get("vaihe_ref")
    return rec


def _plain(text) -> str:
    return " ".join(str(text or "").lower().replace(".", "").replace(",", "").split())


def _domain(text) -> str:
    bare = str(text or "").strip().lower().removeprefix("https://").removeprefix("http://").removeprefix("www.")
    return bare.split("/")[0]


def company_id(companies: list[dict], text) -> str | None:
    """The id of the company that `text` names by its id, its name or its domain."""
    if not str(text or "").strip():
        return None
    for same in (
        lambda c: str(c.get("id")) == str(text).strip(),
        lambda c: _plain(c.get("nimi")) == _plain(text),
        lambda c: _domain(c.get("domain")) == _domain(text),
    ):
        hit = next((str(c["id"]) for c in companies if c.get("id") and same(c)), None)
        if hit:
            return hit
    return None


def merged_row(
    namespace: str,
    schema: dict | None,
    current: dict | None,
    fields: dict,
    row_id: str,
    writer: str,
    companies: list[dict] | None = None,
) -> dict:
    """The whole body to store: `fields` on top of the row as it stands (a field set to None goes).

    The node replaces a row whole and keeps no draft, so the merging is here. A CRM row also carries who
    wrote it, when, and a version one higher than before; a field its locked schema does not have goes
    into `lisakentat`; and a company is named by its id there, so a text that names no known company is
    kept as `lisakentat.yritys_teksti` (aimeat-apps, skill cadence-crm, section 1a).
    """
    fields = dict(fields)
    if namespace not in CRM_ROWS:
        return {k: v for k, v in {**(current or {}), **fields}.items() if v is not None}
    known = (schema or {}).get("properties") or {}
    for old, new in _RENAMED.get(namespace, {}).items():
        if old in fields and old not in known:
            fields.setdefault(new, fields.pop(old))
    given = fields.pop("lisakentat", None)
    extra = {**((current or {}).get("lisakentat") or {}), **(given if isinstance(given, dict) else {})}
    if fields.get("yritys_ref"):
        found = company_id(companies or [], fields["yritys_ref"])
        if found:
            fields["yritys_ref"] = found
            extra.pop("yritys_teksti", None)
        else:
            extra["yritys_teksti"] = str(fields.pop("yritys_ref"))
    for name in [k for k in fields if known and k not in known]:
        extra[name] = fields.pop(name)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    body = {**(current or {}), **fields}
    if namespace == "crm.rows.contacts":
        email = str(body.get("email") or "").strip().lower()
        body["email_norm"] = email or None
        if not body.get("nimi_nayttoon") or {"etunimi", "sukunimi"} & set(fields):
            name = " ".join(str(body[k]).strip() for k in ("etunimi", "sukunimi") if body.get(k))
            body["nimi_nayttoon"] = fields.get("nimi_nayttoon") or name or body.get("nimi_nayttoon")
    body["id"] = row_id
    body["lisakentat"] = {k: v for k, v in extra.items() if v is not None} or None
    body["luotu"] = body.get("luotu") or now
    if current is None:
        body["luonut"] = body.get("luonut") or writer
    body["version"] = int((current or {}).get("version") or 0) + 1
    body["paivitetty"], body["paivittanyt"] = now, writer
    return {k: v for k, v in body.items() if v is not None}


def happened_at(body: dict) -> str | None:
    """When a new CRM row's thing happened, for the order the rows are read in: `luotu`, when it is a time."""
    try:
        datetime.datetime.fromisoformat(str(body.get("luotu")).replace("Z", "+00:00"))
    except ValueError:
        return None
    return str(body["luotu"])
