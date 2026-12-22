"""The whole of a workspace read, when the node answers it in parts.

THE NODE ANSWERS `aimeat_workspace_read` IN PAGES (aimeat-protocol 6a0784cad1, 2026-11-24): the read
without ids lists 50 entries per space, newest change first, and names what is left in `page.more`; the
read with ids stops at the size of one answer and names the rest in `not_opened`. Nothing here asked for
either, and a list that is cut looks exactly like a list that is short. Measured on production
2026-12-22, one CRM workspace: cadence-followup saw 50 of 266 contacts and none of the 21 published
tasks, and 8 of its 50 proposals were wrong.

No crewai import: record_wake reads through this too. `read(tool, payload)` is the caller's own node
call; one that raises on a refusal raises through here.
"""

from __future__ import annotations

import sys

TOOL = "aimeat_workspace_read"
PAGE = 150  # the most entries the node gives of one space in one answer
PASSES = 3  # times a space is read from the top before it is said not to be readable whole


def _by_newest(rows: dict[str, dict]) -> list[dict]:
    """The node's own order: newest change first, then id."""
    by_id = sorted(rows.values(), key=lambda r: str(r["id"]))
    return sorted(by_id, key=lambda r: str(r.get("updated") or ""), reverse=True)


def _whole_space(read, where: dict, name: str, first: list, more: dict) -> list[dict] | None:
    """Every index entry of one space, from its first page and what `page.more` said of it.

    A RECORD CHANGED BETWEEN TWO PAGES MOVES TO THE FIRST ONE, which is already read. `counts` is the
    space's total in the same answer, so a list shorter than it is known to miss something, and the
    space is read from the top again. None when a page does not come back, or the list stays short.
    """
    rows = {str(r["id"]): r for r in first if isinstance(r, dict) and r.get("id")}
    for _ in range(PASSES):
        total = None
        cursors: set[str] = set()
        while more:
            cursor = more.get("next_cursor")  # absent when the answer had no room for this space at all
            if cursor in cursors:
                break
            cursors.add(cursor)
            got = read(TOOL, {**where, "space": name, "limit": PAGE, **({"cursor": cursor} if cursor else {})})
            page = (got.get("index") or {}).get(name) if isinstance(got, dict) else None
            if not isinstance(page, list):
                return None
            rows.update({str(r["id"]): r for r in page if isinstance(r, dict) and r.get("id")})
            total = (got.get("counts") or {}).get(name)
            more = ((got.get("page") or {}).get("more") or {}).get(name) or {}
        if not more and (not isinstance(total, int) or len(rows) >= total):
            return _by_newest(rows)
        more = {"next_cursor": None}  # from the top
    return None


def whole_index(read, organism_id: str, ws: str, data: dict, spaces=None) -> dict | None:
    """`data`, the node's index answer, with every page of its spaces (or of `spaces`, by name) in it.

    None when one could not be read whole: half a list taken for the whole is how a caller writes again
    what it could not see. An answer that names nothing left is returned as it came.
    """
    page = data.get("page") if isinstance(data.get("page"), dict) else {}
    left = {n: m for n, m in (page.get("more") or {}).items() if spaces is None or n in spaces}
    if not left:
        return data
    index = dict(data.get("index") or {})
    for name, more in left.items():
        rows = _whole_space(read, {"organism_id": organism_id, "ws": ws}, name, index.get(name) or [], more or {})
        if rows is None:
            print(
                f"[workspace] the index of {name} in {ws} could not be read whole; the workspace is treated as not read",
                file=sys.stderr,
            )
            return None
        index[name] = rows
    still = {n: m for n, m in page["more"].items() if n not in left}
    return {**data, "index": index, "page": {**page, "more": still, "shown": {n: len(r) for n, r in index.items()}}}


def open_records(read, organism_id: str, ws: str, space: str, ids: list[str]) -> list[dict] | None:
    """The node's items for the records `ids` of one space, asked for again until none is `not_opened`.

    An id in neither `items` nor `not_opened` is a record the node does not have (any more). None when a
    read does not come back, or opens nothing of what it was asked for.
    """
    items: list[dict] = []
    left = list(ids)
    while left:
        got = read(TOOL, {"organism_id": organism_id, "ws": ws, "space": space, "ids": left})
        part = got.get("items") if isinstance(got, dict) else None
        if not isinstance(part, list):
            return None
        items += part
        rest = [str(i) for i in got.get("not_opened") or []]
        if len(rest) >= len(left):
            return None
        left = rest
    return items
