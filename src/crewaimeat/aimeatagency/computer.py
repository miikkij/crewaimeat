"""This computer's own connection to AIMEAT: the first thing the app makes, before any agent.

ONE APPROVAL, THEN AGENTS ARRIVE. Until 2.1.0 the app had no connection of its own: a computer came to
exist on the instance only as a side effect of the first agent's approval, every agent needed its own
code, and an agent made anywhere else (the web page, the person's AI) never reached this computer. Now
the person approves the COMPUTER once in the browser. From then on:

  - the instance lists it as one of their computers, online;
  - an agent approved for this computer, wherever it was proposed, is handed to this connector by the
    instance with a key of its own, with no code and no restart (the enrolment offer);
  - the app has someone to ask as: whether AIMEAT pays for the model, the agent list, costs, schedules.

WHAT HOLDS IT. An agent record named `agency-<computer>`, made by the connector's device authorization.
It runs nothing: it has no definition, and the spawner serves only agents whose run mode is `spawn`.
`agent:write` is on it because the node gives an approved agent to a holder that has that word
(aimeat-protocol services/agent/enrolment-offer.ts enrolTarget). The node also has an anchor, a holder
that is no agent at all (POST /v1/agents/v2/anchor), but only the person's own signed-in session may
make one, and this app never asks for a password; it could not read the model settings either.

ITS KEY LASTS 90 DAYS (the node's device token). `days_left()` says how many remain, and the health view
offers the same one-press approval before it runs out. The agents have keys of their own that do not end.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import socket
import time

from crewaimeat import agent_scopes
from crewaimeat.aimeatagency import connect, jobs, node, problems, procs, store

STEPS = ["address", "page", "approve", "service", "online", "model", "agents"]
APPROVE_WAIT_S = 30 * 60
ONLINE_WAIT_S = 180

# The tools a definition written in this app can use (forge_catalog's menu without the exchange, whose
# word lets an agent spend). An agent is proposed with what its tools need, and the node refuses a
# proposal wider than its proposer, so the computer's connection asks for the union once.
PROPOSED_TOOLS = ("web", "memory", "schedule", "delegate", "image", "app_build")
# What the app itself does with the connection, each word tied to the call:
#   agent:write     takes approved agents on (enrolTarget); stop/start, run mode of its own agents
#   agent:read      the agent list and the computers
#   ai:use          whether AIMEAT pays for the model, and writing definitions with that model
#   memory:*        a proposal is written with memory:write and read back with memory:read
#   task:write      an agent's schedule; workflow:read lists them
#   wallet:read     what the agents have cost
OWN_SCOPES = (
    "agent:write",
    "agent:read",
    "ai:use",
    "memory:read",
    "memory:write",
    "task:write",
    "workflow:read",
    "wallet:read",
)

_W = {
    "fi": {
        "no_answer": "{url} ei vastaa AIMEAT-palvelimena. Tarkista osoite.",
        "not_approved": "Hyväksyntä ei tullut valmiiksi: {why}",
        "timeout": "Hyväksyntää ei tullut puolessa tunnissa. Aloita uudelleen, kun ehdit hyväksyä sen selaimessa.",
        "offline": "Kone on hyväksytty, mutta yhteys ei avautunut. Paina Yritä uudelleen; Kunto-sivu näyttää syyn.",
    },
    "en": {
        "no_answer": "{url} does not answer as an AIMEAT server. Check the address.",
        "not_approved": "The approval did not finish: {why}",
        "timeout": "No approval came in half an hour. Start again when you can approve it in the browser.",
        "offline": "The computer is approved, but its connection did not open. Press Try again; the Health page shows why.",
    },
}


def words(lang: str) -> dict:
    return _W.get(lang, _W["en"])


def scopes() -> list[str]:
    need = agent_scopes.scope_list(agent_scopes.agent_needs(tools=PROPOSED_TOOLS, node_road=True))
    return agent_scopes.requested_scopes((*OWN_SCOPES, *need))


def default_name(host: str | None = None, tail: str | None = None) -> str:
    """`agency-<computer name>-<four characters>` in the node's own name rule (3-40, a-z0-9-, starts with a
    letter). The four are drawn once per installation: an instance keeps ONE key per name, so two computers
    of one name (or two installations on one) would take the connection from each other in turns."""
    slug = re.sub(r"[^a-z0-9]+", "-", (host or socket.gethostname() or "computer").lower()).strip("-")
    return f"agency-{slug or 'computer'}"[:35].strip("-") + "-" + (tail or secrets.token_hex(2))


def label() -> str:
    """The name the instance shows for this computer. The person can rename it there."""
    return f"{socket.gethostname() or 'computer'} (aimeat-agency)"


# ── reading it ──


def holder(url: str) -> str | None:
    """The name this computer connects as on that instance, once approved; None before."""
    inst = store.instance(url)
    c = (inst or {}).get("computer") or {}
    return c.get("name") if c.get("approved") else None


def holder_names() -> set[str]:
    return {(i.get("computer") or {}).get("name") for i in store.instances()} - {None}


def asker(agent: str) -> str:
    """Who asks the node about `agent`: this computer's connection when it is up, else the agent itself."""
    row = store.agent(agent)
    h = holder(row["instance"]) if row else None
    return h if h and h in node.served_agents() else agent


