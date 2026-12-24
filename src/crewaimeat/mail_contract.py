"""postman: a DETERMINISTIC mail-out workspace-contract + the 07:00 morning report.

Layer 1 — the mail contract (any agent gets email-out by writing ONE record):
  inputs : `mail-request` (records) — trigger: status == 'requested'
             { id, subject(required), body_md(required), to?, image_key?, requested_by?, status }
  outputs: none (the lifecycle IS the audit trail: requested -> in-progress -> done | failed)
  Sending is plain smtplib — zero LLM. The recipient is FORCED through the AIMEAT_MAIL_TO
  allowlist (.env): any `to` not on the list is refused, so the structural spam risk is zero.

Layer 2 — the morning report (07:00 Europe/Helsinki):
  The idle hook checks the clock; from 07:00, and later the same day when nothing ran at 07:00
  (morning_report_state), it composes yesterday's digest
  (activity delta across the crewaimeat organism + the SOME radar + a day-brightening image via
  SearXNG/vision) and writes it as a `mail-request` record (id = morning-<date>) — which the same
  pass then sends. Dedup = the record's existence (restart-safe, canon rule 5).
  Two sections come from data products on the node, with no model: changed travel warning levels and
  new Competitor Watch observations (morning_data.py). The second one is in the mail only.

SMTP env (.env): AIMEAT_SMTP_HOST / _PORT / _USER / _PASS / _FROM + AIMEAT_MAIL_TO (allowlist).

TWO ROADS, CHOSEN BY THE MACHINE (owner's decision 2026-12-21, suositus 11 osa D). With all four of
AIMEAT_SMTP_HOST / _USER / _PASS and AIMEAT_MAIL_TO set, mail goes over SMTP as above: the owner's own
fleet keeps the morning report's inline image and the reply-to-ingest loop (IMAP). With none of them
set, which is a hosted place (its crew is given no SMTP variable, aimeat-commercial crew-env.py), mail
goes to the OWNER through the node: aimeat_notify with email true, the node's own mail to the owner's
verified address, plain text, at most 10 a day per sender (the node's limit). Every send here went to
the owner already (measured: the allowlist holds the owner's address alone), so nothing is lost but
the image and the formatting; a request that names a `to` cannot be honoured by a road that reaches
only the owner, and fails with that reason. Some of the four set and some not is a broken setup and
fails loud: guessing a road would mail the wrong way or not at all. The notify road needs the agent's
notifications:send; a refusal carries the node's one-press allow address into the request's error.
"""

from __future__ import annotations

import datetime
import os
import re
import smtplib
import sys
from email.message import EmailMessage
from email.utils import make_msgid
from zoneinfo import ZoneInfo

from aimeat_crewai.provenance import HumanInvolvement, Level, Method, declare, source
from crewai.tools import tool

from crewaimeat import morning_data
from crewaimeat.aimeat_crew import _aimeat_call, today_local
from crewaimeat.contract_workspaces import contract_pairs
from crewaimeat.engagements import engaged_pairs
from crewaimeat.local_marks import last_local_run, mark_local_run
from crewaimeat.workspace_tools import published_ids, read_workspace_objects

AGENT = "postman"
IN_SPACE, IN_NS = "mail-request", "shared.mail_requests"

_HOME_ORG = "b784641b-a4dd-4d69-adb6-9954dc813e1e"  # crewaimeat — the morning report's home
_HOME_WS = "ws-mq5vvdgsjwp"  # Internal (mail-request records live here)
_RADAR_WS = "ws-mq641mohh0e"  # Social Radar (SOME section source)
_TZ = ZoneInfo("Europe/Helsinki")
_MORNING_HOUR = 7  # the report is due from 07:00 local time, the same day
_REPORT_MARK = "postman_morning_report"  # this machine's own record of the days it mailed (local_marks)

# Runaway guard (canon rule 5): ids handled THIS run; the requested->done lifecycle is the
# restart-surviving dedup, and the morning report dedups on its own record's existence.
_PROCESSED: set[str] = set()

CONTRACT = {
    "id": "mail",
    "spaces": [
        {
            "space": IN_SPACE,
            "namespace": IN_NS,
            "mode": "records",
            "schema": {
                "type": "object",
                "required": ["id", "subject", "body_md", "status"],
                "properties": {
                    "id": {"type": "string"},
                    "subject": {"type": "string"},
                    "body_md": {"type": "string"},
                    "to": {"type": "string"},
                    "image_key": {"type": "string"},
                    "requested_by": {"type": "string"},
                    "error": {"type": "string"},
                    "status": {"type": "string", "enum": ["requested", "in-progress", "done", "failed"]},
                },
            },
        },
    ],
}


def _call(tool_name: str, payload: dict):
    return _aimeat_call(AGENT, tool_name, payload)


# --------------------------------------------------------------------------- #
# SMTP send (deterministic; allowlist-enforced)
# --------------------------------------------------------------------------- #
def _md_to_html(md: str) -> str:
    """Minimal, deterministic markdown -> HTML for digest emails (headers, bold, bullets, links)."""
    html_lines, in_list = [], False
    for line in md.splitlines():
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        line = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r'<a href="\2">\1</a>', line)
        if line.startswith("## "):
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            html_lines.append(f"<h3>{line[3:]}</h3>")
        elif line.startswith("# "):
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            html_lines.append(f"<h2>{line[2:]}</h2>")
        elif line.startswith("- "):
            if not in_list:
                html_lines.append("<ul>")
                in_list = True
            html_lines.append(f"<li>{line[2:]}</li>")
        elif line.strip() == "":
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            html_lines.append("<br>")
        else:
            html_lines.append(f"<p>{line}</p>")
    if in_list:
        html_lines.append("</ul>")
    return "\n".join(html_lines)


