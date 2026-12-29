"""agency 2.0's local server (127.0.0.1 only), behind the same per-launch token as 0.8.x.

The Tauri shell mints the token, passes it as AIMEAT_AGENCY_TOKEN and opens `/?boot=<token>`; every
`/api/*` call carries it as a bearer. Standalone: `python -m crewaimeat.aimeatagency` prints the boot URL.
"""

from __future__ import annotations

import html
import os
import secrets
import threading
import time
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from crewaimeat.agent_manifest import agent_route
from crewaimeat.aimeatagency import (
    app_update,
    applog,
    author,
    computer,
    connect,
    connector_update,
    costs,
    engine,
    health,
    jobs,
    link,
    making,
    migrate,
    modelkey,
    node,
    paths,
    problems,
    procs,
    roster,
    schedule,
    shell,
    store,
    thinker,
    trial,
    winstart,
)

TOKEN_ENV = "AIMEAT_AGENCY_TOKEN"
VERSION = "2.3.1"
_STATIC = Path(__file__).parent / "static"


# ── bodies ──────────────────────────────────────────────────────────────────


class KeyIn(BaseModel):
    key: str


class ComputerIn(BaseModel):
    url: str = "https://aimeat.io"
    owner: str = ""  # empty: the one this instance already has (signing in again)
    lang: str = "fi"
    fresh: bool = False  # True = approve again although the stored key still works


class ModelIn(BaseModel):
    source: str | None = None  # aimeat | computer
    model: str | None = None


class AuthorIn(BaseModel):
    name: str
    description: str
    instance: str | None = None
    lang: str = "fi"
    edit: bool = False  # True = change the agent's CURRENT definition (read from its instance)


class TrialIn(BaseModel):
    doc: dict
    prompt: str
    as_agent: str | None = None


class CreateIn(BaseModel):
    name: str
    instance: str
    description: str = ""
    doc: dict
    lang: str = "fi"


class RunHereIn(BaseModel):
    name: str
    instance: str


class PublishIn(BaseModel):
    doc: dict
    lang: str = "fi"


class UrlIn(BaseModel):
    url: str


class ScheduleIn(BaseModel):
    preset: str  # daily | weekdays | weekly | hourly
    time: str = "07:00"
    weekday: int = 1  # ISO: 1 = Monday … 7 = Sunday
    what: str
    timezone: str = "Europe/Helsinki"


class UpdateIn(BaseModel):
    now: bool = False  # True = also when something is being done


class EnabledIn(BaseModel):
    enabled: bool


class StartupIn(BaseModel):
    on: bool
    lang: str = "fi"


# ── helpers ─────────────────────────────────────────────────────────────────


def _bad(detail: str, code: int = 400) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


def _known(name: str) -> str:
    """The agent name AS STORED in the app's own list. A route never passes the URL's string on: this
    value is what reaches a subprocess argument (`aimeat connect --agent …`, `run_once …`) or a file
    name. Unknown -> 404, and nothing downstream runs."""
    n = store.known(name)
    if n is None:
        raise _bad(f"no agent '{name}' on this machine", 404)
    return n


def _asker(name: str) -> str:
    return computer.asker(name)


def _crew(name: str) -> dict:
    """The agent's definition on its instance: {doc, revision}; `doc` None when it has none yet."""
    data = node.rest(_asker(name), "GET", agent_route(name, "/crew")) or {}
    if "published" not in data:  # another shape is not "no definition": said, never guessed
        raise node.Refused(200, "DEFINITION_SHAPE", f"the answer names {', '.join(sorted(data)) or 'nothing'}")
    live = data["published"] or {}
    return {"doc": live.get("doc"), "revision": live.get("revision")}


def _after_approval(name: str, st: dict | None) -> None:
    """An agent approved with a code of its own: the daemon reloads its agent set, and the spawner serves it."""
    if not st or st.get("status") != "approved":
        return
    a = store.update_agent(name, connected=True, autostart=True)
    procs.restart_serve()
    if computer.holder(a["instance"]):
        roster.adopt_old(a["instance"])
    procs.restart_spawner()


