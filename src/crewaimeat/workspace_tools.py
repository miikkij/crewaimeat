"""Workspace tools — READ the owner's organisms and workspaces, by name, from inside a crew.

Why this exists. Asked for "an agent that gathers the CRM's open deals every morning", the concierge of a
freshly bought place recommended CrewAI Studio and named HubSpot, Salesforce and Pipedrive (2026-10-02).
The person's own CRM, CADENCE, is a workspace in their organism, and nothing the concierge held could see
it. These tools are how a crew sees what the person keeps: the organisms they belong to, each one's
workspaces by name, and one workspace's index (its spaces and record titles) or the records themselves.

Two consumers, one implementation:
  - the concierge's `look_at_my_workspaces`, so a proposal names the person's own data;
  - the `workspace` tool id in crew_def's TOOL_REGISTRY, so the agent it proposes reads that data the same
    way. Without it a JSON-defined agent could read a workspace record only if handed its exact memory key,
    which the proposer would have to reconstruct -- a guess written into somebody else's agent.

Reading and writing are two tool ids, because they are two trust decisions. `workspace` only reads.
`workspace_write` (make_workspace_write_tools) also writes, and an agent gets it only when its definition
names it -- which is what the owner reads and approves. The Yrittajan peruspaketti CRM agent (aimeat-apps
bundles/BUNDLE-AGENTS.md) is the first one: it adds and updates contacts, deals and tasks in CADENCE.

A workspace holds two kinds of space, and the writing tool reaches both:
  - RECORD spaces (CADENCE's crm.contacts, crm.deals, crm.tasks): one record per id. The node writes a
    DRAFT and something has to PUBLISH it before an app shows it, and a write REPLACES the whole record.
    Both are traps for a model, so they are code here: `write_record` publishes in the same call, and an
    update is merged onto the record as it stands, so a model that sends only the changed field does not
    wipe the rest of the contact.
  - ROW spaces (crm.mail): appended, never published. The same row id again replaces that row, which is
    how a row is updated.

Access is the node's, and it is two different gates. LISTING an organism's workspaces is gated by
membership (routes/organisms/workspace-access.ts), and the connector merges the owner's own organisms in,
so a same-owner agent sees them. READING one -- its index or its records -- also needs the scope
`organism:read` (routes/organisms/workspace-read.ts). An agent without it lists CADENCE and reads nothing
in it, which is what the live test measured before the proposal learned to ask for the scope.
WRITING a record takes `memory:write` (the draft is a memory write) and `organism:write` (the publish,
routes/organisms/gates.ts); appending rows takes `organism:write` (routes/organisms/workspace-rows.ts).
WRITE_SCOPES names them for whoever proposes an agent with this tool. Nothing here checks them first: the
node does, and its refusal is handed to the model in its own words.
Everything goes through `_aimeat_call`, the connector's /local/call surface every crew uses.
"""

from __future__ import annotations

import json
import sys
import time
import uuid

from crewaimeat.agent_scopes import TOOL_NEEDS
from crewaimeat.aimeat_crew import _aimeat_call
from crewaimeat.contract_workspaces import _parallel
from crewaimeat.workspace_pages import PAGE, open_records, whole_index

# What the node asks of each tool id (see the module docstring for where each one is enforced).
# The words are agent_scopes.TOOL_NEEDS's rows "workspace" / "workspace_write" (the one table).
READ_SCOPES = TOOL_NEEDS["workspace"].scopes
WRITE_SCOPES = TOOL_NEEDS["workspace_write"].scopes

# The node's word that an organism's workspaces are not this agent's to list, which is an answer. Read by
# its code: the connector gives a refusal and a fault alike as HTTP 400 (measured 2026-12-22).
_NOT_MINE = frozenset({"ACCESS_DENIED", "FORBIDDEN", "NOT_FOUND"})

# How long one set of tools goes on using the list of workspaces it read (KnownWorkspaces).
KEEP_SECONDS = 600.0


class WorkspaceWriteError(RuntimeError):
    """A write the node did not accept, or could not be asked about. The message is the node's own."""