_SMTP_VARS = ("AIMEAT_SMTP_HOST", "AIMEAT_SMTP_USER", "AIMEAT_SMTP_PASS", "AIMEAT_MAIL_TO")


def mail_road() -> str:
    """`"smtp"` when this machine has all of _SMTP_VARS, `"notify"` when it has none of them. Some but
    not all raises: that is a setup to repair, and a guessed road mails the wrong way or not at all."""
    have = [v for v in _SMTP_VARS if (os.getenv(v) or "").strip()]
    if len(have) == len(_SMTP_VARS):
        return "smtp"
    if not have:
        return "notify"
    missing = ", ".join(v for v in _SMTP_VARS if v not in have)
    raise RuntimeError(
        f"SMTP is half set up: {missing} missing from .env (set all four for SMTP, or none for the node's mail)"
    )


def _notify_owner_mail(subject: str, body_md: str, to: str | None) -> str | None:
    """The node road: the owner's own verified address, through aimeat_notify. None when it was emailed."""
    from crewaimeat.notify_tool import BODY_MAX, notify_owner

    if to:
        return (
            f"recipient '{to}' cannot be reached: this place has no SMTP, and the node's mail reaches only "
            "the owner. Leave `to` out to mail the owner."
        )
    body = body_md.strip()
    if len(body) > BODY_MAX:
        # The node refuses a longer text; cut at a line and say so in the mail itself.
        note = f"\n\n(The rest was cut here: the node's mail takes at most {BODY_MAX} characters.)"
        body = body[: BODY_MAX - len(note)].rsplit("\n", 1)[0] + note
        print(f"[{AGENT}] mail '{subject[:60]}' was cut to the node's {BODY_MAX} characters", file=sys.stderr)
    outcome, sentence = notify_owner(AGENT, subject, body, email=True)
    return None if outcome == "sent" else f"not emailed ({outcome}): {sentence}"


def send_mail(
    subject: str, body_md: str, to: str | None = None, image: bytes | None = None, image_mime: str = "image/jpeg"
) -> str | None:
    """Send one email. Returns None on success, an error string on failure.

    Over SMTP when the machine has it (mail_road): the recipient is forced through the AIMEAT_MAIL_TO
    allowlist, a `to` not on the list is REFUSED (fail loud), and when `to` is omitted the first
    allowlisted address is used. Otherwise to the owner through the node (_notify_owner_mail), without
    the image."""
    try:
        road = mail_road()
    except RuntimeError as exc:
        return str(exc)
    if road == "notify":
        if image:
            print(f"[{AGENT}] mail '{subject[:60]}' goes through the node, which carries no image", file=sys.stderr)
        return _notify_owner_mail(subject, body_md, to)
    host, user = os.getenv("AIMEAT_SMTP_HOST"), os.getenv("AIMEAT_SMTP_USER")
    pwd, sender = os.getenv("AIMEAT_SMTP_PASS"), os.getenv("AIMEAT_SMTP_FROM") or os.getenv("AIMEAT_SMTP_USER")
    port = int(os.getenv("AIMEAT_SMTP_PORT") or 587)
    allow = [a.strip().lower() for a in (os.getenv("AIMEAT_MAIL_TO") or "").split(",") if a.strip()]
    if not (host and user and pwd):
        return "SMTP not configured (AIMEAT_SMTP_HOST/_USER/_PASS missing from .env)"
    if not allow:
        return "AIMEAT_MAIL_TO allowlist is empty — refusing to send anywhere"
    rcpt = (to or allow[0]).strip().lower()
    if rcpt not in allow:
        return f"recipient '{rcpt}' is not on the AIMEAT_MAIL_TO allowlist — refused"

    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, rcpt
    msg.set_content(body_md)  # plain-text part = the markdown itself
    html = _md_to_html(body_md)
    if image:
        cid = make_msgid()
        html = f'<img src="cid:{cid[1:-1]}" style="max-width:640px;border-radius:8px"><br>\n' + html
        msg.add_alternative(f"<html><body>{html}</body></html>", subtype="html")
        msg.get_payload()[1].add_related(
            image, maintype=image_mime.split("/")[0], subtype=image_mime.split("/")[1], cid=cid
        )
    else:
        msg.add_alternative(f"<html><body>{html}</body></html>", subtype="html")
    try:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls()
            s.login(user, pwd)
            s.send_message(msg)
        return None
    except Exception as exc:  # noqa: BLE001
        return f"SMTP send failed: {exc!r}"


# --------------------------------------------------------------------------- #
# Layer 1: the mail-request contract loop
# --------------------------------------------------------------------------- #
def _advance(oid: str, wid: str, rec: dict, **changes) -> None:
    out = {k: v for k, v in {**rec, **changes}.items() if not k.startswith("_")}
    if _call(
        "aimeat_workspace_write", {"organism_id": oid, "ws": wid, "space": IN_SPACE, "id": out["id"], "value": out}
    ):
        _call("aimeat_workspace_publish", {"organism_id": oid, "ws": wid, "namespace": IN_NS, "id": out["id"]})


def _storage_image(image_key: str) -> tuple[bytes, str] | None:
    """Fetch an image from any /v1/pub URL or this agent's storage key, for inline embedding."""
    import requests as _rq

    try:
        if image_key.startswith("http"):
            r = _rq.get(image_key, timeout=30)
        else:
            r = _aimeat_request(AGENT, "GET", f"/v1/storage/{image_key}", direct=True, timeout=30)
        mime = (r.headers.get("Content-Type") or "image/jpeg").split(";")[0]
        return (r.content, mime) if r.status_code == 200 and mime.startswith("image/") else None
    except Exception:  # noqa: BLE001
        return None