def _autostart() -> None:
    """Bring this computer's connection and its agents up, and keep them up (link.py). Waits for nothing:
    whether there is a model to think with is each run's own question, and an agent on AIMEAT's model needs
    no key on this computer."""
    modelkey.apply("computer" if paths.get_env_key() and modelkey.settings().get("source") != "aimeat" else None)
    link.start()
    if not link.wanted():  # else the connection itself is starting, and this would only compete with it
        engine.warm_up()
    connector_update.run_in_background()
    app_update.run_in_background()


def _warm() -> None:
    """The checker and the tool catalogue load crewai (about 7 s): done while the person writes."""
    making._warm()


def _link() -> dict:
    """The lines under the page's header: where the connection stands, and a newer version of the app."""
    return {**link.public(), "update": app_update.newer(VERSION)}


def _agent_view(a: dict, served: dict) -> dict:
    st = connect.state(a["name"])
    return {
        **a,
        "running": bool(procs.running(a["name"])),
        "served": a["name"] in served,
        "transport": served.get(a["name"], {}).get("transport"),
        "registration": st,
    }


def _on_node(name: str, what: str) -> None:
    """Stop and start are the owner's setting on the instance: a stopped agent is given no work there, and
    every page of theirs says so. An agent this computer connected before it was connected itself has only
    this app's own list."""
    who = _asker(name)
    if who != name:
        node.rest(who, "POST", agent_route(name, f"/{what}"))


def _open_when_ready(name: str) -> None:
    """Open the approval page as soon as the connector has a code for it."""

    def _wait() -> None:
        end = time.monotonic() + 60
        while time.monotonic() < end:
            st = connect.state(name) or {}
            if st.get("code"):
                return connect.open_browser(st["verify_url"])
            if st.get("status") in ("approved", "failed"):
                return None
            time.sleep(0.5)
        return None

    threading.Thread(target=_wait, name=f"open-{name}", daemon=True).start()


def _close(code: int) -> dict:
    """Close the agents and the connection, then this process, with the number the shell reads."""
    link.stop()
    stopped = [a["name"] for a in store.agents() if procs.running(a["name"])]
    procs.stop_spawner()
    procs.stop_serve()
    procs.stop_children()

    def _exit() -> None:
        time.sleep(0.5)
        os._exit(code)

    threading.Thread(target=_exit, daemon=True).start()
    return {"stopped": stopped}


def _browser_page(title: str, text: str) -> str:
    return (
        "<!doctype html><meta charset=utf-8><title>aimeat-agency</title>"
        "<body style=\"font:17px/1.5 'Segoe UI',system-ui;max-width:34em;margin:18vh auto;padding:0 20px\">"
        f"<h1 style='font-size:22px'>{html.escape(title)}</h1><p>{html.escape(text)}</p>"
    )


