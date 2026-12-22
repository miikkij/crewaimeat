"""market-scan: a PARAMETERIZED competitor/market analysis as a workspace contract.

The generalization of the morning report's competitor watch: point the same machinery at ANY
segment + area ("AI agent platforms, Espoo/Helsinki" today; "parturi-kampaamot, Leppävaara"
tomorrow) and get the same source-cited analysis: who the players are, what they sell and at what
price, how WE could sell against them (positioned against `our_offer`), and where they are visible
(social/channels).

Contract:
  inputs : `market-scan-request` (records) — DUE when status == 'requested' (one-shot) OR
           status == 'active' and now - last_run >= period_hours (recurring, e.g. weekly)
             { id, segment(required), area?, our_offer?, queries?(list overrides the generated
               ones), lang?('fi'|'en', default fi), period_hours?, email?(true -> the finished
               scan is also written as a mail-request record, which postman then sends),
               watch_report?({tool, watch} -> each scan reports one round to that watch),
               status, requested_by?, last_run?, result_ref?, error?, report_error? }
  outputs: `market-scan` (DOCUMENT) — the analysis as a page (one-shot: scan-<id>;
           recurring: scan-<id>-<date>, which doubles as the once-per-period output-dedup)
  lifecycle: requested -> in-progress -> done | failed; an 'active' record stays active with
             last_run bumped (fires again next period)

Deterministic pipeline: build queries from the parameters -> SearXNG (general + news) ->
trafilatura-fetch the top pages -> ONE analyst distill (coding profile) with a parameterized
prompt -> write the document. Served by web-researcher (its second contract besides `research`).

THREE THINGS THE WEEKLY SCAN `aimeat-weekly` GOT WRONG (owner, 2026-12-12: it researched travel agencies
and news sites), and what holds each now:

  * The twelve sources came from the first queries. The sweep stopped at twelve pages and took four
    per search, so two queries filled it and the rest were never asked. Every query is asked now, and
    the pages are taken one per query in turn (`_sweep`).
  * Every company a source mentioned got its own company research. The analyst now lists only a
    company that competes in the segment or sells to its buyers, with the source it read it in, and a
    company whose source is off the topic is not queued (`_split_companies`).
  * An analysis was published from sources that were not about the segment. The analyst says of each
    source whether it is on the topic. When more than half are not, nothing is published: the run fails
    with the count and with each query and what it brought, so the queries can be corrected
    (`off_topic_reason`). Judging a source is the model's work; counting and refusing is code.

WHAT A SCAN DID IS REPORTED WHERE THE WORK IS FOLLOWED, not only mailed (owner, 2026-12-12). A request
that names a watch (`watch_report: {"tool": "<the app tool's sku>", "watch": "<watch id>"}`) gets one
`watch_report` per scan, called in code through the owner's own app tool (crewaimeat.app_tools): green
when the analysis was published, amber when it was published but the analyst gave no verdict on the
sources, red when nothing was published. The reading is one line of what the scan did; a red round's
whole reason stays in the request's `error`. A report the node refuses does not undo the scan: the
analysis stays published, and the refusal is said in the log and written to the request's
`report_error`. A request without the field reports nothing.

THE TWO PERMISSIONS OF THE REPORT are `exchange:invoke` (the app tool call) and `ext:invoke` (the node
runs the tool's backing extension action with the agent's own token, and asks that word since 4.0.0).
Name the field only on a request whose agent holds both: a call refused for a missing permission is a
SCOPE_DENIED, and a run that met one is failed at its close like any other (crewaimeat.lifecycle),
with the scan already published. NOT `exchange:write`: it covers `exchange:invoke`, but it is on the
node's task start floor, so an agent holding it starts no task until its owner starts it in person or
accepts the word for that agent. Given to web-researcher on 2026-12-19 on this module's earlier text,
it appeared the same day in the node's `task_start_held_by` for the agent, the list of what makes
every one of its tasks wait.
"""

from __future__ import annotations

import datetime
import re
import sys