def process_mail(max_items: int = 5, targets: list[tuple[str, str]] | None = None) -> dict:
    """Send pending `mail-request` records across the agent's member workspaces. Deterministic."""
    pairs = targets if targets is not None else contract_pairs(AGENT, CONTRACT)
    if targets is None:  # gate ONLY the discovery path — an explicit `targets` (push event) is pre-gated by 0.14.0
        pairs = engaged_pairs(AGENT, pairs, contract=CONTRACT["id"])
    sent = failed = 0
    for oid, wid in pairs:
        if sent + failed >= max_items:
            break
        data = read_workspace_objects(_call, oid, wid, spaces=(IN_SPACE,))
        if not data or data.get("manifest") is None:
            continue
        for rec in (data.get("objects", {}) or {}).get(IN_SPACE) or []:
            rid = rec.get("id")
            if rec.get("status") != "requested" or not rid:
                continue
            if rid in _PROCESSED:  # per-run guard against a stale 'requested' read
                continue
            # Durable per-machine guard: if THIS machine already sent this mail, never send it
            # again — even when the workspace 'done' does not stick. That is the "Market scan
            # re-sent on every fleet start" bug: a mail-request created by ANOTHER agent (e.g.
            # web-researcher) is sent by postman, but postman's 'done' write does not supersede the
            # creator's record (or a stale read returns 'requested' forever), so each pass re-sends.
            # The local marker is this machine's own truth about what it already delivered. We still
            # best-effort re-settle the workspace record to 'done', then skip the send.
            if last_local_run("postman_mail_sent", rid) is not None:
                _PROCESSED.add(rid)
                _advance(oid, wid, rec, status="done")
                continue
            if sent + failed >= max_items:
                break
            _PROCESSED.add(rid)
            _advance(oid, wid, rec, status="in-progress")
            img = _storage_image(rec["image_key"]) if rec.get("image_key") else None
            err = send_mail(
                rec.get("subject") or "(no subject)",
                rec.get("body_md") or "",
                to=rec.get("to"),
                image=img[0] if img else None,
                image_mime=img[1] if img else "image/jpeg",
            )
            if err:
                _advance(oid, wid, rec, status="failed", error=err[:300])
                failed += 1
                print(f"[{AGENT}] mail FAILED for {rid}: {err}", file=sys.stderr)
            else:
                # Mark delivered BEFORE settling: if the 'done' write is what is failing to stick,
                # the marker still prevents a re-send on the next pass.
                mark_local_run("postman_mail_sent", rid)
                _advance(oid, wid, rec, status="done")
                sent += 1
    return {"sent": sent, "failed": failed}


# --------------------------------------------------------------------------- #
# Layer 2: the 07:00 morning report
# --------------------------------------------------------------------------- #
_DAY_IMAGE_QUERIES = [  # rotated by weekday — something nice to wake up to
    "sunrise over a calm finnish lake, golden light",
    "misty pine forest morning sunbeams",
    "cozy cabin morning coffee by a window, snow",
    "northern lights over lapland winter night",
    "archipelago summer morning sailboat",
    "autumn forest path golden leaves morning",
    "sunlit wildflower meadow summer morning",
]


def _day_image() -> tuple[bytes, str] | None:
    """One day-brightening image: SearXNG image search + vision pick of the best candidate."""
    from crewaimeat.image_contract import _download_image, _searxng_images, _vision_meta

    q = _DAY_IMAGE_QUERIES[datetime.date.today().toordinal() % len(_DAY_IMAGE_QUERIES)]
    best, best_rel = None, -1
    for c in _searxng_images(q, 6):
        got = _download_image(c["img_src"])
        if not got:
            continue
        meta = _vision_meta(got[0], got[1], q, agent=AGENT)  # AGENT="postman" — idle-hook has no usage_run contextvar
        rel = (meta or {}).get("relevance") or 0
        if rel > best_rel:
            best, best_rel = got, rel
        if best_rel >= 9 or (best and best_rel >= 7):
            break
    return best


def _radar_section(radar: list[dict]) -> str:
    """The freshest SOME-radar opportunities + reply drafts from the Social Radar workspace."""
    d = read_workspace_objects(_call, _HOME_ORG, _RADAR_WS) or {}
    objs = d.get("objects", {}) or {}
    draft_space = next((s for s in objs if "draft" in s.lower() or "reply" in s.lower()), None)
    drafts = len(objs.get(draft_space) or []) if draft_space else 0
    lines = [f"- {r['title']}" + (f" — {r['url']}" if r["url"] else "") for r in radar[:5]]
    if not lines:
        return "## SOME-radar\n\n- (ei uusia osumia radarilla)\n"
    return (
        "## SOME-radar\n\n"
        + "\n".join(lines)
        + (f"\n\n{drafts} vastausluonnosta odottaa katselmointiasi." if drafts else "")
        + "\n"
    )


# --------------------------------------------------------------------------- #
# The Grok loop: the prompt ships in the morning mail; the owner runs it in Grok, REPLIES to the
# same mail with the output; _check_inbox() recognizes the reply by the [AIMEAT#...] subject token,
# parses the strict line format and feeds the finds into the Social Radar as opportunity records.
# --------------------------------------------------------------------------- #
_OUR_GROK_TOPICS = (
    "AI-agentit, agenttien orkestrointi (CrewAI/LangGraph tms.), multi-agent-järjestelmät, "
    'agenttien muisti/koordinaatio/auditointi, "AI agent infrastructure"'
)