def create_app(token: str | None = None) -> FastAPI:
    app = FastAPI(title="aimeat-agency 2.0", version=VERSION)
    app.state.token = token or os.environ.get(TOKEN_ENV) or secrets.token_urlsafe(32)

    def _check(authorization: str | None = Header(default=None)) -> None:
        got = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else ""
        if not (got and secrets.compare_digest(got, app.state.token)):
            raise HTTPException(status_code=401, detail="missing or invalid agency token")

    auth = [Depends(_check)]

    @app.get("/healthz")
    def healthz() -> dict:  # open: liveness only, no secrets — the shell polls it for readiness
        return {"ok": True, "version": VERSION}

    @app.get("/", response_class=HTMLResponse)
    def index(boot: str | None = Query(default=None)) -> str:
        if not (boot and secrets.compare_digest(boot.strip(), app.state.token)):
            raise _bad("open agency through the app window (or the ?boot= address printed at start)", 401)
        page = (_STATIC / "index.html").read_text(encoding="utf-8")
        return page.replace("__AGENCY_TOKEN__", app.state.token).replace("__AGENCY_VERSION__", VERSION)

    @app.get("/api/state", dependencies=auth)
    def state() -> dict:
        served = node.served_agents()
        return {
            "version": VERSION,
            "engine": engine.status(),
            "instances": [
                {**i, "connected": bool(computer.holder(i["url"])), "computer_name": computer.label()}
                for i in store.instances()
            ],
            "model": modelkey.status(),
            "jobs": jobs.running(),
            "link": _link(),
            "startup": winstart.status(),
            "agents": [_agent_view(a, served) for a in store.agents()],
            "migration": migrate.status(),
            "required_scopes": list(connect.REQUIRED_SCOPES),
        }

    # ── what is going on ──

    @app.get("/api/link", dependencies=auth)
    def link_get() -> dict:
        return _link()

    @app.post("/api/link", dependencies=auth)
    def link_now() -> dict:
        link.kick()
        return _link()

    @app.get("/api/jobs/{jid}", dependencies=auth)
    def job_get(jid: str) -> dict:
        j = jobs.get(jid)
        if j is None:
            raise _bad("no such job", 404)
        return j.public()

    @app.delete("/api/jobs/{jid}", dependencies=auth)
    def job_cancel(jid: str) -> dict:
        return {"cancelled": jobs.cancel(jid)}

    # ── this computer ──

    @app.post("/api/computer", dependencies=auth)
    def computer_connect(body: ComputerIn) -> dict:
        try:
            owner = body.owner.strip() or (store.instance(body.url) or {}).get("owner") or ""
            return computer.start(body.url, owner, lang=body.lang, fresh=body.fresh).public()
        except store.StoreError as exc:
            raise _bad(str(exc)) from exc

    # ── the model ──

    @app.get("/api/model", dependencies=auth)
    def model_get(fresh: bool = False) -> dict:
        return modelkey.status(fresh=fresh)

    @app.post("/api/model", dependencies=auth)
    def model_set(body: ModelIn) -> dict:
        modelkey.choose(body.source, body.model)
        return modelkey.status(fresh=True)

    @app.get("/api/models", dependencies=auth)
    def model_list(lang: str = "fi") -> dict:
        try:
            return {"models": [{**m, "usual": thinker.usual_seconds(m["id"])} for m in modelkey.models()]}
        except Exception as exc:  # noqa: BLE001 — OpenRouter's list did not come: said, never an empty list
            raise _bad(problems.say(exc, "models", lang, kind="unreachable"), 502) from exc

    @app.post("/api/key", dependencies=auth)
    def set_key(body: KeyIn) -> dict:
        key = body.key.strip()
        chk = health.openrouter(key)
        if not chk["ok"]:
            raise _bad(chk["detail"])
        try:
            modelkey.save_key(key)
        except Exception as exc:  # noqa: BLE001 — not saved: said, never written as plain text instead
            raise _bad(problems.say(exc, "key.save", kind="other"), 500) from exc
        return {**chk, "model": modelkey.status(fresh=True)}

    @app.post("/api/openrouter", dependencies=auth)
    def openrouter_start(request: Request) -> dict:
        """A key with one press: OpenRouter's own page makes it and sends the browser back here."""
        o = modelkey.oauth_start(request.url.port or 80)
        connect.open_browser(o["url"])
        return o

    @app.get("/oauth/openrouter", response_class=HTMLResponse)
    def openrouter_back(code: str = "", state: str = "") -> HTMLResponse:
        # Open, because the person's browser has no agency token: `state` is this app's own one-time secret,
        # and without it nothing is exchanged and nothing is saved.
        try:
            modelkey.save_key(modelkey.oauth_finish(code, state))
        except Exception as exc:  # noqa: BLE001 — the whole cause goes to the log, a sentence to the browser
            problems.note(exc, "openrouter.oauth")
            return HTMLResponse(
                _browser_page(
                    "Avainta ei saatu · No key",
                    "Palaa aimeat-agencyyn ja yritä uudelleen. · Go back to aimeat-agency and try again.",
                ),
                status_code=400,
            )
        return HTMLResponse(
            _browser_page(
                "Valmis · Done",
                "Avain on tallennettu tälle koneelle. Voit sulkea tämän välilehden. "
                "· The key is saved on this computer. You can close this tab.",
            )
        )

    # ── the connector ──

    @app.post("/api/connector/update", dependencies=auth)
    def connector_check(lang: str = "fi") -> dict:
        return connector_update.start(lang).public()

    @app.delete("/api/instances", dependencies=auth)
    def remove_instance(url: str) -> dict:
        try:
            store.remove_instance(url)
        except store.StoreError as exc:
            raise _bad(str(exc)) from exc
        return {"ok": True}

    # ── agents: the roster of every instance, marked with where each one runs ──

    @app.get("/api/agents", dependencies=auth)
    def agents(lang: str = "fi") -> dict:
        out = []
        for inst in store.instances():
            url, got, note, spend, cost_note = inst["url"], [], None, {}, None
            h = computer.holder(url)
            if h and not link.opening():  # while it opens, the page says so and nothing here is a fault
                try:
                    got = roster.sync(url)
                except (node.Refused, node.NoDaemon) as exc:
                    note = problems.say(exc, "agents.roster", lang)
                try:
                    spend = costs.by_agent(h)
                except (node.Refused, node.NoDaemon) as exc:
                    cost_note = problems.say(exc, "agents.costs", lang)
            rows = [
                {
                    "name": r["name"],
                    "title": r.get("display_name") or r["name"],
                    "here": r["here"],
                    "running_here": bool(r["here"] and procs.running(r["name"])),
                    "elsewhere": r["elsewhere"],
                    "last_seen": r.get("last_seen"),
                    "cost": spend.get(r["name"]),
                }
                for r in got
            ]
            seen = {r["name"] for r in rows}
            rows += [
                {
                    "name": a["name"],
                    "title": a["name"],
                    "here": True,
                    "running_here": bool(procs.running(a["name"])),
                    "elsewhere": False,
                    "pending": not a.get("connected"),
                }
                for a in store.agents()
                if a["instance"] == url and a["name"] not in seen
            ]
            out.append(
                {
                    "instance": {**inst, "connected": bool(h)},
                    "agents": sorted(rows, key=lambda x: (not x["here"], x["name"])),
                    "note": note,
                    "cost_note": cost_note,
                    "cost_days": costs.DAYS,
                }
            )
        return {"instances": out}

    @app.get("/api/agents/{name}", dependencies=auth)
    def agent_detail(name: str, lang: str = "fi") -> dict:
        name = _known(name)
        a = store.agent(name)
        if not a:
            raise _bad(f"no agent '{name}' on this machine", 404)
        view = _agent_view(a, node.served_agents())
        view["log"] = procs.tail(name, 12_000)
        if a.get("connected"):
            try:
                view["tasks"] = node.tasks(name)
                for t in view["tasks"][:3]:
                    if t.get("deliverableKey"):
                        t["output"] = node.deliverable_text(name, t["deliverableKey"])
            except (node.Refused, node.NoDaemon) as exc:
                view["tasks_error"] = problems.say(exc, "agent.tasks", lang)
            try:
                view["costs"] = costs.for_agent(name)
            except (node.Refused, node.NoDaemon) as exc:
                view["costs_error"] = problems.say(exc, "agent.costs", lang)
            try:
                view["runtime"] = node.runtime_report(name)
            except (node.Refused, node.NoDaemon) as exc:
                view["runtime_error"] = problems.say(exc, "agent.runtime", lang)
            try:
                got = _crew(name)
                if got["doc"]:
                    view["definition"] = {
                        "revision": got["revision"],
                        "summary": author.summary(got["doc"], lang),
                        "doc": got["doc"],
                    }
                else:
                    view["definition_missing"] = True
            except (node.Refused, node.NoDaemon) as exc:
                view["definition_error"] = problems.say(exc, "agent.definition", lang)
        return view

    @app.post("/api/warm", dependencies=auth)
    def warm() -> dict:
        threading.Thread(target=_warm, name="warm-checker", daemon=True).start()
        return {"ok": True}

    @app.post("/api/author", dependencies=auth)
    def author_route(body: AuthorIn) -> dict:
        """Starts the writing; the page follows `/api/jobs/<id>` and finds the plan in its `result`."""
        if len(body.description.split()) < 2:
            raise _bad("kuvaile tehtävä muutamalla sanalla" if body.lang == "fi" else "describe the job in a few words")
        current, url = None, body.instance
        if body.edit or store.known(body.name):
            name = _known(body.name)
            url = store.agent(name)["instance"]
            if body.edit:
                try:
                    current = _crew(name)["doc"]
                except (node.Refused, node.NoDaemon) as exc:
                    raise _bad(problems.say(exc, "author.current_definition", body.lang)) from exc
        else:
            try:
                name = store.check_agent_name(store.tidy_name(body.name))
            except store.StoreError as exc:
                raise _bad(str(exc)) from exc
        return making.write(name, body.description, url=url, lang=body.lang, current=current).public()

    @app.post("/api/trials", dependencies=auth)
    def trial_start(body: TrialIn) -> dict:
        if not body.prompt.strip():
            raise _bad("write what the agent should do in this trial")
        return {"id": trial.start(body.doc, body.prompt, as_agent=body.as_agent)}

    @app.get("/api/trials/{tid}", dependencies=auth)
    def trial_get(tid: str) -> dict:
        j = trial.get(tid)
        if j is None:
            raise _bad("no such trial", 404)
        return j

    @app.post("/api/agents", dependencies=auth)
    def create(body: CreateIn) -> dict:
        try:
            name = store.check_agent_name(store.tidy_name(body.name))
            inst = store.instance(body.instance)
        except store.StoreError as exc:
            raise _bad(str(exc)) from exc
        if inst is None:
            raise _bad("add the instance first")
        return making.make(name, body.doc, body.description, url=inst["url"], lang=body.lang).public()

    @app.post("/api/agents/run-here", dependencies=auth)
    def run_here(body: RunHereIn) -> dict:
        try:
            row = store.add_agent(body.name, body.instance)
        except store.StoreError as exc:
            raise _bad(str(exc)) from exc
        row = store.agent(_known(row["name"]))
        st = connect.start(row["name"], row["instance"], row["owner"], on_done=_after_approval)
        _open_when_ready(row["name"])
        return st

    @app.post("/api/agents/{name}/reconnect", dependencies=auth)
    def reconnect(name: str) -> dict:
        name = _known(name)
        a = store.agent(name)
        if not a:
            raise _bad(f"no agent '{name}' on this machine", 404)
        store.update_agent(name, connected=False)
        st = connect.start(name, a["instance"], a["owner"], on_done=_after_approval, fresh=True)
        _open_when_ready(name)
        return st

    @app.post("/api/agents/{name}/start", dependencies=auth)
    def start(name: str) -> dict:
        name = _known(name)
        a = store.agent(name)
        if not a or not a.get("connected"):
            raise _bad("connect the agent first")
        _on_node(name, "start")
        procs.ensure_serve()
        store.update_agent(name, autostart=True)
        # The instance holds back a stopped agent's work and hands it over at the start, so the service
        # that waits for it stays as it is: a restart here would drop another agent's check in flight.
        return procs.ensure_spawner() if computer.holder(a["instance"]) else procs.restart_spawner()

    @app.post("/api/agents/{name}/stop", dependencies=auth)
    def stop(name: str) -> dict:
        name = _known(name)
        a = store.agent(name)
        if not a:
            raise _bad(f"no agent '{name}' on this machine", 404)
        _on_node(name, "stop")
        store.update_agent(name, autostart=False)
        if not computer.holder(a["instance"]):
            procs.restart_spawner()
        return {"stopped": True}

    def _put_definition(name: str, body: PublishIn, how: str) -> dict:
        name = _known(name)
        a = store.agent(name)
        if not a or not a.get("connected"):
            raise _bad("connect the agent first")
        procs.ensure_spawner()  # it answers the instance's "can this run here" for this computer's agents
        try:
            got = node.rest(
                _asker(name),
                "POST",
                agent_route(name, f"/crew/{how}"),
                {"doc": dict(body.doc, agent_name=name)},
                timeout=90,
            )
        except (node.Refused, node.NoDaemon) as exc:
            raise _bad(problems.say(exc, f"agent.{how}", body.lang)) from exc
        return {"ok": True, "revision": (got or {}).get("revision")}

    @app.post("/api/agents/{name}/define", dependencies=auth)
    def define(name: str, body: PublishIn) -> dict:
        """The FIRST definition for an agent that has none. The instance refuses it when there is one."""
        return _put_definition(name, body, "seed")

    @app.post("/api/agents/{name}/publish", dependencies=auth)
    def publish(name: str, body: PublishIn) -> dict:
        """A change goes through the instance's publish route: the agent's own runtime checks it there, the
        instance numbers the revision, and the next run uses it."""
        return _put_definition(name, body, "publish")

    @app.delete("/api/agents/{name}", dependencies=auth)
    def remove(name: str) -> dict:
        """Stops it HERE and forgets it on this machine. The agent and its definition stay on the instance."""
        name = _known(name)
        a = store.agent(name)
        if not a:
            raise _bad(f"no agent '{name}' on this machine", 404)
        if a.get("connected") and computer.holder(a["instance"]):
            raise _bad("the instance places this agent on this computer: stop it here, or delete or move it in AIMEAT")
        store.remove_agent(name)
        procs.restart_spawner()
        return {"ok": True}

    # ── schedules: the node's clock, the agent's own agent_task records ──

    def _connected(name: str) -> dict:
        a = store.agent(name)
        if not a or not a.get("connected"):
            raise _bad("connect the agent first")
        return a

    def _node_error(exc: Exception) -> HTTPException:
        if isinstance(exc, node.Refused) and exc.code in ("SCOPE_DENIED", "INSUFFICIENT_SCOPE", "ACCESS_DENIED"):
            need = ", ".join(connect.REQUIRED_SCOPES)
            return _bad(
                f"the agent was approved without the permissions schedules need ({need}) — reconnect it. "
                + problems.say(exc, "schedules", "en")
            )
        return _bad(problems.say(exc, "schedules", "en"), 502)

    @app.get("/api/agents/{name}/schedules", dependencies=auth)
    def schedules(name: str, lang: str = "fi") -> dict:
        name = _known(name)
        _connected(name)
        try:
            return {"schedules": schedule.list_for(name, lang)}
        except (node.Refused, node.NoDaemon) as exc:
            raise _node_error(exc) from exc

    @app.post("/api/agents/{name}/schedules", dependencies=auth)
    def schedule_create(name: str, body: ScheduleIn) -> dict:
        name = _known(name)
        _connected(name)
        try:
            return {
                "ok": True,
                "schedule": schedule.create(
                    name,
                    preset=body.preset,
                    time=body.time,
                    weekday=body.weekday,
                    what=body.what,
                    timezone=body.timezone,
                ),
            }
        except schedule.ScheduleError as exc:
            raise _bad(str(exc)) from exc
        except (node.Refused, node.NoDaemon) as exc:
            raise _node_error(exc) from exc

    @app.patch("/api/agents/{name}/schedules/{sid}", dependencies=auth)
    def schedule_enable(name: str, sid: str, body: EnabledIn) -> dict:
        name = _known(name)
        _connected(name)
        try:
            return {"ok": True, "result": schedule.set_enabled(name, sid, body.enabled)}
        except (node.Refused, node.NoDaemon) as exc:
            raise _node_error(exc) from exc

    @app.delete("/api/agents/{name}/schedules/{sid}", dependencies=auth)
    def schedule_delete(name: str, sid: str) -> dict:
        name = _known(name)
        _connected(name)
        try:
            return {"ok": True, "result": schedule.delete(name, sid)}
        except (node.Refused, node.NoDaemon) as exc:
            raise _node_error(exc) from exc

    @app.get("/api/health", dependencies=auth)
    def health_route(lang: str = "fi") -> dict:
        return {"rows": health.check(lang)}

    @app.post("/api/serve", dependencies=auth)
    def serve() -> dict:
        """The Health page's button: end the connection program, and the watcher opens it again."""
        procs.stop_serve()
        return link.kick()

    @app.get("/api/problems/{ref}", dependencies=auth)
    def problem(ref: str) -> dict:
        """The whole cause behind a `[ref:…]` the UI showed — read back from the problems log."""
        row = problems.detail(ref)
        if row is None:
            raise _bad("no such reference", 404)
        return row

    @app.get("/api/migration", dependencies=auth)
    def migration() -> dict:
        return migrate.status()

    @app.post("/api/migration/ack", dependencies=auth)
    def migration_ack() -> dict:
        return migrate.acknowledge()

    @app.post("/api/open", dependencies=auth)
    def open_url(body: UrlIn) -> dict:
        if not body.url.startswith(("http://", "https://")):
            raise _bad("only http(s) addresses")
        connect.open_browser(body.url)
        return {"ok": True}

    # ── the app itself: its log, and whether it starts with the computer ──

    @app.get("/api/log", dependencies=auth)
    def app_log() -> dict:
        return {"path": str(applog.path()), "text": applog.tail()}

    @app.post("/api/startup", dependencies=auth)
    def startup(body: StartupIn) -> dict:
        if not winstart.available():
            raise _bad("only the installed app can start with the computer", 409)
        try:
            return winstart.choose(body.on, VERSION)
        except OSError as exc:
            raise _bad(problems.say(exc, "startup.entry", body.lang, kind="other"), 500) from exc

    @app.post("/api/shutdown", dependencies=auth)
    def shutdown() -> dict:
        return _close(0)

    @app.post("/api/update", dependencies=auth)
    def update(body: UpdateIn) -> dict:
        """Close everything here; the shell then opens the app again and updates it. Work that is under way
        would be cut, so the first answer says so and nothing has been closed yet."""
        if not app_update.newer(VERSION):
            raise _bad("there is no newer version to update to", 409)
        if not body.now and (connector_update.busy() or jobs.running()):
            return {"busy": True}
        return {"busy": False, **_close(app_update.EXIT_UPDATE)}

    return app