from crewai.tools import tool

from crewaimeat.aimeat_crew import _aimeat_call, today_local
from crewaimeat.article_extract import _trafilatura_text
from crewaimeat.contract_workspaces import contract_pairs
from crewaimeat.llm import get_llm
from crewaimeat.web_source import Hits, not_searched
from crewaimeat.workspace_tools import read_workspace_objects

AGENT = "web-researcher"
IN_SPACE, IN_NS = "market-scan-request", "shared.market_scan_requests"
OUT_SPACE, OUT_NS = "market-scan", "shared.market_scans"  # a DOCUMENT space

_PROCESSED: set[str] = set()  # per-run runaway guard (canon rule 5; output-dedup is primary)

MAX_SOURCES = 12  # pages one analysis reads
READING_MAX = 500  # the longest reading `watch_report` takes (Lifecycle Central's own schema)

CONTRACT = {
    "id": "market-scan",
    "spaces": [
        {
            "space": IN_SPACE,
            "namespace": IN_NS,
            "mode": "records",
            "schema": {
                "type": "object",
                "required": ["id", "segment", "status"],
                "properties": {
                    "id": {"type": "string"},
                    "segment": {"type": "string"},
                    "area": {"type": "string"},
                    "our_offer": {"type": "string"},
                    "queries": {"type": "array"},
                    "lang": {"type": "string"},
                    "period_hours": {"type": "integer"},
                    "email": {"type": "boolean"},
                    "watch_report": {"type": "object"},
                    "report_error": {"type": "string"},
                    "last_run": {"type": "string"},
                    "requested_by": {"type": "string"},
                    "result_ref": {"type": "string"},
                    "error": {"type": "string"},
                    "status": {"type": "string", "enum": ["requested", "active", "in-progress", "done", "failed"]},
                },
            },
        },
        {"space": OUT_SPACE, "namespace": OUT_NS, "mode": "document"},
    ],
}


def _call(tool_name: str, payload: dict):
    return _aimeat_call(AGENT, tool_name, payload)


def _build_queries(segment: str, area: str) -> list[str]:
    """Default query set from the parameters — overridable per request via `queries`."""
    a = f" {area}" if area else ""
    return [
        f"{segment}{a}",
        f"{segment}{a} hinnat hinnasto pricing",
        f"{segment}{a} yritykset palvelut",
        f"{segment} yritys liikevaihto henkilöstö",  # financials (finder/asiakastieto often rank)
        f"{segment}{a} toimisto yhteystiedot",  # offices + how to reach them = the sales motion
        f"{segment} news launch",
    ]


def _candidates(query: str, lang: str) -> Hits:
    """One query's pages from SearXNG, general then the last month, each address once."""
    from crewaimeat.fetch_pipeline import _searxng_urls

    urls = Hits()
    for time_range in ("", "month"):
        found = _searxng_urls(query, lang, time_range, n=4)
        urls.not_searched = urls.not_searched or not_searched(found)
        for u in found:
            if u not in urls:
                urls.append(u)
    return urls


def _page_text(url: str) -> str:
    try:
        return _trafilatura_text(url) or ""
    except Exception:  # noqa: BLE001
        return ""


def _sweep(queries: list[str], lang: str) -> Hits:
    """SearXNG -> trafilatura -> up to MAX_SOURCES pages as (query, url, text), shared between the queries.

    Every query is asked, and the pages are taken one per query in turn: a query whose page is unusable
    (unreadable, or under 400 characters) gives its next one in the same turn. A query that runs out
    leaves its share to the others. Two searches per query, so a scan of six queries asks the shared
    engine twelve times, once a week."""
    queues = [(q, _candidates(q, lang)) for q in queries]
    seen: set[str] = set()
    sources = Hits()  # of (query, url, text)
    sources.not_searched = not_searched(*(urls for _, urls in queues))
    while len(sources) < MAX_SOURCES and any(urls for _, urls in queues):
        for query, urls in queues:
            if len(sources) >= MAX_SOURCES:
                break
            while urls:
                u = urls.pop(0)
                if u in seen:
                    continue
                seen.add(u)
                txt = _page_text(u)
                if len(txt) > 400:
                    sources.append((query, u, txt[:2600]))
                    break
    return sources