_GROK_TEMPLATE = """Etsi X:stä ja Redditistä VIIMEISEN 24 TUNNIN ajalta keskusteluketjut, joissa kannattaisi
osallistua keskusteluun aiheista: {topics}.
Kriteerit: aito kysymys tai keskustelu johon asiantunteva vastaus tuo arvoa (EI mainosketjuja,
EI riitelyä, EI paikkoja joissa self-promo olisi spämmiä). Max 8 osumaa, paras ensin.

TULOSTA TÄSMÄLLEEN tässä muodossa, yksi rivi per osuma, ei mitään muuta tekstiä:
SCORE | PLATFORM | TITLE | URL | WHY
jossa SCORE = 0-5 (kuinka hyvin vastaus olisi tervetullut), PLATFORM = x tai reddit,
TITLE = ketjun otsikko lyhyesti, URL = suora linkki ketjuun, WHY = yksi lause miksi + millä kulmalla."""


def grok_prompt(topic: str | None = None) -> str:
    """The Grok run, aimed at a topic. Ours by default, a subscriber's when they named one.

    The OUTPUT FORMAT is deliberately not parameterised: `_ingest_radar_lines` parses these lines,
    and one definition of the line format is the whole reason that parser is shared."""
    return _GROK_TEMPLATE.format(topics=(topic or "").strip() or _OUR_GROK_TOPICS)


GROK_PROMPT = grok_prompt()

_SUBJECT_TOKEN = "[AIMEAT#morning-{date}]"
_RADAR_LINE = re.compile(r"^\s*([0-5])\s*\|\s*(\w+)\s*\|\s*([^|]+?)\s*\|\s*(https?://\S+?)\s*\|\s*(.+?)\s*$")


def _grok_section(date: str) -> str:
    return (
        "## Grok-ajo (kopioi, aja, vastaa tähän mailiin)\n\n"
        "Aja alla oleva prompti Grokissa ja **vastaa tähän viestiin** liittäen Grokin tuloste "
        "sellaisenaan (älä muuta otsikkoa — tunniste kertoo postmanille mistä on kyse). "
        "Luen vastauksen ja vien osumat Social Radarille → some-analyst luonnostelee vastaukset.\n\n"
        "```\n" + GROK_PROMPT + "\n```\n"
    )


def _ingest_radar_lines(text: str, found_date: str) -> dict:
    """Parse strict 'SCORE | PLATFORM | TITLE | URL | WHY' lines -> Social Radar opportunity records."""
    import hashlib

    d = read_workspace_objects(_call, _HOME_ORG, _RADAR_WS) or {}
    existing = {o.get("id") for o in (d.get("objects", {}) or {}).get("opportunity", [])}
    added = skipped = bad = rejected = 0
    for line in text.splitlines():
        m = _RADAR_LINE.match(line.strip().strip("`"))
        if not m:
            if "|" in line and "http" in line:
                bad += 1  # looked like a result line but didn't parse — count loudly
            continue
        score, platform, title, url, why = m.groups()
        oid = f"opp-grok-{hashlib.sha256(url.encode()).hexdigest()[:10]}"
        if oid in existing:
            skipped += 1
            continue
        rec = {
            "id": oid,
            # The opportunity schema constrains `source` to hn|reddit|x|other. It used to be written
            # as "grok-x", which failed SCHEMA_VALIDATION on EVERY hit — measured 2026-08-11: 0 of
            # 664 opportunities came from Grok, so this path had never once added a record and said
            # nothing about it. The scouting tool is not the platform; it is recorded in `angle`.
            "source": platform.lower() if platform.lower() in ("hn", "reddit", "x") else "other",
            "url": url,
            "title": title[:120],
            "summary": why[:300],
            "fit_score": int(score),
            "spam_risk": "borderline",
            "angle": f"Grok-scouted ({platform}): {why[:200]}",
            "status": "new",
            "found_date": found_date,
        }
        wrote = _call(
            "aimeat_workspace_write",
            {"organism_id": _HOME_ORG, "ws": _RADAR_WS, "space": "opportunity", "id": oid, "value": rec},
        )
        pub = (
            _call(
                "aimeat_workspace_publish",
                {"organism_id": _HOME_ORG, "ws": _RADAR_WS, "namespace": "shared.opportunities", "id": oid},
            )
            if wrote
            else None
        )
        if wrote and pub:
            added += 1
        else:
            # A rejected write used to vanish into `added += 0`. That silence is exactly how a whole
            # scouting path ran for weeks producing nothing — count it and say so.
            rejected += 1
            print(
                f"[{AGENT}] radar ingest: {oid} NOT stored ({'publish' if wrote else 'write'} refused) — "
                f"the hit was parsed but never reached the Social Radar",
                file=sys.stderr,
            )
        existing.add(oid)
    return {"added": added, "skipped": skipped, "unparsed": bad, "rejected": rejected}


def _reply_text(msg) -> str:
    """The reply's own text: the plain-text part with quoted lines (>) and reply headers stripped."""
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                body = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                break
    else:
        body = msg.get_payload(decode=True).decode(msg.get_content_charset() or "utf-8", "replace")
    keep = [
        ln
        for ln in body.splitlines()
        if not ln.lstrip().startswith(">") and not re.match(r"^(On .+ wrote:|Lähettäjä:|From: )", ln.strip())
    ]
    return "\n".join(keep)