def _items(data, key: str) -> list[dict]:
    """The list under `key` in a tool's answer, or the answer itself when it already is the list."""
    got = data.get(key) if isinstance(data, dict) else data
    return [x for x in got if isinstance(x, dict)] if isinstance(got, list) else []


def _scan_workspaces(agent_name: str) -> tuple[list[dict], bool]:
    """(what `list_workspaces` answers, whether every list was answered).

    One read for the organisms, then one per organism, READ_CONCURRENCY at a time: the owner's 67 on
    aimeat.io took 9-10 s one after another (measured 2026-12-22). The order is the node's.
    A refusal is an answer: the agent is listed in an organism it is not an active member of, which is
    expected while scanning, so it is asked quietly and skipped. No answer, or an error of any other
    kind than _NOT_MINE, is not one, and the list is then not whole.
    """
    answer = _aimeat_call(agent_name, "aimeat_organism_list", {})
    orgs = [o for o in _items(answer or {}, "organisms") if o.get("id")]

    def ask(org: dict):
        return _aimeat_call(
            agent_name, "aimeat_workspace_list", {"organism_id": org["id"]}, quiet=True, return_error=True
        )

    whole, out = answer is not None, []
    for org, wl in zip(orgs, _parallel(ask, orgs)):
        if wl is None or (isinstance(wl, dict) and wl.get("ok") is False):
            err = (wl or {}).get("error")
            whole = whole and isinstance(err, dict) and err.get("code") in _NOT_MINE
            continue
        for w in _items(wl, "workspaces"):
            if w.get("id"):
                out.append(
                    {
                        "organism_id": org["id"],
                        "organism": org.get("name") or org["id"],
                        "ws": w["id"],
                        "name": w.get("name") or w["id"],
                    }
                )
    return out, whole


def list_workspaces(agent_name: str) -> list[dict]:
    """Every workspace this agent can see, as {organism_id, organism, ws, name}, read from the node now.

    One organism the agent cannot read does not hide the others (`_scan_workspaces`).
    """
    return _scan_workspaces(agent_name)[0]


class KnownWorkspaces:
    """The owner's workspaces as one set of tools last read them, so a run lists them once.

    Every call of read_workspace and of the two writing tools listed all of them again to turn a name
    into ids, 9-10 s before the read itself. What is kept is only that: names and ids. Whether the agent
    may read or write a workspace is the node's answer to each call, as before.

    `resolve_workspace` takes a kept list's word for one thing, a name or id that matches exactly one
    workspace. Everything else (no match, a part of a name, two of one name) is read again first, so a
    workspace made during the run is found. A list that is not whole is never kept: it could hide the
    second workspace of a name for the rest of the run. And none is kept past KEEP_SECONDS, because
    nothing here knows how long the tool lives.
    """

    def __init__(self, agent_name: str):
        self.agent_name = agent_name
        self._kept: tuple[list[dict], float] | None = None

    def read(self) -> tuple[list[dict], bool]:
        """(the list, whether it is whole) from the node now, kept when it is whole."""
        found, whole = _scan_workspaces(self.agent_name)
        self._kept = (found, time.monotonic()) if whole else None
        return found, whole

    def kept(self) -> list[dict] | None:
        if self._kept is None or time.monotonic() - self._kept[1] > KEEP_SECONDS:
            return None
        return self._kept[0]


def find_workspace(found: list[dict], name: str) -> dict | None:
    """The workspace whose name (or id) matches `name`, ignoring case; an exact match beats a partial one."""
    want = (name or "").strip().lower()
    if not want:
        return None
    exact = [w for w in found if want in (w["name"].lower(), w["ws"].lower())]
    if exact:
        return exact[0]
    partial = [w for w in found if want in w["name"].lower()]
    return partial[0] if len(partial) == 1 else None


def _named(found: list[dict], workspace: str, organism: str) -> tuple[list[dict], list[dict]]:
    """(the workspaces in `organism`, or all of them, and those of them called exactly `workspace`)."""
    org = (organism or "").strip().lower()
    if org:
        found = [w for w in found if org in (w["organism_id"].lower(), str(w["organism"]).lower())]
    want = (workspace or "").strip().lower()
    return found, [w for w in found if want and want in (w["name"].lower(), w["ws"].lower())]