def run_market_scan(
    segment: str, area: str = "", our_offer: str = "", queries: list[str] | None = None, lang: str = "fi"
) -> tuple[str | None, str, dict]:
    """One parameterized scan -> (markdown analysis | None, error, facts).

    `facts` is what the scan read, for its report: `queries`, `sources`, `off_topic` (how many sources
    the analyst called off the topic) and `judged` (whether the analyst gave any verdict at all)."""
    qs = [q for q in (queries or []) if isinstance(q, str) and q.strip()] or _build_queries(segment, area)
    sources = _sweep(qs, lang)
    facts: dict = {"queries": len(qs), "sources": len(sources), "off_topic": 0, "judged": False}
    if not sources and not_searched(sources):
        return None, f"nothing is known about this segment/area: {not_searched(sources)}", facts
    if not sources:
        return None, "no usable sources found for this segment/area (check SEARXNG_URL / queries)", facts
    docs = [f"[{i}] {url}\n{text}" for i, (_query, url, text) in enumerate(sources, 1)]
    offer_block = f"\nMEIDÄN TARJOOMA (positioi tätä vasten):\n{our_offer}\n" if our_offer else ""
    out_lang = "suomeksi" if lang == "fi" else "in English"
    prompt = (
        f"Olet tarkka markkina-analyytikko. Segmentti: {segment}."
        + (f" Alue: {area}." if area else "")
        + offer_block
        + "\n\nLÄHTEET (numeroitu; haku on tuonut ne, joten osa voi olla AIHEEN ULKOPUOLELTA: lähde, joka ei "
        "kerro tästä segmentistä, sen toimijoista eikä sen ostajista. Älä käytä sellaista lähdettä analyysissa):\n\n"
        + "\n\n".join(docs)
        + f"\n\nKirjoita {out_lang} markdown-analyysi TÄSMÄLLEEN näillä osioilla:\n"
        "## Ketkä täällä pelaavat\n(per toimija: kuka, mitä myy, MITEN MYY — inbound-yhteydenotto / "
        "self-serve / myyntitapaamiset / kumppanit, TOIMIPISTEET/sijainti, ja TALOUSLUVUT jos lähteissä "
        "näkyy: liikevaihto, henkilöstö, rahoitus; lähde-URL suluissa)\n\n"
        "## Tuotteet ja hintahaitarit\n(kategorisoi mitä tällä kentällä myydään — tuoteluokat markdown-"
        "taulukkona: | luokka | mitä se on | hintahaitari | kuka myy |. Vain lähteistä ilmenevät hinnat; "
        "merkitse 'ei julkista hintaa' jos ei näy)\n\n"
        "## Mitä ne mainostavat ja missä\n(viestit, kanavat, some-näkyvyys — vain lähteistä ilmenevä)\n\n"
        "## Miten me myydään tätä vasten\n(konkreettinen suositus: mihin aukkoon iskemme, MILLÄ HINNOILLA "
        "kannattaa myydä suhteessa kentän haitareihin, MITÄ tuotteistettua kannattaa kaupata ensin ja "
        "kenelle, ja millä myyntitavalla"
        + (" — peilaa meidän tarjoomaan ja sen hinnoitteluun" if our_offer else "")
        + ")\n\n"
        "## Puuttuvat kyvykkyydet\n(lista: jos lähteistä ilmenee ostajien odotuksia tai kilpailijoiden "
        "ominaisuuksia joita meidän tarjoomamme ei kata — | kyvykkyys | mitä se enabloisi bisneksessä | "
        "karkea toteutusarvio: päiviä / viikkoja / kuukausia |. Arvio on sinun harkintaasi — merkitse se arvioksi)\n\n"
        "## Signaalit ja seuraavat askeleet\n(2-4 bullettia: tärkeimmät signaalit + mitä kannattaa tehdä seuraavaksi)\n\n"
        "Käytä VAIN lähteiden faktoja toimijoista ja hinnoista; jokainen toimijaväite saa lähde-URLin. "
        "Älä keksi toimijoita, hintoja tai talouslukuja — sano suoraan jos tieto ei ilmene lähteistä.\n\n"
        "AIVAN LOPUKSI kaksi koneluettavaa listaa, jokainen rivi omalla rivillään täsmälleen näissä muodoissa.\n"
        "Yksi rivi JOKAISESTA lähteestä, numerolla:\n"
        "SOURCE: <lähteen numero> | on-topic\n"
        "SOURCE: <lähteen numero> | off-topic\n"
        "Ja yksi rivi jokaisesta YRITYKSESTÄ, joka kilpailee tässä segmentissä tai myy sen ostajille, sekä "
        "sen lähteen numero, josta luit sen (ei yritystä, joka vain mainitaan ohimennen; ei tuotetta tai "
        "alustaa; ei yritystä aiheen ulkopuolisesta lähteestä):\n"
        "COMPANY: <yrityksen nimi> | <lähteen numero>"
    )
    llm = get_llm(for_tool_use=False, temperature=0.3, agent_name="research-contract")
    md = (llm.call([{"role": "user", "content": prompt}]) or "").strip()
    if not md:
        return None, "analyst returned empty output", facts
    verdicts = _source_verdicts(md)
    if not verdicts:
        print(f"[{AGENT}] market-scan: the analyst marked no source on or off the topic", file=sys.stderr)
    off = {n for n, on_topic in verdicts.items() if not on_topic and 1 <= n <= len(sources)}
    facts.update(off_topic=len(off), judged=bool(verdicts))
    refusal = off_topic_reason(sources, off)
    if refusal:
        return None, refusal, facts
    return md, "", facts


