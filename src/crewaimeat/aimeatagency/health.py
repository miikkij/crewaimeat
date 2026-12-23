"""The health view: is everything this machine needs in order, and if not, what fixes it.

Every row is {id, level: ok|warn|error, title, detail, fix?}. `fix` names an action the UI offers as a
button (`computer:<url>`, `model`, `connector`, `serve`, `start:<agent>`, `reconnect:<agent>`, `open:<url>`). A check that could not be
made is a row saying so — never a silently missing row, and never a green one. Rows are written in the
person's language (fi/en); raw node errors are appended as they came, so nothing is paraphrased away.
"""

from __future__ import annotations

from typing import Any

import requests

from crewaimeat.aimeatagency import (
    computer,
    connect,
    connector_update,
    engine,
    link,
    modelkey,
    node,
    paths,
    problems,
    procs,
    roster,
    store,
)
from crewaimeat.connector_version import older

RENEW_DAYS = 14  # the computer's key ends after 90 days; from here on the page offers the approval
OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"

_M = {
    "fi": {
        "engine": "Agenttimoottori",
        "engine_ok": "versio {v}, uusin",
        "engine_unknown": "versio {v}; uusinta ei ole vielä tarkistettu",
        "engine_old": "versio {v}; uusin on {n}. Se päivittyy itse, kun agenteilla ei ole työtä kesken.",
        "engine_dev": "tämän koneen oma asennus (kehitysajo)",
        "engine_missing": "puuttuu: node={node} liitin={conn}",
        "model": "Malli",
        "model_ai": "AIMEAT ajaa mallin {m}",
        "model_wait": "AIMEAT ajaa mallin; sen nimi näkyy, kun yhteys on auki",
        "opening": "yhteyttä avataan",
        "waits": "odottaa yhteyttä",
        "model_none": "agenteilla ei ole vielä mallia, jolla ajatella",
        "pc_off": "tämä kone ei ole vielä yhdistetty",
        "pc_ok": "tämä kone on yhdistetty nimellä {n}",
        "pc_down": "tämän koneen yhteys on poikki",
        "pc_days": "tämän koneen kirjautuminen päättyy {d} päivän päästä",
        "or": "OpenRouter-avain",
        "or_used": "käytetty ${u:.2f}",
        "or_left": ", jäljellä ${r:.2f}",
        "no_key": "avainta ei ole tallennettu",
        "or_refused": "OpenRouter hylkäsi avaimen (peruttu tai kirjoitusvirhe)",
        "or_http": "OpenRouter vastasi HTTP {s}",
        "serve_down": "yhteys ei ole auki, joten agentit eivät saa töitä",
        "inst_down": "ei vastaa: {d}",
        "inst_direct": "tavoitettavissa, mutta ilman suoraa yhteyttä: agentit huomaavat uuden työn noin 30 sekunnin "
        "viiveellä (palvelimella AIMEAT_CONNECT_TUNNEL_ENABLED on pois päältä)",
        "waiting": "odottaa hyväksyntää — koodi {c}",
        "not_connected": "ei vielä liitetty palvelimeensa",
        "not_served": "agentti ei ole tämän koneen yhteydessä mukana",
        "mode": "tila on '{m}': jokainen tehtävä odottaa, kunnes painat palvelimella Aloita",
        "stopped": "ei käynnissä tällä koneella",
        "no_def": "ei käynnissä: agentilla ei ole vielä määritelmää — kuvaile se agentin sivulla",
        "refused_def": "ei käynnissä: palvelin esti agenttia lukemasta omaa määritelmäänsä — liitä uudelleen ja valitse memory:read hyväksyntäsivulla",
        "ok": "käynnissä",
    },
    "en": {
        "engine": "Agent engine",
        "engine_ok": "version {v}, the newest",
        "engine_unknown": "version {v}; the newest has not been looked up yet",
        "engine_old": "version {v}; the newest is {n}. It updates by itself when no agent is working.",
        "engine_dev": "this computer's own install (dev run)",
        "engine_missing": "missing: node={node} connector={conn}",
        "model": "Model",
        "model_ai": "AIMEAT runs the model {m}",
        "model_wait": "AIMEAT runs the model; its name shows once the connection is open",
        "opening": "the connection is being opened",
        "waits": "waiting for the connection",
        "model_none": "the agents have no model to think with yet",
        "pc_off": "this computer is not connected yet",
        "pc_ok": "this computer is connected as {n}",
        "pc_down": "this computer's connection is down",
        "pc_days": "this computer's sign-in ends in {d} days",
        "or": "OpenRouter key",
        "or_used": "used ${u:.2f}",
        "or_left": ", ${r:.2f} left",
        "no_key": "no key saved",
        "or_refused": "OpenRouter refused the key (revoked or mistyped)",
        "or_http": "OpenRouter answered HTTP {s}",
        "serve_down": "the connection is not open, so the agents get no work",
        "inst_down": "does not answer: {d}",
        "inst_direct": "reachable, but without the live connection: agents notice new work within ~30 s instead of "
        "at once (the instance has AIMEAT_CONNECT_TUNNEL_ENABLED off)",
        "waiting": "waiting for approval — code {c}",
        "not_connected": "not connected to its instance yet",
        "not_served": "the agent is not part of this computer's connection",
        "mode": "mode is '{m}': each task waits until you press Start on the instance",
        "stopped": "not running on this machine",
        "no_def": "not running: the agent has no definition yet — describe it on its page",
        "refused_def": "not running: the instance refused the agent its own definition — reconnect and tick memory:read on the approval page",
        "ok": "running",
    },
}