def resolve_workspace(
    agent_name: str, workspace: str, organism: str = "", known: KnownWorkspaces | None = None
) -> tuple[dict | None, str]:
    """`(the workspace, "")`, or `(None, what to say instead)`, for a workspace NAMED by the model.

    THE MODEL NAMES; CODE LOOKS UP. The tools used to take raw organism and workspace ids, and a proposed
    agent with no ids in its prompt guessed them -- "default", "owner", "aimeat" -- instead of listing what
    its owner has (hosted place, 2026-10-02). Now the model says which workspace in words (its name or
    id, and the organism's name or id when two organisms have one of that name), the owner's real list is
    read here, and a miss answers with that list, so the next step is a choice from it rather than
    another guess.

    `known` is the caller's own KnownWorkspaces, for one that resolves names many times in a run.
    """
    known = known or KnownWorkspaces(agent_name)
    kept = known.kept()
    if kept is not None:
        _, exact = _named(kept, workspace, organism)
        if len(exact) == 1:
            return exact[0], ""
    everything, whole = known.read()
    found, exact = _named(everything, workspace, organism)
    if len(exact) > 1:
        return None, (
            f"More than one workspace is called '{workspace}'. Say which organism it is in.\n"
            + render_workspaces(exact)
        )
    hit = exact[0] if exact else find_workspace(found, workspace)
    if hit is not None:
        return hit, ""
    if not whole:
        return None, (
            f"I did not find a workspace '{workspace}', but the node did not answer for every organism, so it may "
            f"still be there. Try again. {render_workspaces(everything)}"
        )
    return None, f"There is no workspace '{workspace}' here. {render_workspaces(everything)}"


def workspace_index(agent_name: str, organism_id: str, ws: str):
    """The workspace's index: its spaces and, per space, each record's id and title. No bodies.

    None when the node answered nothing. The index is the node's own small form of a workspace however
    large it is (aimeat_workspace_read without ids): the newest 50 entries of each space. Give it to a
    model together with `what_is_left`, because a cut list looks exactly like a short one.
    """
    return _aimeat_call(agent_name, "aimeat_workspace_read", {"organism_id": organism_id, "ws": ws}, quiet=True)


def what_is_left(index) -> str:
    """`contact (50 of 266 shown), ...` for the spaces an index answer does not hold whole, else ""."""
    page = index.get("page") if isinstance(index, dict) else None
    more = page.get("more") if isinstance(page, dict) else None
    counts, shown = index.get("counts") or {}, (page or {}).get("shown") or {}
    return ", ".join(f"{name} ({shown.get(name, 0)} of {counts.get(name, '?')} shown)" for name in more or {})


