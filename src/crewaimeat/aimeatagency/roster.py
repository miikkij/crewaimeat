"""The agents on this computer, as the instance says it: they arrive here, the app does not fetch them.

Once the computer is connected (computer.py), an agent approved for it anywhere is handed to its
connector by the instance. So the app's own list (`store.agents`) is a MIRROR: `sync` reads the owner's
roster as the computer's connection and writes down which of those agents this computer carries. The
pages, the logs and the subprocess arguments keep using the local list, which is what keeps a name from a
URL away from a command line.

A read that fails changes nothing: an unreadable roster is not an empty one.
"""

from __future__ import annotations

import time

from crewaimeat.agent_manifest import agent_route
from crewaimeat.aimeatagency import computer, node, store

SPAWN = "spawn"


def rows(url: str) -> list[dict]:
    """Every agent of the person on that instance, with `here` / `elsewhere`; the app's own connection left out."""
    h = computer.holder(url)
    if not h:
        return []
    got = (node.rest(h, "GET", "/v1/agents") or {}).get("agents") or []
    iid, carried = computer.install_id(), node.carried()
    out = []
    for r in got:
        name = r.get("name")
        if not name or name == h:
            continue
        placed = r.get("install_id")
        gaii = r.get("gaii") or name
        here = (placed == iid) if placed and iid else gaii in carried
        out.append({**r, "here": here, "elsewhere": bool(placed) and not here, "attached": gaii in carried})
    return out


def sync(url: str, got: list[dict] | None = None) -> list[dict]:
    """Bring the local list in line with the instance's. Returns the instance's rows."""
    got = rows(url) if got is None else got
    u = store.normalize_url(url)
    here = {r["name"]: r for r in got if r["here"]}
    known = {r["name"] for r in got}
    for name, r in here.items():
        lo = store.agent(name)
        if lo and lo["instance"] != u:
            continue  # one name per computer: the first instance keeps it, the page says so
        fields = {
            "connected": True,
            "autostart": not r.get("stopped"),
            "description": (lo or {}).get("description") or r.get("description") or "",
        }
        if lo is None:
            store.add_agent(name, u, description=fields["description"])
        elif all(lo.get(k) == v for k, v in fields.items()):
            continue
        store.update_agent(name, **fields)
    for lo in store.agents():
        if lo["instance"] != u or lo["name"] in here or not lo.get("connected"):
            continue
        # Deleted on the instance, or moved to another computer: it does not run here any more.
        if lo["name"] not in known or any(r["name"] == lo["name"] and r["elsewhere"] for r in got):
            store.remove_agent(lo["name"])
    return got


def adopt_old(url: str) -> list[str]:
    """Agents a 2.0 or 2.1 app connected one by one: say on the instance that this computer starts them
    when there is work (`run_mode: spawn`), which is what puts them on the one shared roster."""
    h, u = computer.holder(url), store.normalize_url(url)
    mine = {a["name"] for a in store.agents() if a["instance"] == u and a.get("connected")}
    if not h or not mine:
        return []
    moved = []
    for r in rows(url):
        if r["name"] in mine and r["here"] and (r.get("run_mode") or r.get("runMode")) != SPAWN:
            node.rest(h, "PATCH", agent_route(r["name"], "/run-mode"), {"run_mode": SPAWN})
            moved.append(r["name"])
    return moved


_LAST: dict[str, float] = {}


def sync_if_due(url: str, every: float = 5.0) -> None:
    if time.monotonic() - _LAST.get(url, -1e9) >= every:
        _LAST[url] = time.monotonic()
        sync(url)