_SOURCE_LINE = re.compile(r"^SOURCE:\s*\[?(\d+)\]?\s*\|\s*(on-topic|off-topic)\s*$", re.MULTILINE | re.IGNORECASE)
_COMPANY_LINE = re.compile(r"^COMPANY:\s*(.+?)\s*$", re.MULTILINE)


def _source_verdicts(md: str) -> dict[int, bool]:
    """The analyst's SOURCE lines: source number -> True when it is on the topic."""
    return {int(n): verdict.lower() == "on-topic" for n, verdict in _SOURCE_LINE.findall(md)}


def off_topic_reason(sources: list[tuple[str, str, str]], off: set[int]) -> str:
    """Why this scan is not published, or "" when it is: more than half of its sources are off the topic.

    A source the analyst said nothing of counts as on the topic: no word is not a verdict. The reason
    names every query with how many of its sources were off, which is what a person corrects."""
    off = {n for n in off if 1 <= n <= len(sources)}
    if len(off) * 2 <= len(sources):
        return ""
    per_query: dict[str, list[int]] = {}
    for i, (query, _url, _text) in enumerate(sources, 1):
        counts = per_query.setdefault(query, [0, 0])
        counts[1] += 1
        if i in off:
            counts[0] += 1
    brought = "; ".join(f"'{q}' {bad} of {n}" for q, (bad, n) in per_query.items())
    return (
        f"{len(off)} of {len(sources)} sources were off the topic, so no analysis was published. "
        f"Off-topic sources per query: {brought}. Correct the queries of this request."
    )