def _leaves(value, path: str = ""):
    """Every plain value inside a record, with the name of the field that holds it."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield from _leaves(inner, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for inner in value:
            yield from _leaves(inner, path)
    elif value is not None:
        yield path or "text", str(value)


EXCERPT = 200  # characters of a long field shown around the word that was found; `ids` gives it whole


def _excerpt(text: str, words: list[str]) -> str:
    if len(text) <= EXCERPT:
        return text
    at = min(i for i in (text.casefold().find(w) for w in words) if i >= 0)
    start = max(0, at - EXCERPT // 2)
    end = start + EXCERPT
    return ("..." if start else "") + text[start:end] + ("..." if end < len(text) else "")


def _found_in(record_id: str, bodies: list, words: list[str]) -> dict[str, str] | None:
    """The fields of one record that hold the words, or None when some word is nowhere in it. Each word
    may be in a field of its own: CADENCE keeps a first name and a last name apart."""
    fields: dict[str, str] = {}
    missing = set(words)
    for name, text in [("id", record_id), *(leaf for body in bodies for leaf in _leaves(body))]:
        here = {w for w in words if w in text.casefold()}
        missing -= here
        if here:
            fields.setdefault(name, _excerpt(text, words))
    return None if missing else fields


def find_in_workspace(read, organism_id: str, ws: str, text: str, space: str = "") -> dict | None:
    """The records of a workspace (or of its one `space`) whose CONTENT holds every word of `text`.

    WHY THE CONTENT IS READ. The node's own search (`q`) looks at titles and ids, and CADENCE's contacts
    have no title but their id: `q: "Kalle"` found nothing in a workspace with several of them
    (production, 2026-12-22). So an agent told to look a person up before adding them could not, whatever
    page it read. Opening the 544 contacts and tasks there took 2.7 s, and none of it is model work.

    `{matches, records, searched, not_searched}`: `records` are the newest PAGE of the matches, each with
    the fields the words were found in. A refusal is returned as the node gave it. None when the
    workspace could not be read whole: "no match" is only said of records that were all looked at.
    """
    words = text.casefold().split()
    first = {"organism_id": organism_id, "ws": ws, **({"space": space, "limit": PAGE} if space else {})}
    data = read("aimeat_workspace_read", first)
    if isinstance(data, dict) and data.get("ok") is False:
        return data
    if not isinstance(data, dict) or not isinstance(data.get("index"), dict):
        return None
    kinds = [k for k in (data.get("manifest") or {}).get("objectTypes") or [] if isinstance(k, dict) and k.get("name")]
    if space:
        kinds = [k for k in kinds if space in (k["name"], k.get("namespace"))]
    rows = [k["name"] for k in kinds if "rows" in (k.get("backing"), k.get("mode"))]
    names = [k["name"] for k in kinds if k["name"] not in rows]
    data = whole_index(read, organism_id, ws, data, spaces=names)
    if data is None:
        return None
    records: list[dict] = []
    searched: dict[str, int] = {}
    for name in names:
        entries = {str(r["id"]): r for r in data["index"].get(name) or [] if isinstance(r, dict) and r.get("id")}
        searched[name] = len(entries)
        items = open_records(read, organism_id, ws, name, list(entries)) if entries else []
        if items is None:
            return None
        by_id = {str(i.get("id")): i for i in items if isinstance(i, dict)}
        for record_id, entry in entries.items():
            item = by_id.get(record_id)
            fields = _found_in(record_id, [item.get("value"), item.get("draft")], words) if item else None
            if fields is None:
                continue
            hit = {"space": name, "id": record_id, "updated": entry.get("updated"), "published": entry.get("published")}
            if entry.get("title") not in (None, "", record_id):
                hit["title"] = entry["title"]
            risk = item.get("content_risk")
            if risk and not (isinstance(risk, dict) and risk.get("marked") is False):
                hit["content_risk"] = risk  # the node's warning about this text; an unmarked record has none
            records.append({**hit, "found_in": fields})
    records.sort(key=lambda r: str(r["updated"] or ""), reverse=True)
    return {"matches": len(records), "records": records[:PAGE], "searched": searched, "not_searched": rows}


OBJECTS_BATCH = 50  # record ids opened per read


def read_workspace_objects(read, organism_id: str, ws: str, spaces=None):
    """One workspace as the contract modules read it: the node's index answer, with `objects` filled
    in as {space name: [the published records, each with its id]}.

    THE READ WITHOUT IDS ANSWERS TITLES ONLY (aimeat-protocol 6fc3ef4d5, 2026-10-06), and twenty-seven
    places here went on reading `objects` from it. They got nothing and no error: a contract agent saw
    no requests, and a check for "is it already there" never matched. Measured on production
    2026-10-13: postman sent the morning report twice in every run from 2026-10-10 on, because
    `morning_report_due` looked for today's record in a field that was gone. The values come with a
    second read by ids, so this is that second read, in one place.

    `read(tool, payload)` is the caller's own node call (its `_call`, or `_aimeat_call` bound to its
    agent). `spaces` limits which spaces are opened; every declared space still has a key, so "does
    the workspace declare it" reads as before. An answer that already carries `objects` (a connector
    older than the change) is returned as it came.

    NOT SEEN IS NOT THE SAME AS NOT THERE. When any read of the records does not come back, the
    answer is None, as for a workspace that could not be read at all: a caller that took half a list
    for the whole would write again what it could not see. The node answers in pages and cuts a long
    batch (crewaimeat.workspace_pages), so `index` and `objects` here hold every page of every space.
    """
    data = read("aimeat_workspace_read", {"organism_id": organism_id, "ws": ws})
    if not isinstance(data, dict) or not isinstance(data.get("manifest"), dict):
        return data
    if isinstance(data.get("objects"), dict):
        return data
    data = whole_index(read, organism_id, ws, data)
    if data is None:
        return None
    index = data.get("index") if isinstance(data.get("index"), dict) else {}
    objects: dict[str, list[dict]] = {}
    for kind in data["manifest"].get("objectTypes") or []:
        name = kind.get("name") if isinstance(kind, dict) else None
        if not name:
            continue
        objects[name] = []
        if (spaces is not None and name not in spaces) or "rows" in (kind.get("backing"), kind.get("mode")):
            continue
        ids = [
            str(r["id"]) for r in index.get(name) or [] if isinstance(r, dict) and r.get("id") and r.get("published")
        ]
        for start in range(0, len(ids), OBJECTS_BATCH):
            items = open_records(read, organism_id, ws, name, ids[start : start + OBJECTS_BATCH])
            if items is None:
                print(
                    f"[workspace] the records of {name} in {ws} could not be read "
                    f"({len(ids)} listed); the workspace is treated as not read",
                    file=sys.stderr,
                )
                return None
            for item in items:
                value = item.get("value") if isinstance(item, dict) else None
                if isinstance(value, dict) and item.get("published") and item.get("space") in (None, name):
                    objects[name].append({**value, "id": value.get("id") or item.get("id")})
    return {**data, "objects": objects}


def published_ids(data, space: str) -> set[str]:
    """The ids of the PUBLISHED records of one space, from an answer of `read_workspace_objects`. From
    the index when the answer has one (no record is opened for it), else from `objects`."""
    if not isinstance(data, dict):
        return set()
    index = data.get("index")
    if isinstance(index, dict):
        return {
            str(r["id"]) for r in index.get(space) or [] if isinstance(r, dict) and r.get("id") and r.get("published")
        }
    listed = (data.get("objects") or {}).get(space) or []
    return {str(r["id"]) for r in listed if isinstance(r, dict) and r.get("id")}


def render_workspaces(found: list[dict]) -> str:
    if not found:
        return "No organisms or workspaces are visible to me."
    lines = ["Organisms and workspaces I can see:"]
    for w in found:
        lines.append(f"- {w['name']} (workspace {w['ws']}) in organism {w['organism']} ({w['organism_id']})")
    return "\n".join(lines)


def make_workspace_tools(agent_name: str, known: KnownWorkspaces | None = None) -> list:
    """The crew_def `workspace` tool: list the owner's workspaces, read one's index, its records by id, or
    the records that hold some words.

    THE ANSWER SAYS WHEN IT IS NOT ALL OF IT. The node gives the newest 50 entries of a space
    (crewaimeat.workspace_pages), and this tool passed that on as "every record's id and title": in a
    CRM of 266 contacts an agent reading it saw 50 and had no way to the rest (found 2026-12-22). The
    line above the JSON names each cut space and the two ways on, `find` and `space` with `cursor`."""
    from crewai.tools import tool

    known = known or KnownWorkspaces(agent_name)

    def read(name: str, payload: dict):
        return _aimeat_call(agent_name, name, payload, quiet=True, return_error=True)

    @tool("list_workspaces")
    def list_workspaces_tool() -> str:
        """List the organisms and workspaces your owner keeps, by name. Call this FIRST when you do not
        know the workspace's exact name; never guess one."""
        return render_workspaces(known.read()[0])

    @tool("read_workspace")
    def read_workspace(
        workspace: str, ids: str = "", organism: str = "", find: str = "", space: str = "", cursor: str = ""
    ) -> str:
        """Read a workspace, named as list_workspaces shows it (e.g. "CADENCE"). Three ways:
        1. Only `workspace`: its index, which is its spaces and the id and title of the newest records in
        each. The first line says when a space has more records than are shown.
        2. `find`: the records whose content holds all these words, from every record there is, e.g.
        find="Virtanen". Use it to look up a person, a company or a topic, and before you add a record
        that may exist already. Give the shortest form of a word: "Virtanen", not "Virtasen".
        3. `ids` (comma-separated, from the index or from `find`): those records in full.
        `space` limits 1, 2 and 3 to one space of the workspace. `cursor` goes with `space` and gives the
        next page of its index. `organism` only when two organisms have a workspace of that name."""
        hit, why = resolve_workspace(agent_name, workspace, organism, known)
        if hit is None:
            return why
        where = {"organism_id": hit["organism_id"], "ws": hit["ws"]}
        wanted = [i.strip() for i in (ids or "").split(",") if i.strip()]
        space, cursor, find = (space or "").strip(), (cursor or "").strip(), (find or "").strip()
        if cursor and not space:
            return "`cursor` needs `space`: the space whose next page it is."
        if wanted:
            data = read("aimeat_workspace_read", {**where, "ids": wanted, **({"space": space} if space else {})})
        elif find:
            data = find_in_workspace(read, hit["organism_id"], hit["ws"], find, space)
        else:
            page = {"space": space, "limit": PAGE, **({"cursor": cursor} if cursor else {})} if space else {}
            data = read("aimeat_workspace_read", {**where, **page})
        if data is None:
            return (
                f"Could not read all of the workspace {hit['name']}, so this says nothing about what is in it."
                if find and not wanted
                else f"Could not read the workspace {hit['name']} (not readable for me, or it is empty)."
            )
        refused = _refused(data, f"read of the workspace {hit['name']}")
        if refused:
            return refused
        note = ""
        if wanted:
            unopened = [str(i) for i in data.get("not_opened") or []]
            if unopened:
                note = (
                    f"NOT ALL OPENED: the answer had no room for these. Read them next with ids={', '.join(unopened)}"
                )
        elif find:
            looked = ", ".join(f"{n} {name}" for name, n in data["searched"].items()) or "no records"
            note = f"{data['matches']} record(s) hold all of: {find}. Looked through every record ({looked})."
            if data["matches"] > len(data["records"]):
                note += f" The newest {len(data['records'])} are shown: add a word or name a `space` to see the others."
            if data["not_searched"]:
                note += f" Not looked through, because they hold rows: {', '.join(data['not_searched'])}."
        else:
            data = {k: v for k, v in data.items() if k != "hint"}  # the node's, for its own tool's arguments
            left = what_is_left(data)
            if left:
                note = (
                    f"NOT ALL OF IT: {left}. To look something up, call again with find=<words>. For the next "
                    "page of a space, call again with space=<its name> and cursor=<its next_cursor in page.more>."
                )
        return f"{note}\n{json.dumps(data, ensure_ascii=False)}" if note else json.dumps(data, ensure_ascii=False)

    return [list_workspaces_tool, read_workspace]