def check_inbox() -> dict:
    """Read UNSEEN replies to morning mails (IMAP, same account) and feed Grok results to the radar.

    Security: only mails FROM an AIMEAT_MAIL_TO allowlisted address with the [AIMEAT# subject token
    are processed (and marked seen); everything else is left untouched (peek, no flag changes)."""
    import email as email_mod
    import imaplib

    host = os.getenv("AIMEAT_IMAP_HOST") or os.getenv("AIMEAT_SMTP_HOST")
    port = int(os.getenv("AIMEAT_IMAP_PORT") or 993)
    user, pwd = os.getenv("AIMEAT_SMTP_USER"), os.getenv("AIMEAT_SMTP_PASS")
    allow = [a.strip().lower() for a in (os.getenv("AIMEAT_MAIL_TO") or "").split(",") if a.strip()]
    if not (host and user and pwd and allow):
        return {"processed": 0}
    out = {"processed": 0, "added": 0, "skipped": 0, "unparsed": 0}
    try:
        with imaplib.IMAP4_SSL(host, port) as imap:
            imap.login(user, pwd)
            imap.select("INBOX")
            _typ, data = imap.search(None, "UNSEEN")
            for num in data[0].split() if data and data[0] else []:
                _t, raw = imap.fetch(num, "(BODY.PEEK[])")  # peek: no flags until we decide
                msg = email_mod.message_from_bytes(raw[0][1])
                subject = str(email_mod.header.make_header(email_mod.header.decode_header(msg.get("Subject") or "")))
                sender = email_mod.utils.parseaddr(msg.get("From") or "")[1].lower()
                if "[AIMEAT#" not in subject or sender not in allow:
                    continue  # not ours / not the owner — leave untouched
                res = _ingest_radar_lines(_reply_text(msg), today_local())
                imap.store(num, "+FLAGS", "\\Seen")
                out["processed"] += 1
                for k in ("added", "skipped", "unparsed"):
                    out[k] += res[k]
                print(f"[{AGENT}] inbox: ingested reply '{subject[:60]}' -> {res}", file=sys.stderr)
                ack = (
                    f"# Radar päivitetty\n\n- uusia osumia: **{res['added']}**\n"
                    f"- jo radarilla: {res['skipped']}\n- parsimatta jääneitä rivejä: {res['unparsed']}\n\n"
                    "some-analyst luonnostelee vastaukset uusiin osumiin seuraavalla ajollaan."
                )
                send_mail(f"Re: {subject}", ack, to=sender)
    except Exception as exc:  # noqa: BLE001 — never let inbox polling kill the idle pass
        print(f"[{AGENT}] inbox check failed: {exc!r}", file=sys.stderr)
    return out


# Competitor / domain watch — what commercial players in our space sell, advertise and discuss.
# Override with AIMEAT_COMPETITOR_QUERIES (comma-separated search queries) in .env.
_COMPETITOR_QUERIES = [
    "AI agent platform pricing launch news",
    "CrewAI OR LangGraph OR AutoGen agent orchestration news",
    "autonomous AI agents product launch commercial",
]


def _radar_items() -> list[dict]:
    """Fresh SOME-radar opportunities (title+url) — shared by the radar section + the analyst."""
    d = read_workspace_objects(_call, _HOME_ORG, _RADAR_WS) or {}
    objs = d.get("objects", {}) or {}
    opp_space = next((s for s in objs if "opportunit" in s.lower()), None)
    return (
        [
            {"title": (o.get("title") or o.get("id") or "?")[:90], "url": o.get("url") or "", "score": o.get("score")}
            for o in (objs.get(opp_space) or [])[:8]
        ]
        if opp_space
        else []
    )


def _insights_section(events: list[dict], radar: list[dict], pulse: dict | None = None) -> str:
    """Effort analysis + accomplishments + TODAY's action points (incl. SOME threads worth a reply).

    `pulse` is the MEASURED half of the input and the reason this section can be trusted at all.
    Without it the analyst saw only workspace-object events — which the newspaper, the workflow runs
    and the spend never touch — and honestly reported a busy night as "ei konkreettista toimintaa".
    """
    from crewaimeat.llm import get_llm
    from crewaimeat.pulse import as_prompt_lines

    ev_lines = (
        "\n".join(
            f"- {e.get('at', '')} · {(e.get('agent') or e.get('actor') or '?')} {e.get('action')} "
            f"{e.get('type')}/{e.get('instance')}"
            for e in events[:200]
        )
        or "(no workspace-object events)"
    )
    radar_lines = "\n".join(f"- {r['title']} — {r['url']}" for r in radar) or "(radar empty)"
    prompt = (
        "You are a sharp, warm morning-briefing analyst for a one-person AI-agent project.\n\n"
        f"MEASURED OUTPUT (last 24h — counts, not opinions; these are the fleet's real deliverables):\n"
        f"{as_prompt_lines(pulse or {})}\n\n"
        f"WORKSPACE EVENTS (last 24h — note this covers workspace objects ONLY, so an empty list here "
        f"does NOT mean nothing happened; judge activity from the MEASURED OUTPUT above):\n{ev_lines}\n\n"
        f"SOME RADAR (fresh threads where engaging might be worth it):\n{radar_lines}\n\n"
        "Write THREE markdown sections, in Finnish, concise and concrete:\n"
        "## Mihin tehot menivät\n(2-4 sentences: where the effort actually went, any imbalance worth noticing)\n\n"
        "## Mitä saatiin aikaan\n(3-6 bullets of OUTCOMES, not activity — things that now exist/work)\n\n"
        "## Tänään kannattaa\n(3-5 action points for TODAY. If a radar thread looks genuinely worth a reply, "
        "say 'Käy katsomassa: <title> — <url>' with one line on WHY and what angle a reply could take. "
        "Only real items from the data above; if the radar is empty, suggest the most leveraged next step instead.)\n\n"
        "Use ONLY the data above. No fluff, no invented items."
    )
    try:
        llm = get_llm(for_tool_use=False, temperature=0.4, agent_name=AGENT)
        out = (llm.call([{"role": "user", "content": prompt}]) or "").strip()
        return out + "\n" if out else "## Tänään kannattaa\n\n- (analyysi epäonnistui — tyhjä vastaus)\n"
    except Exception as exc:  # noqa: BLE001 — the mail still goes out, loudly noting the gap
        return f"## Tänään kannattaa\n\n- (analyysin tuotanto epäonnistui: {exc!r})\n"