def _split_companies(md: str) -> tuple[str, list[str]]:
    """Take the machine-readable SOURCE and COMPANY lines out of the analysis -> (clean_md, companies).

    A company is returned for its own research only when the analyst named the source it was read in
    and that source is not off the topic. One named with no source, or only from off-topic sources, is
    said in the log and left out: each returned name starts a research run of its own."""
    off = {n for n, on_topic in _source_verdicts(md).items() if not on_topic}
    companies: list[str] = []
    for line in _COMPANY_LINE.findall(md):
        name, _, cited = line.rpartition("|")
        numbers = {int(n) for n in re.findall(r"\d+", cited)} if name else set()
        name = (name or line).strip()
        if not name:
            continue
        if not numbers:
            print(f"[{AGENT}] market-scan: '{name}' is listed with no source, not queued", file=sys.stderr)
        elif numbers <= off:
            print(f"[{AGENT}] market-scan: '{name}' comes from an off-topic source, not queued", file=sys.stderr)
        else:
            companies.append(name)
    clean = _COMPANY_LINE.sub("", _SOURCE_LINE.sub("", md)).rstrip()
    return clean, list(dict.fromkeys(companies))  # dedup, keep order


def _spawn_company_requests(oid: str, wid: str, companies: list[str], scan_rid: str) -> int:
    """Queue a company-research-request for every NEW company a scan named (the chain)."""
    from crewaimeat.company_contract import IN_NS as CO_NS
    from crewaimeat.company_contract import IN_SPACE as CO_SPACE
    from crewaimeat.company_contract import slugify

    data = read_workspace_objects(_call, oid, wid, spaces=(CO_SPACE,)) or {}
    if not any(t.get("name") == CO_SPACE for t in ((data.get("manifest") or {}).get("objectTypes") or [])):
        return 0  # this workspace hasn't adopted the company-research contract — skip quietly
    existing = {r.get("id") for r in (data.get("objects", {}) or {}).get(CO_SPACE, [])}
    spawned = 0
    for name in companies[:10]:
        rid = f"cr-{slugify(name)}"
        if rid in existing:
            continue
        rec = {"id": rid, "company": name, "requested_by": f"market-scan/{scan_rid}", "status": "requested"}
        if _call("aimeat_workspace_write", {"organism_id": oid, "ws": wid, "space": CO_SPACE, "id": rid, "value": rec}):
            _call("aimeat_workspace_publish", {"organism_id": oid, "ws": wid, "namespace": CO_NS, "id": rid})
            spawned += 1
            existing.add(rid)
    return spawned


def _advance(oid: str, wid: str, req: dict, **changes) -> None:
    rec = {k: v for k, v in {**req, **changes}.items() if not k.startswith("_")}
    if _call(
        "aimeat_workspace_write", {"organism_id": oid, "ws": wid, "space": IN_SPACE, "id": rec["id"], "value": rec}
    ):
        _call("aimeat_workspace_publish", {"organism_id": oid, "ws": wid, "namespace": IN_NS, "id": rec["id"]})


def _mail_out(oid: str, wid: str, out_id: str, title: str, md: str) -> None:
    """Write the finished scan as a mail-request record — postman's contract then sends it."""
    mid = f"mail-{out_id}"
    rec = {"id": mid, "subject": title, "body_md": md[:6000], "requested_by": "market-scan", "status": "requested"}
    if _call(
        "aimeat_workspace_write", {"organism_id": oid, "ws": wid, "space": "mail-request", "id": mid, "value": rec}
    ):
        _call(
            "aimeat_workspace_publish", {"organism_id": oid, "ws": wid, "namespace": "shared.mail_requests", "id": mid}
        )


def _reading(parts: list[str]) -> str:
    """One line from `parts`, the first always and each next one while the line fits READING_MAX."""
    line = parts[0]
    for part in parts[1:]:
        if len(line) + 1 + len(part) > READING_MAX:
            break
        line += " " + part
    return line


def scan_reading(
    rid: str, facts: dict, *, out_id: str = "", error: str = "", queued: int = 0, mailed: bool = False
) -> tuple[str, str]:
    """(state, reading) of one scan for its watch: what it read and what came of it."""
    n, off = int(facts.get("sources") or 0), int(facts.get("off_topic") or 0)
    read = f"{n} source(s) from {int(facts.get('queries') or 0)} query(ies), {off} off the topic."
    if out_id:
        parts = [f"{rid}: published {out_id}.", read]
        if queued:
            parts.append(f"{queued} company research(es) queued.")
        if mailed:
            parts.append("Mail requested.")
        if not facts.get("judged"):
            parts.append("The analyst gave no verdict on the sources, so the off-topic check did not run.")
            return "amber", _reading(parts)
        return "green", _reading(parts)
    if n and off * 2 > n:
        why = [read, "The queries and what each brought are in the request's error field."]
    else:
        why = [error.strip() or "no reason given"]
    return "red", _reading([f"{rid}: nothing published.", *why])