def _refused(answer, what: str) -> str | None:
    """The node's own words when `answer` is not a success, else None."""
    if answer is None:
        return f"The node did not answer the {what}; nothing is known to have been written."
    if isinstance(answer, dict) and answer.get("ok") is False:
        err = answer.get("error") or {}
        return f"The node refused the {what} ({err.get('code', 'refused')}): {err.get('message', '')}".rstrip(": ")
    return None


def _object_type(index, space: str) -> dict | None:
    """The manifest's object type named `space` (by its name or its namespace)."""
    manifest = index.get("manifest") if isinstance(index, dict) else None
    for ot in (manifest or {}).get("objectTypes") or []:
        if isinstance(ot, dict) and space in (ot.get("name"), ot.get("namespace")):
            return ot
    return None


def _current(agent_name: str, organism_id: str, ws: str, type_name: str, record_id: str) -> dict | None:
    """The record `record_id` as it stands: its draft when there is one (the newer copy), else its
    published value. None when the workspace has no such record in that space.

    READ BY ITS ID, NEVER OUT OF THE INDEX. The read without ids answers titles only. This looked for
    the record in that answer's `objects` and `drafts`, which the connector stopped sending with
    aimeat-protocol 6fc3ef4d5 (2026-10-06): from then on every update found nothing, called itself a
    create, and wrote ONLY the new fields over the record. Measured 2026-10-12 on a local node: a
    phone number added to a contact removed its name and its email.

    AN UPDATE THAT CANNOT SEE THE RECORD WRITES NOTHING. A refusal, no answer and an answer of
    another shape all raise: "not found" is only ever the node's own word (the id absent from
    `items`), because the write that follows a wrong "not found" replaces the record.
    """
    answer = _aimeat_call(
        agent_name,
        "aimeat_workspace_read",
        {"organism_id": organism_id, "ws": ws, "ids": [record_id]},
        return_error=True,
    )
    why = _refused(answer, f"read of {type_name} {record_id}")
    if why:
        raise WorkspaceWriteError(why)
    items = answer.get("items") if isinstance(answer, dict) else None
    if not isinstance(items, list):
        keys = ", ".join(sorted(answer)) if isinstance(answer, dict) else type(answer).__name__
        raise WorkspaceWriteError(
            f"The read of {type_name} {record_id} came back without `items` (it has: {keys}), so whether the "
            "record exists is not known. Nothing was written, because writing now could replace it."
        )
    for item in items:
        if not isinstance(item, dict) or str(item.get("id")) != record_id:
            continue
        if item.get("space") not in (None, type_name):
            continue  # the same id in another space is another record
        # The node's _version/_createdAt/_updatedAt are on the item, beside the record, not in it.
        body = item.get("draft") if isinstance(item.get("draft"), dict) else item.get("value")
        if isinstance(body, dict):
            return dict(body)
    return None