def install_id() -> str | None:
    from crewaimeat.spawner import install_id as _id

    return _id()


def row(url: str) -> dict | None:
    """This computer as the instance lists it: {name, online, agents, ...}, or None."""
    h, iid = holder(url), install_id()
    if not h or not iid:
        return None
    data = node.rest(h, "GET", "/v1/agents/v2/connectors")
    return next((c for c in (data or {}).get("connectors") or [] if c.get("id") == iid), None)


def days_left(name: str, owner: str) -> int | None:
    """Days until the connection's key ends, from the key itself; None when it holds none that ends."""
    f = connect._token_file(name, owner)
    if f is None:
        return None
    try:
        body = f.read_text(encoding="utf-8").strip().split(".")[1]
        exp = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))).get("exp")
        return int((float(exp) - time.time()) // 86400)
    except (OSError, IndexError, ValueError, TypeError):
        return None


# ── making it ──


def start(url: str, owner: str, *, lang: str = "fi", fresh: bool = False) -> jobs.Job:
    u = store.normalize_url(url)
    owner = (owner or "").strip()
    if not owner:
        raise store.StoreError(
            "kirjoita käyttäjänimesi tai sähköpostiosoitteesi" if lang == "fi" else "write your user name or e-mail"
        )
    return jobs.start("computer", u, list(STEPS), lambda job: _connect(job, u, owner, lang, fresh), lang=lang)


def _connect(job: jobs.Job, url: str, owner: str, lang: str, fresh: bool) -> dict:
    from crewaimeat.aimeatagency import modelkey, roster

    w = words(lang)
    with job.step("address"):
        h = node.health(url)
        if not h["ok"]:
            raise jobs.StepFailed(w["no_answer"].format(url=url))
        inst = store.add_instance(url, owner, node_id=h["node_id"])
        job.note(node=h["node_id"])
    name = (inst.get("computer") or {}).get("name")
    if not name:  # kept before the approval: a second try is the same connection, not one more
        name = default_name()
        store.update_instance(url, computer={"name": name, "approved": False})
    if fresh or not holder(url) or connect._token_file(name, inst["owner"]) is None:
        _approve(job, name, url, owner, w, fresh)
    else:  # approved earlier: a second try goes on from the connection
        job.skip("page")
        job.skip("approve")
    real_owner = connect.owner_of(name, url) or owner
    store.update_instance(url, owner=real_owner, computer={"name": name, "approved": True, "at": time.time()})
    with job.step("service"):
        procs.restart_serve()
    with job.step("online"):

        def _online():
            try:
                r = row(url)
            except (node.Refused, node.NoDaemon) as exc:
                job.note(waiting=problems.kind_of(exc))
                return None
            return r if r and r.get("online") else None

        r = job.until(_online, timeout=ONLINE_WAIT_S, every=1.5)
        if not r:
            raise jobs.StepFailed(w["offline"])
        job.note(name=r.get("name"))
    with job.step("model"):
        st = modelkey.status(url, fresh=True)
        job.note(source=st["source"], model=st["model"])
    with job.step("agents"):
        roster.adopt_old(url)
        procs.restart_spawner()
        rows = roster.sync(url)
        job.note(count=sum(1 for x in rows if x["here"]))
    return {"instance": url, "name": name}


def _asks(job: jobs.Job, name: str, w: dict, ready) -> dict:
    """The device flow's state once `ready(state)` holds. A flow that failed or that nobody answered ends the job."""
    end = time.monotonic() + APPROVE_WAIT_S
    while time.monotonic() < end:
        st = connect.state(name) or {}
        if st.get("status") == "failed":
            raise jobs.StepFailed(w["not_approved"].format(why=st.get("error") or "?"))
        if ready(st):
            return st
        job.wait(0.5)
    connect.stop(name)
    raise jobs.StepFailed(w["timeout"])


def _approve(job: jobs.Job, name: str, url: str, owner: str, w: dict, fresh: bool) -> None:
    with job.step("page"):  # a step of its own: it can take a minute, and nothing is asked of the person yet
        connect.start(name, url, owner, fresh=fresh, scopes=scopes(), mode="interactive")
        st = _asks(job, name, w, lambda s: s.get("code") or s.get("status") == "approved")
    with job.step("approve"):
        if st.get("code"):
            job.data.update(code=st["code"], url=st["verify_url"])
            connect.open_browser(st["verify_url"])
        _asks(job, name, w, lambda s: s.get("status") == "approved")
        job.data.clear()