def _report_round(req: dict, state: str, reading: str) -> str:
    """Report one round to the watch the request names. "" when it was taken or none is named, else why not."""
    where = req.get("watch_report")
    if not where:
        return ""
    tool, watch = (where.get("tool"), where.get("watch")) if isinstance(where, dict) else (None, None)
    if not (isinstance(tool, str) and tool.strip() and isinstance(watch, str) and watch.strip()):
        problem = 'watch_report needs {"tool": "<app tool sku>", "watch": "<watch id>"}'
    else:
        import json

        from crewaimeat.app_tools import call_app_tool_ref

        payload = {"watch": watch.strip(), "state": state, "reading": reading, "agent": AGENT}
        try:
            answer = call_app_tool_ref(AGENT, tool.strip(), payload)
        except Exception as exc:  # noqa: BLE001 — a report never fails the scan it reports
            answer = f"{type(exc).__name__}: {exc}"
        try:
            taken = isinstance(json.loads(answer), dict)  # the tool's own answer is a JSON object
        except (TypeError, ValueError):
            taken = False
        if taken:
            print(f"[{AGENT}] market-scan {req.get('id')}: reported {state} to {watch}", file=sys.stderr)
            return ""
        problem = str(answer)
    print(f"[{AGENT}] market-scan {req.get('id')}: the round was NOT reported ({problem})", file=sys.stderr)
    return problem


def _reported(req: dict, round_: tuple[str, str]) -> dict:
    """The request's `report_error` after reporting `round_`; {} for a request that names no watch."""
    if not req.get("watch_report"):
        return {}
    return {"report_error": _report_round(req, *round_)}


