"""The two lists agency 2.0 keeps on this machine: the AIMEAT instances, and the agents that run HERE.

What an agent IS (its crew definition) is not stored here — it lives on the node. This only remembers
which instance an agent belongs to and that this machine runs it, which the node cannot know.

ONE NAME PER MACHINE. One connector home serves every instance, and the runtime is started with the
agent's BARE name (a GAII breaks the staged-definition lookup, spec §7 V0 finding 1). So an agent name
is unique across all instances here, and `add_agent` refuses a duplicate instead of letting two
instances' agents collide in the daemon.
"""

from __future__ import annotations

import re
import time
import unicodedata
from urllib.parse import urlparse

from crewaimeat.aimeatagency import paths

# The NODE's rule for a new agent (NAME_SHAPE, services/agent/proposals.ts): 3-40, starts with a letter.
_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,38}[a-z0-9]$")
# An agent that exists already may have an older, longer name; only a NEW one is held to the rule above.
_OLD_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
_FOLD = str.maketrans({"ø": "o", "ł": "l", "ß": "ss", "æ": "ae", "đ": "d"})


class StoreError(ValueError):
    """A refusal a person can act on — the message is shown as is."""


def normalize_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if u and "://" not in u:
        u = "https://" + u
    p = urlparse(u)
    if p.scheme not in ("http", "https") or not p.netloc:
        raise StoreError(f"not an address: {url!r}")
    return f"{p.scheme}://{p.netloc}"


def tidy_name(text: str) -> str:
    """What a person typed, as a name the instance takes: "Super Joker agent" -> "super-joker-agent".

    The page does the same while they type (`tidyName` in index.html; one test holds the two together), so
    a wrong name cannot be written in the first place."""
    s = unicodedata.normalize("NFKD", (text or "").lower().translate(_FOLD))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^a-z0-9]+", "-", s).lstrip("-0123456789")
    return s[:40].strip("-")


def check_agent_name(name: str) -> str:
    n = (name or "").strip()
    if not _NAME_RE.match(n):
        raise StoreError(
            "the name must be 3-40 characters: lowercase letters, digits and hyphens, starting with a letter"
        )
    return n


# ── instances ────────────────────────────────────────────────────────────────


def _instances_path():
    return paths.state_dir() / "instances.json"


def instances() -> list[dict]:
    return paths.read_json(_instances_path(), [])


def instance(url: str) -> dict | None:
    u = normalize_url(url)
    return next((i for i in instances() if i["url"] == u), None)


def add_instance(url: str, owner: str, *, node_id: str | None = None, label: str | None = None) -> dict:
    u = normalize_url(url)
    owner = (owner or "").strip()
    if not owner:
        raise StoreError("the AIMEAT user name is required")
    rows = [i for i in instances() if i["url"] != u]
    old = instance(u) or {}
    row = {
        **old,  # adding it again must not forget that this computer is connected there
        "url": u,
        "owner": old.get("owner") if old.get("computer") else owner,
        "node_id": node_id or old.get("node_id"),
        "label": label or old.get("label") or urlparse(u).netloc,
        "added": old.get("added") or time.time(),
    }
    rows.append(row)
    paths.write_json(_instances_path(), rows)
    return row


def update_instance(url: str, **fields) -> dict:
    u = normalize_url(url)
    rows = instances()
    for i in rows:
        if i["url"] == u:
            i.update(fields)
            paths.write_json(_instances_path(), rows)
            return i
    raise StoreError("add the instance first")


def remove_instance(url: str) -> None:
    u = normalize_url(url)
    if any(a["instance"] == u for a in agents()):
        raise StoreError("this instance still has agents on this machine — remove them first")
    paths.write_json(_instances_path(), [i for i in instances() if i["url"] != u])


# ── agents that run on this machine ─────────────────────────────────────────


def _agents_path():
    return paths.state_dir() / "agents.json"


def agents() -> list[dict]:
    return paths.read_json(_agents_path(), [])


def agent(name: str) -> dict | None:
    return next((a for a in agents() if a["name"] == name), None)


def known(name: str) -> str | None:
    """The name AS STORED in this app's own list, or None. Everything downstream — a subprocess
    argument, a file name — uses this value, never the string a request carried."""
    for a in agents():
        if a["name"] == name:
            return a["name"]
    return None


def add_agent(name: str, instance_url: str, *, description: str = "") -> dict:
    n = (name or "").strip()
    if not _OLD_NAME_RE.match(n):
        raise StoreError(f"not an agent name: {n[:60]!r}")
    inst = instance(instance_url)
    if inst is None:
        raise StoreError("add the instance first")
    existing = agent(n)
    if existing and existing["instance"] != inst["url"]:
        raise StoreError(f"'{n}' already runs here for {existing['instance']} — one name per machine, pick another")
    rows = [a for a in agents() if a["name"] != n]
    row = {
        "name": n,
        "instance": inst["url"],
        "owner": inst["owner"],
        "description": description,
        "added": (existing or {}).get("added") or time.time(),
        "connected": (existing or {}).get("connected", False),
        "autostart": (existing or {}).get("autostart", True),
    }
    rows.append(row)
    paths.write_json(_agents_path(), rows)
    return row


def update_agent(name: str, **fields) -> dict:
    rows = agents()
    for a in rows:
        if a["name"] == name:
            a.update(fields)
            paths.write_json(_agents_path(), rows)
            return a
    raise StoreError(f"no agent '{name}' on this machine")


def remove_agent(name: str) -> None:
    paths.write_json(_agents_path(), [a for a in agents() if a["name"] != name])