def _row(id_: str, level: str, title: str, detail: str = "", fix: str | None = None) -> dict:
    return {"id": id_, "level": level, "title": title, "detail": detail, "fix": fix}


def openrouter(key: str | None = None, *, timeout: float = 10, lang: str = "en") -> dict:
    """{ok, detail, usage, limit_remaining} for the saved (or given) key — OpenRouter's own answer."""
    m = _M.get(lang, _M["en"])
    key = key if key is not None else paths.get_env_key()
    if not key:
        return {"ok": False, "detail": m["no_key"]}
    try:
        r = requests.get(OPENROUTER_KEY_URL, headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
    except requests.RequestException as exc:
        return {"ok": False, "detail": problems.say(exc, "health.openrouter", lang, kind="unreachable")}
    if r.status_code in (401, 403):
        return {"ok": False, "detail": m["or_refused"]}
    if r.status_code != 200:
        return {"ok": False, "detail": m["or_http"].format(s=r.status_code)}
    d: dict[str, Any] = (r.json() or {}).get("data") or {}
    return {
        "ok": True,
        "detail": d.get("label") or "",
        "usage": d.get("usage"),
        "limit": d.get("limit"),
        "limit_remaining": d.get("limit_remaining"),
    }


def _engine_row(m: dict) -> dict:
    eng = engine.status()
    v, latest = eng["connector_version"] or "?", connector_update.latest_known()
    if not eng["ok"]:
        return _row("engine", "error", m["engine"], m["engine_missing"].format(node=eng["node"], conn=eng["connector"]))
    if not eng["bundled"]:
        return _row("engine", "warn", m["engine"], m["engine_dev"])
    if latest is None:
        return _row("engine", "ok", m["engine"], m["engine_unknown"].format(v=v), "connector")
    if older(v, latest):
        return _row("engine", "warn", m["engine"], m["engine_old"].format(v=v, n=latest), "connector")
    return _row("engine", "ok", m["engine"], m["engine_ok"].format(v=v))


def _model_row(m: dict, lang: str, model_fn, openrouter_fn) -> dict:
    st = model_fn()
    if st["source"] is None:
        return _row("model", "error", m["model"], m["model_none"], "model")
    if st["source"] == "aimeat":
        said = m["model_ai"].format(m=st["model"]) if st["model"] else m["model_wait"]
        return _row("model", "ok", m["model"], said)
    o = (openrouter_fn or (lambda: openrouter(lang=lang)))()
    if not o["ok"]:
        return _row("model", "error", m["or"], o["detail"], "model")
    rem = o.get("limit_remaining")
    detail = f"{st['model']}: " + m["or_used"].format(u=o.get("usage") or 0)
    low = isinstance(rem, (int, float)) and rem < 1
    if isinstance(rem, (int, float)):
        detail += m["or_left"].format(r=rem)
    fix = "open:https://openrouter.ai/credits" if low else None
    return _row("model", "warn" if low else "ok", m["model"], detail, fix)


def _computer_row(inst: dict, m: dict, lang: str, health_fn, row_fn) -> dict:
    """The instance and this computer's connection to it, in one row: that is one thing to the person."""
    url, rid, title = inst["url"], f"instance:{inst['url']}", inst["label"]
    h = health_fn(url)
    if not h["ok"]:
        return _row(rid, "error", title, m["inst_down"].format(d=h["detail"]), f"open:{url}")
    name = computer.holder(url)
    if not name:
        return _row(rid, "error", title, m["pc_off"], f"computer:{url}")
    if link.opening():
        return _row(rid, "warn", title, m["opening"])
    try:
        r = row_fn(url)
    except node.NoDaemon:
        return _row(rid, "error", title, m["serve_down"], "serve")
    except node.Refused as exc:
        fix = f"computer:{url}" if exc.status in (401, 403, 502) else None
        return _row(rid, "error", title, problems.say(exc, "health.computer", lang), fix)
    if not r or not r.get("online"):
        return _row(rid, "error", title, m["pc_down"], "serve")
    left = computer.days_left(name, inst["owner"])
    if left is not None and left <= RENEW_DAYS:
        return _row(rid, "warn", title, m["pc_days"].format(d=max(left, 0)), f"computer:{url}")
    if node.served_agents().get(name, {}).get("transport") == "direct":
        return _row(rid, "warn", title, m["inst_direct"])
    return _row(rid, "ok", title, m["pc_ok"].format(n=r.get("name") or computer.label()))


def _agent_row(a: dict, m: dict, me: dict | None, running_fn, log_fn) -> dict:
    """One agent on this computer. `me` is its row on the instance, None when that list was not read."""
    name, rid = a["name"], f"agent:{a['name']}"
    reg = connect.state(name)
    if not a.get("connected"):
        if reg and reg.get("status") == "waiting":
            return _row(rid, "warn", name, m["waiting"].format(c=reg.get("code")), f"open:{reg.get('verify_url')}")
        return _row(rid, "error", name, m["not_connected"], f"reconnect:{name}")
    if me is not None and not me.get("attached"):
        return _row(rid, "error", name, m["not_served"], "serve")
    issues, fix = [], None
    if me is not None and me.get("mode") not in (None, "task-runner"):
        issues.append(m["mode"].format(m=me.get("mode")))
    if not running_fn(name):
        issues.append(m["stopped"])
        fix = f"start:{name}"
    log = log_fn(name)
    if "REFUSED this agent the read of crews.registry" in log:
        # The definition is there and the agent may not read it: a permission, not a page.
        return _row(rid, "error", name, m["refused_def"], f"reconnect:{name}")
    if "holds no crew definition" in log and not (me or {}).get("has_crew_def"):
        issues.append(m["no_def"])
        fix = f"agent:{name}"
    return _row(rid, "warn" if issues else "ok", name, "; ".join(issues) or m["ok"], fix)


def check(
    lang: str = "fi",
    *,
    openrouter_fn=None,
    model_fn=modelkey.status,
    health_fn=node.health,
    computer_fn=computer.row,
    roster_fn=roster.sync,
    running_fn=procs.running,
    log_fn=lambda name: procs.tail(name, 6000),
) -> list[dict]:
    m = _M.get(lang, _M["en"])
    rows = [_computer_row(i, m, lang, health_fn, computer_fn) for i in store.instances()]
    rows += [_model_row(m, lang, model_fn, openrouter_fn), _engine_row(m)]
    if link.opening():  # nothing can be asked yet, and none of it is a fault
        return rows + [_row(f"agent:{a['name']}", "warn", a["name"], m["waits"]) for a in store.agents()]
    listed: dict[str, dict] = {}
    for i in store.instances():
        if not computer.holder(i["url"]):
            continue
        try:
            listed.update({r["name"]: r for r in roster_fn(i["url"]) if r["here"]})
        except (node.Refused, node.NoDaemon) as exc:
            rows.append(
                _row(f"agents:{i['url']}", "error", i["label"], problems.say(exc, "health.roster", lang), "serve")
            )
    return rows + [_agent_row(a, m, listed.get(a["name"]), running_fn, log_fn) for a in store.agents()]
