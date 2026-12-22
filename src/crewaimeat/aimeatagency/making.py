"""Making an agent, as two jobs the page can follow.

  write  the person's words -> a definition (the model writes, code checks), and a plan in plain words
  make   the definition -> an agent: proposed to the instance as this computer's connection, approved by
         the person with one press on the instance's own page, handed to this computer by the instance

The proposal road (`POST /v1/agents/v2/agent-proposals`) is the one every other proposer uses, so an agent
made here is no different from one made on the web page or by the person's AI: it has its own key, its
definition is written at the approval, and it is woken for its first task. No code to type, no restart.
"""

from __future__ import annotations

import re
import time

from crewaimeat import agent_scopes
from crewaimeat.aimeatagency import author, computer, connect, jobs, node, problems, procs, roster, store, thinker

WRITE_STEPS = ["model", "write", "check"]
MAKE_STEPS = ["propose", "approve", "arrive", "ready"]
PROPOSALS = "/v1/agents/v2/agent-proposals"
APPROVE_WAIT_S = 60 * 60
ARRIVE_WAIT_S = 120

_W = {
    "fi": {
        "no_model": "Agentilla ei ole vielä mallia, jolla ajatella. Valitse se Malli-sivulla.",
        "not_connected": "Yhdistä ensin tämä kone AIMEATiin.",
        "declined": "Agenttia ei hyväksytty, joten sitä ei tehty.",
        "timeout": "Hyväksyntää ei tullut tunnissa. Ehdotus odottaa sinua AIMEATissa, ja agentti tulee tälle koneelle, kun hyväksyt sen.",
        "slow": "Agentti on hyväksytty, mutta ei ole vielä tullut tälle koneelle. Kunto-sivu näyttää yhteyden tilan.",
        "taken": "Sinulla on jo agentti nimeltä {name}. Valitse toinen nimi.",
        "waiting": "Sinua odottaa AIMEATissa jo liian monta ehdotettua agenttia. Hyväksy tai hylkää niitä ensin.",
    },
    "en": {
        "no_model": "The agent has no model to think with yet. Choose one on the Model page.",
        "not_connected": "Connect this computer to AIMEAT first.",
        "declined": "The agent was not approved, so it was not made.",
        "timeout": "No approval came in an hour. The proposal waits for you in AIMEAT, and the agent comes to this computer when you approve it.",
        "slow": "The agent is approved but has not reached this computer yet. The Health page shows the connection.",
        "taken": "You already have an agent called {name}. Choose another name.",
        "waiting": "Too many proposed agents already wait for you in AIMEAT. Approve or decline some first.",
    },
}


def words(lang: str) -> dict:
    return _W.get(lang, _W["en"])


# ── write ──

_ROLE_RE = re.compile(r'"role"\s*:\s*"((?:[^"\\]|\\.)+)"')


def write(name: str, description: str, *, url: str | None, lang: str, current: dict | None = None) -> jobs.Job:
    def _work(job: jobs.Job) -> dict:
        import threading

        # The checker loads crewai, which takes seconds: load it while the model writes.
        threading.Thread(target=_warm, name="warm-checker", daemon=True).start()
        from crewaimeat.aimeatagency import modelkey

        with job.step("model"):
            st = modelkey.status(url)
            if not st["source"]:
                raise jobs.StepFailed(words(lang)["no_model"])
            job.note(model=st["model"], source=st["source"])
        usual = thinker.usual_seconds(st["model"])

        def _call(prompt: str) -> str:
            def _seen(text: str, thinking: bool) -> None:
                job.check()
                job.note(thinking=thinking, people=_ROLE_RE.findall(text)[:12], letters=len(text))

            job.note(thinking=True, people=[], usual=usual, model=st["model"])
            return thinker.ask(prompt, url, _seen)["text"]

        with job.step("write"):
            res = author.author(
                name,
                description,
                lang=lang,
                current=current,
                call=_call,
                label=st["model"],
                on_attempt=lambda n: job.note(attempt=n),
            )
        with job.step("check"):
            if not res["ok"]:
                raise jobs.StepFailed(" ".join(res["errors"]))
        return {"name": name, "doc": res["doc"], "summary": author.summary(res["doc"], lang)}

    return jobs.start("write", name, list(WRITE_STEPS), _work, lang=lang)