def _set_old_crews_aside() -> None:
    """0.8.x wrote its agents as files into `crews/`, and a crew file on the computer wins over a definition
    in AIMEAT: an agent made again under its old name would have run its old file. They move to
    `crews-from-0.8`, unread and unchanged. Only in the installed app: a developer's checkout has crews of
    its own there."""
    if os.environ.get("AIMEAT_AGENCY") != "1":
        return
    old, aside = paths.data_dir() / "crews", paths.data_dir() / "crews-from-0.8"
    if old.is_dir() and not aside.exists():
        old.rename(aside)


def _watch_shell() -> None:
    """When the program with the window is gone, close everything here as Shut down does. Without this a
    crash of the window would leave the agents at work with nothing on the screen to stop them from."""
    pid = os.environ.get(shell.PID_ENV, "")
    if pid.isdigit():
        shell.watch(int(pid), lambda: _close(0))


def _start_with_computer() -> None:
    """A failure is written down and the app starts: the switch then shows what Windows has."""
    try:
        winstart.at_start(VERSION)
    except OSError as exc:
        problems.note(exc, "startup.entry")


def _seal_old_key() -> None:
    """The key an older version left readable in `.env`. A failure is written down and the app starts: the
    key still works from where it is, and the next start tries again."""
    try:
        paths.seal_plain_key()
    except Exception as exc:  # noqa: BLE001 — see above
        problems.note(exc, "key.seal")


def main() -> None:
    import uvicorn

    from_shell = bool(os.environ.get(TOKEN_ENV))
    if from_shell:  # a dev run in a terminal keeps its lines in the terminal
        applog.take_over()
    _watch_shell()
    _seal_old_key()
    engine.quiet_env()  # FIRST: before anything can import crewai (it would load a stray .env)
    engine.apply_to_process()
    _set_old_crews_aside()
    _start_with_computer()
    token = os.environ.get(TOKEN_ENV) or secrets.token_urlsafe(32)
    host = "127.0.0.1"
    port = int(os.environ.get("AIMEAT_AGENCY_PORT", "8753"))
    print(f"[aimeat-agency {VERSION}] http://{host}:{port}" + ("" if from_shell else f"/?boot={token}"), flush=True)
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        threading.Thread(target=_autostart, name="autostart", daemon=True).start()
    uvicorn.run(create_app(token), host=host, port=port, log_level="warning")