def write_record(agent_name: str, organism_id: str, ws: str, space: str, fields: dict, record_id: str = "") -> dict:
    """Create or update one record and publish it. Returns {id, space, namespace, created}.

    With `record_id` naming a record that exists, `fields` are merged onto it (a field set to None is
    removed); otherwise the record is created from `fields`, under `record_id` when one is given and under
    a new `<space>-<12 hex>` id when not -- the node makes no id for a record and refuses a write without
    one (measured on a local node: "A records write needs an id").
    Raises WorkspaceWriteError with the node's words when any step is refused.
    """
    if not isinstance(fields, dict) or not fields:
        raise WorkspaceWriteError("A record needs at least one field.")
    index = _aimeat_call(agent_name, "aimeat_workspace_read", {"organism_id": organism_id, "ws": ws}, return_error=True)
    why = _refused(index, f"read of workspace {ws}")
    if why:
        raise WorkspaceWriteError(why)
    ot = _object_type(index, space)
    if ot is None:
        types = (index.get("manifest") or {}).get("objectTypes") or []
        names = ", ".join(str(o.get("name")) for o in types if isinstance(o, dict))
        raise WorkspaceWriteError(f"Workspace {ws} has no space {space!r}. Its spaces: {names}.")
    if ot.get("backing") == "rows" or ot.get("mode") == "rows":
        raise WorkspaceWriteError(f"{space!r} is a row space; append to it with append_workspace_rows.")
    current = _current(agent_name, organism_id, ws, str(ot.get("name")), record_id) if record_id else None
    value = dict(current or {})
    value.update(fields)
    value = {k: v for k, v in value.items() if v is not None}
    record_id = record_id or f"{ot.get('name')}-{uuid.uuid4().hex[:12]}"
    payload = {"organism_id": organism_id, "ws": ws, "space": ot.get("name"), "id": record_id, "value": value}
    written = _aimeat_call(agent_name, "aimeat_workspace_write", payload, return_error=True)
    why = _refused(written, f"write to {space}")
    if why:
        raise WorkspaceWriteError(why)
    rid = str((written or {}).get("id") or record_id)
    published = _aimeat_call(
        agent_name,
        "aimeat_workspace_publish",
        {"organism_id": organism_id, "ws": ws, "namespace": ot.get("namespace"), "id": rid},
        return_error=True,
    )
    why = _refused(published, f"publish of {space} {rid}")
    if why:
        # The draft landed and the app does not show it. Saying only "refused" would hide that half.
        raise WorkspaceWriteError(f"{why} The draft of {rid} was written but is not published, so apps do not show it.")
    return {"id": rid, "space": ot.get("name"), "namespace": ot.get("namespace"), "created": current is None}