def _warm() -> None:
    try:
        import crewaimeat.crew_def  # noqa: F401
    except Exception as exc:  # noqa: BLE001 — the check itself will say it
        print(f"[aimeatagency] checker not loaded yet: {exc!r}", flush=True)


# ── make ──


def tools_of(doc: dict) -> list[str]:
    out: list[str] = []
    for a in doc.get("agents") or []:
        for t in (a or {}).get("tools") or []:
            if isinstance(t, str) and t not in out:
                out.append(t)
    return out


def body_for(name: str, doc: dict, description: str, *, install_id: str | None) -> dict:
    """The proposal. `ai:use` is always asked for (`node_road`): the person can change who pays for the
    model on the Model page later, and an agent without the word could not follow them to AIMEAT's key."""
    need = agent_scopes.scope_list(agent_scopes.agent_needs(tools=tools_of(doc), node_road=True))
    purpose = " ".join((description or "").split()) or str(doc.get("description") or "")
    b = {
        "name": name,
        "purpose": purpose if len(purpose) >= 10 else f"{name}: {purpose}".ljust(10, "."),
        "scopes": need,
        "crew_def": dict(doc, agent_name=name),
        "mode": "task-runner",
        "run_mode": "spawn",
    }
    if install_id:
        b["connector"] = install_id
    return b


def make(name: str, doc: dict, description: str, *, url: str, lang: str) -> jobs.Job:
    w = words(lang)

    def _work(job: jobs.Job) -> dict:
        from crewaimeat.aimeatagency import modelkey

        h = computer.holder(url)
        if not h:
            raise jobs.StepFailed(w["not_connected"])
        with job.step("propose"):
            if not modelkey.status(url)["source"]:
                raise jobs.StepFailed(w["no_model"])
            body = body_for(name, doc, description, install_id=computer.install_id())
            try:
                got = node.rest(h, "POST", PROPOSALS, body, timeout=90)
            except node.Refused as exc:
                if exc.code == "NAME_TAKEN":
                    raise jobs.StepFailed(w["taken"].format(name=name)) from exc
                if exc.code == "TOO_MANY_WAITING_PROPOSALS":
                    raise jobs.StepFailed(w["waiting"]) from exc
                raise
            pid = got["proposal"]["id"]
        with job.step("approve"):
            job.data.update(url=got["approval_url"])
            connect.open_browser(got["approval_url"])

            def _settled():
                try:
                    ps = (node.rest(h, "GET", PROPOSALS) or {}).get("proposals") or []
                except (node.Refused, node.NoDaemon) as exc:
                    job.note(waiting=problems.kind_of(exc))
                    return None
                p = next((p for p in ps if p.get("id") == pid), None)
                return p if p and p.get("state") != "proposed" else None

            p = job.until(_settled, timeout=APPROVE_WAIT_S, every=2)
            job.data.clear()
            if p is None:
                raise jobs.StepFailed(w["timeout"])
            if p["state"] != "approved":
                raise jobs.StepFailed(w["declined"])
        with job.step("arrive"):

            def _here():
                try:
                    rows = roster.sync(url)
                except (node.Refused, node.NoDaemon):
                    return None
                return any(r["name"] == name and r["attached"] for r in rows)

            if not job.until(_here, timeout=ARRIVE_WAIT_S, every=1.5):
                raise jobs.StepFailed(w["slow"])
        with job.step("ready"):
            if store.agent(name):
                store.update_agent(name, description=description)
            procs.ensure_spawner()
            job.until(lambda: procs.on_duty(name), timeout=40, every=1)
        return {"name": name, "at": time.time()}

    return jobs.start("make", name, list(MAKE_STEPS), _work, lang=lang)