def _competitor_section(queries: list[str] | None = None, domain: str | None = None) -> str:
    """What commercial players in our domain sell, advertise and discuss — a daily sweep.

    `queries`/`domain` are what make this reusable for a SUBSCRIBER: the same sweep, run on their
    competitors and described in their words. Absent them it is our own watch, unchanged."""
    from crewaimeat.article_extract import _trafilatura_text
    from crewaimeat.fetch_pipeline import _searxng_urls
    from crewaimeat.llm import get_llm
    from crewaimeat.web_source import not_searched

    queries = (
        queries
        or [q.strip() for q in (os.getenv("AIMEAT_COMPETITOR_QUERIES") or "").split(",") if q.strip()]
        or _COMPETITOR_QUERIES
    )
    docs: list[str] = []
    blocked = ""
    for q in queries:
        urls = _searxng_urls(q, "en", "week", n=3)
        blocked = blocked or not_searched(urls)
        for u in urls:
            if len(docs) >= 6:
                break
            try:
                txt = _trafilatura_text(u)
            except Exception:  # noqa: BLE001
                txt = ""
            if txt and len(txt) > 400:
                docs.append(f"[{u}]\n{txt[:2500]}")
    if not docs and blocked:
        return "## Kilpailijakatsaus\n\n- (verkkohaku ei toiminut tänään, joten tätä ei voitu tarkistaa)\n"
    if not docs:
        return "## Kilpailijakatsaus\n\n- (ei tuoreita osumia tällä haulla tänään)\n"
    prompt = (
        f"You are a competitor-watch analyst for {domain or 'an AI-agent substrate/orchestration product'}.\n\n"
        "SOURCES (this week, our domain):\n\n" + "\n\n".join(docs) + "\n\nWrite ONE markdown section in Finnish:\n"
        "## Kilpailijakatsaus\n(4-7 bullets: WHO did/said WHAT — what they sell, what they advertise, "
        "what people discuss; each bullet names the player and cites its source URL in parentheses. "
        "End with one line: the single most relevant signal for us and why.)\n\n"
        "Use ONLY facts from the sources. No speculation beyond the final signal line."
    )
    try:
        llm = get_llm(for_tool_use=False, temperature=0.3, agent_name=AGENT)
        out = (llm.call([{"role": "user", "content": prompt}]) or "").strip()
        return out + "\n" if out.startswith("##") else f"## Kilpailijakatsaus\n\n{out}\n"
    except Exception as exc:  # noqa: BLE001
        return f"## Kilpailijakatsaus\n\n- (katsauksen tuotanto epäonnistui: {exc!r})\n"


def _activity_section(now: datetime.datetime) -> str:
    """Yesterday's organism-wide activity, distilled (reuses the activity-reporter machinery)."""
    from crewaimeat.activity_contract import _distill, _gather

    since = (now - datetime.timedelta(hours=24)).isoformat()
    try:
        events = _gather(_HOME_ORG, "*", since)
        if not events:
            return "## Eilen organismissa\n\n- (hiljainen vuorokausi — ei kirjattua aktiviteettia)\n"
        report = _distill(
            events,
            "the whole organism",
            since,
            "a warm, concise morning-briefing narrator — factual, a little sunshine",
        )
        return f"## Eilen organismissa\n\n{report}\n"
    except Exception as exc:  # noqa: BLE001 — the mail still goes out, loudly noting the gap
        return f"## Eilen organismissa\n\n- (aktiviteettikoosteen tuotanto epäonnistui: {exc!r})\n"


def _extra_sections(now: datetime.datetime) -> str:
    """Generic extension point: any same-owner agent can contribute a morning-report section by
    writing memory key `mail.morning.sections.<name>` = {title, markdown, updated_at} (owner
    visibility). Sections older than 48 h are skipped (stale contributors drop out silently but
    logged). Keeps domain content out of this module — postman just assembles."""
    from crewaimeat.workflow import _items_of

    parts: list[str] = []
    try:
        from crewaimeat.memory_tools import owner_scope_values

        items = _items_of(_call("aimeat_memory_list", {"owner_scope": True, "prefix": "mail.morning.sections."}))
        # Keys from the listing, values from a read — since connector 3.13.0 (include=meta) a listing
        # carries no value, and reading one here would build a morning mail with every section
        # silently missing rather than an empty one that says so.
        values = owner_scope_values(AGENT, [it.get("key") for it in items])
        for key in sorted(values):
            val = values[key] or {}
            md = (val.get("markdown") or "").strip() if isinstance(val, dict) else ""
            if not md:
                continue
            try:
                age_h = (now - datetime.datetime.fromisoformat(val["updated_at"])).total_seconds() / 3600
            except (KeyError, ValueError):
                age_h = None
            if age_h is not None and age_h > 48:
                print(f"[{AGENT}] morning section {key} stale ({age_h:.0f} h) -> skipped", file=sys.stderr)
                continue
            title = str(val.get("title") or key).strip()
            parts.append(f"## {title}\n\n{md}\n")
    except Exception as exc:  # noqa: BLE001
        print(f"[{AGENT}] extra sections failed: {exc!r}", file=sys.stderr)
    return "\n".join(parts)


def _data_sections(now: datetime.datetime) -> list[morning_data.Section]:
    """The sections read from data products (morning_data), compared with what the last report showed."""
    got = _call("aimeat_memory_read", {"key": morning_data.SEEN_KEY})
    seen = got.get("value") if isinstance(got, dict) else None
    return morning_data.sections(lambda method, path: _aimeat_request(AGENT, method, path), seen, now)