def process_market_scans(max_items: int = 2, targets: list[tuple[str, str]] | None = None) -> dict:
    """Fulfil DUE `market-scan-request` records (one-shot 'requested' + recurring 'active')."""
    pairs = targets if targets is not None else contract_pairs(AGENT, CONTRACT)
    if targets is None:  # gate the discovery path on engagements (0.14.0 gates only the push path)
        from crewaimeat.engagements import engaged_pairs

        pairs = engaged_pairs(AGENT, pairs, contract=CONTRACT["id"])
    now = datetime.datetime.now(datetime.timezone.utc)
    today = today_local()
    processed = failed = 0
    for oid, wid in pairs:
        if processed + failed >= max_items:
            break
        data = read_workspace_objects(_call, oid, wid, spaces=(IN_SPACE, OUT_SPACE))
        if not data or data.get("manifest") is None:
            continue
        reqs = (data.get("objects", {}) or {}).get(IN_SPACE) or []
        done_out = {r.get("id") for r in ((data.get("objects", {}) or {}).get(OUT_SPACE) or [])}
        for req in reqs:
            rid, status = req.get("id"), req.get("status")
            if not rid:
                continue
            recurring = status == "active"
            due = status == "requested"
            if recurring:
                last = req.get("last_run")
                period_h = int(req.get("period_hours") or 168)
                if not last:
                    due = True  # active but never run -> first edition now
                else:
                    try:
                        due = (now - datetime.datetime.fromisoformat(last)).total_seconds() >= period_h * 3600
                    except Exception:  # noqa: BLE001
                        due = True
            if due:
                # Durable per-machine guard: a stale/frozen workspace read after a daemon
                # restart made every scan look due again (6 mails in a day). The marker is
                # this machine's own truth about what it already ran.
                from crewaimeat.local_marks import last_local_run, ran_within

                if recurring and ran_within("market_scan", rid, max(1.0, period_h * 0.9)):
                    due = False
                elif not recurring and last_local_run("market_scan", rid) is not None:
                    _PROCESSED.add(rid)
                    continue
            if not due or rid in _PROCESSED:
                continue
            out_id = f"scan-{rid}-{today}" if recurring else f"scan-{rid}"
            if out_id in done_out:  # output-dedup -> settle / skip without re-running
                _PROCESSED.add(rid)
                if not recurring:
                    _advance(oid, wid, req, status="done", result_ref=out_id)
                continue
            if processed + failed >= max_items:
                break
            _PROCESSED.add(rid)
            _advance(oid, wid, req, status="in-progress")
            md, err, facts = run_market_scan(
                req.get("segment", ""),
                req.get("area", ""),
                req.get("our_offer", ""),
                req.get("queries"),
                req.get("lang") or "fi",
            )
            if not md:
                _advance(
                    oid,
                    wid,
                    req,
                    status="failed" if not recurring else "active",
                    error=err,
                    **_reported(req, scan_reading(rid, facts, error=err)),
                    **({"last_run": now.isoformat()} if recurring else {}),
                )
                failed += 1
                print(f"[{AGENT}] market-scan FAILED for {rid}: {err}", file=sys.stderr)
                continue
            md, companies = _split_companies(md)
            title = f"Market scan · {req.get('segment', '')[:50]}" + (
                f" · {req.get('area', '')[:30]}" if req.get("area") else ""
            )
            footer = (
                f"\n\n*Scan: {req.get('segment', '')} · {req.get('area', '') or '-'} · {today} · sources via SearXNG*"
            )
            wrote = _call(
                "aimeat_workspace_write",
                {
                    "organism_id": oid,
                    "ws": wid,
                    "space": OUT_SPACE,
                    "id": out_id,
                    "value": {"title": title + (f" · {today}" if recurring else ""), "markdown": md + footer},
                },
            )
            pub = (
                _call("aimeat_workspace_publish", {"organism_id": oid, "ws": wid, "namespace": OUT_NS, "id": out_id})
                if wrote
                else None
            )
            if wrote and pub:
                queued = 0
                if companies:  # the chain: every named company -> a company-research-request
                    queued = _spawn_company_requests(oid, wid, companies, rid)
                    if queued:
                        print(f"[{AGENT}] scan {rid} queued {queued} company-research request(s)", file=sys.stderr)
                if req.get("email"):
                    _mail_out(oid, wid, out_id, title + f" · {today}", md + footer)
                round_ = scan_reading(rid, facts, out_id=out_id, queued=queued, mailed=bool(req.get("email")))
                _advance(
                    oid,
                    wid,
                    req,
                    status="active" if recurring else "done",
                    result_ref=out_id,
                    **_reported(req, round_),
                    **({"last_run": now.isoformat(), "error": ""} if recurring else {}),
                )
                from crewaimeat.local_marks import mark_local_run

                mark_local_run("market_scan", rid)
                processed += 1
            else:
                _advance(
                    oid,
                    wid,
                    req,
                    status="failed" if not recurring else "active",
                    error="scan write failed",
                    **_reported(req, scan_reading(rid, facts, error="scan write failed")),
                    **({"last_run": now.isoformat()} if recurring else {}),
                )
                failed += 1
    return {"processed": processed, "failed": failed}


def make_market_tools(agent_name: str) -> list:
    """The contract-processing tool: fulfil market-scan-requests; never contacts anyone external."""

    @tool("process_market_scans")
    def _process(max_items: int = 2) -> str:
        """Fulfil pending `market-scan-request` records: build queries from the segment/area
        parameters, sweep the web (SearXNG + fetch), distill a source-cited competitor/market
        analysis positioned against our offer, and write a `market-scan` document. Deterministic."""
        res = process_market_scans(max_items=max_items)
        return f"market-scan: processed {res['processed']} request(s), {res['failed']} failed."

    return [_process]