def append_rows(agent_name: str, organism_id: str, ws: str, space: str, rows: list[dict]) -> dict:
    """Append rows to a row space; a row carrying the `row_id` of an existing row replaces it.

    Each row is {"body": {...}} with an optional "row_id" and "occurred_at". Returns the node's answer
    ({written, row_ids, pruned}); raises WorkspaceWriteError with the node's words when refused.
    """
    clean = []
    for i, r in enumerate(rows or []):
        if not isinstance(r, dict) or not isinstance(r.get("body"), dict):
            raise WorkspaceWriteError(f"rows[{i}] needs a `body` object.")
        clean.append({k: r[k] for k in ("body", "row_id", "occurred_at") if r.get(k) is not None})
    if not clean:
        raise WorkspaceWriteError("No rows to append.")
    answer = _aimeat_call(
        agent_name,
        "aimeat_workspace_rows_append",
        {"organism_id": organism_id, "ws": ws, "space": space, "rows": clean},
        return_error=True,
    )
    why = _refused(answer, f"append to {space}")
    if why:
        raise WorkspaceWriteError(why)
    return answer


def _json_arg(raw, what: str):
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except ValueError as exc:
        raise WorkspaceWriteError(f"{what} is not valid JSON: {exc}") from exc


def make_workspace_write_tools(agent_name: str) -> list:
    """The crew_def `workspace_write` tool: the read tools, plus writing records and appending rows."""
    from crewai.tools import tool

    known = KnownWorkspaces(agent_name)

    @tool("write_workspace_record")
    def write_workspace_record(
        workspace: str, space: str, fields_json: str, record_id: str = "", organism: str = ""
    ) -> str:
        """Create or update ONE record in a workspace's record space, and publish it so apps show it.
        `workspace` is named as list_workspaces shows it (e.g. "CADENCE"); `organism` only when two
        organisms have one of that name. `space` is the space's name from its index ("contact", "deal").
        `fields_json` is a JSON object of the fields to set. To UPDATE, pass the record's `record_id` and
        only the fields that change: they are merged onto the record as it stands (a field set to null is
        removed). To CREATE, leave `record_id` empty (an id is made) or pass a new one. Look the record up first so you
        do not create a duplicate. The answer says whether it was created or updated."""
        hit, why = resolve_workspace(agent_name, workspace, organism, known)
        if hit is None:
            return f"NOT WRITTEN. {why}"
        try:
            fields = _json_arg(fields_json, "fields_json")
            done = write_record(agent_name, hit["organism_id"], hit["ws"], space, fields, record_id)
        except WorkspaceWriteError as exc:
            return f"NOT WRITTEN. {exc}"
        verb = "Created" if done["created"] else "Updated"
        return f"{verb} and published {done['space']} {done['id']} in workspace {hit['name']}."

    @tool("append_workspace_rows")
    def append_workspace_rows(workspace: str, space: str, rows_json: str, organism: str = "") -> str:
        """Append rows to a workspace's ROW space (e.g. mail messages). `rows_json` is a JSON list of
        {"body": {...}, "row_id": optional, "occurred_at": optional ISO time}. A row whose `row_id`
        already exists is replaced, which is how a row is updated."""
        hit, why = resolve_workspace(agent_name, workspace, organism, known)
        if hit is None:
            return f"NOT WRITTEN. {why}"
        try:
            rows = _json_arg(rows_json, "rows_json")
            done = append_rows(
                agent_name, hit["organism_id"], hit["ws"], space, rows if isinstance(rows, list) else [rows]
            )
        except WorkspaceWriteError as exc:
            return f"NOT WRITTEN. {exc}"
        return f"Wrote {done.get('written', 0)} row(s) to {space} in workspace {hit['name']}: {done.get('row_ids')}."

    return [*make_workspace_tools(agent_name, known), write_workspace_record, append_workspace_rows]