def _remember_data(sections: list[morning_data.Section]) -> None:
    """Keep what this report showed, so the next one tells only what came after it."""
    new = {k: v for s in sections for k, v in s.seen.items()}
    if not new:
        return
    got = _call("aimeat_memory_read", {"key": morning_data.SEEN_KEY})
    old = got.get("value") if isinstance(got, dict) else None
    value = {**(old if isinstance(old, dict) else {}), **new}
    if not _call("aimeat_memory_write", {"key": morning_data.SEEN_KEY, "value": value, "visibility": "private"}):
        print(f"[{AGENT}] {morning_data.SEEN_KEY} not saved: the next report repeats these rows", file=sys.stderr)


def morning_report_state(now: datetime.datetime | None = None) -> str:
    """Whether today's report goes out in this pass: `early` (before 07:00) · `due` · `sent` (today's is
    out already) · `unread` (late, and today's record could not be looked for, so nothing is sent).

    A LATE REPORT STILL GOES OUT THE SAME DAY (owner's decision 2026-12-24). The report was due only
    from 07:00 to 07:30, so on 2026-12-24, when the fleet was started at 13:24, the waiting 07:00 task
    ran, sent nothing and was closed as done. After 07:30 the report is due until midnight.

    A failed read weighs differently in the two. In the first half hour it means due: it costs a second
    mail at worst, never the first (this check read a field the answer no longer had, and from
    2026-10-10 the report went out twice in every run). Later in the day every wake asks again, so there
    a failed read would mail the owner over and over: a late report needs an answer that lacks today's
    record. This machine's own mark, written when the mail has left, ends both."""
    now = now or datetime.datetime.now(_TZ)
    if now.hour < _MORNING_HOUR:
        return "early"
    rid = f"morning-{now.date().isoformat()}"
    if last_local_run(_REPORT_MARK, rid) is not None:
        return "sent"
    # Only whether today's record is there is asked, so its id in the index is enough and no record is
    # opened.
    d = read_workspace_objects(_call, _HOME_ORG, _HOME_WS, spaces=())
    if rid in published_ids(d, IN_SPACE):
        return "sent"
    on_time = now.hour == _MORNING_HOUR and now.minute < 30
    read = isinstance(d, dict) and (isinstance(d.get("index"), dict) or isinstance(d.get("objects"), dict))
    return "due" if on_time or read else "unread"


def morning_report_due(now: datetime.datetime | None = None) -> bool:
    """True from 07:00 Europe/Helsinki to the end of the day while today's report has not gone out."""
    return morning_report_state(now) == "due"


def build_morning_report() -> dict:
    """Compose today's morning report as a mail-request record (the same pass then sends it).

    Sections: yesterday's story (activity distill) · effort analysis + outcomes + TODAY's action
    points (incl. SOME threads worth a reply) · the SOME radar · a competitor/domain watch."""
    from crewaimeat.activity_contract import _gather

    now = datetime.datetime.now(_TZ)
    rid = f"morning-{now.date().isoformat()}"
    since = (now - datetime.timedelta(hours=24)).isoformat()
    try:
        events = _gather(_HOME_ORG, "*", since)
    except Exception:  # noqa: BLE001
        events = []
    # Structure any Grok run pasted into the app since the last pass, BEFORE the radar is read —
    # otherwise last night's scouted threads would sit in the inbox and miss today's briefing.
    try:
        from crewaimeat.grok_inbox import drain as drain_grok

        drain_grok()
    except Exception as exc:  # noqa: BLE001 — a bad paste never blocks the morning mail
        print(f"[{AGENT}] grok inbox drain skipped ({exc!r})", file=sys.stderr)
    radar = _radar_items()
    # The MEASURED half of the analyst's input (newspaper, spend, memory writes). Collected and
    # published first so the same numbers back the mail, the Aamukatsaus app and tomorrow's trend.
    try:
        from crewaimeat.pulse import publish as publish_pulse

        pulse = publish_pulse()
    except Exception as exc:  # noqa: BLE001 — the mail goes out regardless; the analyst just loses depth
        print(f"[{AGENT}] pulse unavailable ({exc!r}) — analysis falls back to events only", file=sys.stderr)
        pulse = None
    extra = _extra_sections(now)
    data = _data_sections(now)
    # The image is searched and picked by a vision model, so it is fetched only where the mail can carry
    # it: the node's road sends text. A half set-up SMTP is answered by send_mail below.
    try:
        smtp = mail_road() == "smtp"
    except RuntimeError:
        smtp = False
    top = (
        f"# Huomenta! ☀️ {now.strftime('%A %d.%m.%Y')}\n\n"
        + _activity_section(now)
        + "\n"
        + _insights_section(events, radar, pulse)
        + "\n"
    )
    rest = (
        (extra + "\n" if extra else "")
        + _radar_section(radar)
        + "\n"
        + _grok_section(now.date().isoformat())
        + "\n"
        + _competitor_section()
        + ("\n*— postman · crewaimeat · kuva: SearXNG + qwen-vl*" if smtp else "\n*— postman · crewaimeat*")
    )
    body = top + "".join(s.markdown + "\n" for s in data) + rest
    # The record goes to another organism's workspace and the mirror below is public, so both leave out
    # a section whose data only its own organism may read (morning_data.Section.shareable).
    shared_body = top + "".join(s.markdown + "\n" for s in data if s.shareable) + rest
    subject = f"Aamuraportti · {now.date().isoformat()} {_SUBJECT_TOKEN.format(date=now.date().isoformat())}"
    img = _day_image() if smtp else None
    img_note = "" if smtp else " (sent through the node, without the day image)"
    if img:  # attach inline via the record? Records carry no bytes — send directly with the image.
        err = send_mail(subject, body, image=img[0], image_mime=img[1])
    else:
        err = send_mail(subject, body)
        if smtp:
            img_note = " (no day image found)"
    if not err:
        mark_local_run(_REPORT_MARK, rid)
        _remember_data(data)
    # The record IS the audit trail + the once-per-day dedup — written done/failed after the send.
    rec = {
        "id": rid,
        "subject": subject,
        "body_md": shared_body[:6000],
        "requested_by": "postman/morning",
        "status": "failed" if err else "done",
        **({"error": err[:300]} if err else {}),
    }
    _advance(_HOME_ORG, _HOME_WS, rec)
    # Public mirror for CROSS-ORGANISM display: another organism (e.g. the M-ROOM, same owner) reads this
    # with aimeat_memory_read_public(gaii, "mail.morning.public.latest") and renders the whole digest
    # (activity + insights + SOME radar + kilpailijakatsaus) — the competitor section otherwise lives ONLY
    # inside the sent email and is never persisted. NOTE: "public" = readable by anyone who knows this
    # agent's GAII + the key (not broadcast/indexed); flip visibility to "owner" to keep the full briefing
    # to the owner's own agents. Best-effort; never blocks or alters the send.
    try:
        # PROVENANCE: the digest recombines real material — activity records, the HN radar, a
        # competitor scan — and two of its sections (_insights_section, _competitor_section) are
        # model-written prose, so SYNTHESIZED. The radar URLs are cited because they are the one part
        # a reader can actually go and check. It is sent on the morning schedule with nobody reading
        # it first, so human_involvement stays NONE — the owner receiving the mail afterwards is not
        # a review step, because by then it has already gone out.
        value = {
            "date": now.date().isoformat(),
            "subject": subject,
            "body_md": shared_body,
            "radar": radar,
            "pulse": pulse,  # the measured numbers, so a reader can check the prose against them
        }
        prov = declare(
            Level.SYNTHESIZED,
            method=Method.SYNTHESIZED,
            human_involvement=HumanInvolvement.NONE,
            sources=[source(str(r["url"])) for r in (radar or []) if isinstance(r, dict) and r.get("url")],
        )
        # BOTH keys, and the per-day one is the point: `.latest` is overwritten every morning, so
        # until now no briefing survived the next one and nothing could be compared or looked back at.
        # The dated key is what makes the Aamukatsaus app an archive instead of a second inbox.
        for key in (f"mail.morning.public.{now.date().isoformat()}", "mail.morning.public.latest"):
            _call(
                "aimeat_memory_write",
                {"key": key, "value": value, "visibility": "public", "ai_provenance": prov},
            )
    except Exception:  # noqa: BLE001
        pass
    # Rebuild the Aamukatsaus public surface LAST, so it mirrors this morning's briefing, pulse,
    # queue and Grok archive in one pass. What becomes public is listed in crewaimeat.share_public.
    try:
        from crewaimeat.review_queue import publish as publish_queue
        from crewaimeat.share_public import sync as sync_public

        publish_queue()  # the queue is rebuilt here too — it has no schedule of its own
        sync_public()
    except Exception as exc:  # noqa: BLE001 — sharing never blocks the mail that was already sent
        print(f"[{AGENT}] public share sync skipped ({exc!r})", file=sys.stderr)
    print(f"[{AGENT}] morning report {rid}: {'FAILED ' + err if err else 'sent'}{img_note}", file=sys.stderr)
    return {"sent": 0 if err else 1, "failed": 1 if err else 0}


_REPORT_SAID = {
    "early": "the report is not due before 07:00",
    "sent": "today's report has already gone out",
    "unread": "today's report was NOT sent: whether it has gone out could not be read",
}


def idle_pass() -> dict:
    """One idle-hook pass: the morning report check (clock + record-existence dedup, no LLM), the
    inbox sweep (Grok replies -> radar), and the pending mail-request sweep. Vision/distill run
    only when a morning report is actually due. `report` says what became of today's report, so the
    07:00 task tells it too."""
    res = {"sent": 0, "failed": 0}
    state = morning_report_state()
    report = _REPORT_SAID.get(state, "")
    if state == "due":
        m = build_morning_report()
        report = "today's report was sent now" if m["sent"] else "today's report could not be sent"
        res = {k: res[k] + m[k] for k in res}
        # Subscribers get theirs in the same pass, and a failure there never touches ours: our
        # report is already written and sent by this line. build_all reports per subscriber.
        from crewaimeat.subscriber_briefing import build_all

        subs = build_all()
        if subs["built"] or subs["failed"]:
            print(f"[{AGENT}] subscriber briefings: {len(subs['built'])} built, {len(subs['failed'])} failed")
    inbox = check_inbox()
    if inbox.get("processed"):
        print(f"[{AGENT}] inbox pass: {inbox}")
    p = process_mail()
    return {**{k: res[k] + p[k] for k in res}, "report": report}


def make_mail_tools(agent_name: str) -> list:
    """The contract-processing tool: send pending mail-requests; allowlist-enforced."""

    @tool("process_mail")
    def _process(max_items: int = 5) -> str:
        """Send pending `mail-request` records in the workspaces this agent belongs to, over SMTP.
        The recipient allowlist (AIMEAT_MAIL_TO) is enforced on every send. Returns the counts."""
        res = process_mail(max_items=max_items)
        return f"postman: sent {res['sent']} mail(s), {res['failed']} failed."

    return [_process]


def _aimeat_request(*args, **kwargs):
    from crewaimeat.aimeat_crew import _aimeat_request as request

    return request(*args, **kwargs)
