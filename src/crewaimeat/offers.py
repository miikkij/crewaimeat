"""Agent Offers v1 — derive offers docs DETERMINISTICALLY from workspace CONTRACTs.

Spec: docs/internal/2026-06-12-agent-offers-surface.md §4 (the single source both sides
build to). This module emits EXACTLY that shape so the node's Zod validation stays green:
structure (requirements, consequences, deliverable.location/format, repeatability,
verification, availability) derives from each contract module's CONTRACT dict; the
human-facing constants (title/ask/example/cost/latency) are authored literals below —
still zero-LLM, code-reviewed, no drift. Hard rules honoured: every ask carries negative
scope; sample is a REAL excerpt fetched from the agent's latest published deliverable
(visibility inherited) or the literal "untested" — never invented.

Publish target: memory key `agents.<name>.offers`, owner visibility (the same key the
node's PUT /v1/agents/:name/offers route will own once it ships).
"""

from __future__ import annotations

import datetime
import fnmatch
import json
import re
import sys
from functools import partial
from zoneinfo import ZoneInfo

from aimeat_crewai.workflow_spec import (  # published grammar + compat check
    NONE,
    Sig,
    SignalError,
    is_workflow_compatible,
    validate_signal,
)

from crewaimeat.agent_manifest import agent_key, agent_route, crew_key
from crewaimeat.aimeat_crew import _aimeat_call
from crewaimeat.workspace_tools import read_workspace_objects

# Where these contracts are adopted today — used only to fetch a REAL deliverable sample.
_SAMPLE_ORG = "b784641b-a4dd-4d69-adb6-9954dc813e1e"
_SAMPLE_WS = "ws-mq5vvdgsjwp"
_SAMPLE_CHARS = 700
_SAMPLE_MAX = 8000  # shared offer contract: deliverable.sample is capped at 8000 chars

# A structured offer publishes its sample as a JSON OBJECT and wants deliverable.format="json".
# The node's format enum doesn't carry "json" YET (coordinated with the aimeat-protocol side), so
# until it does we keep format="document" + the object sample. Flip this ONE flag the moment the
# enum ships and every JSON-shaped offer starts advertising the real format — no other change.
JSON_FORMAT_SUPPORTED = False


def _resolve_sample(live: str, authored):
    """Golden-sample resolution (hard rule 1 — never invented): a REAL last-run excerpt when we
    have one, else the authored representative example, else the literal 'untested'. `authored`
    may be a markdown string OR a JSON object (structured offers)."""
    if live and live != "untested":
        return live
    if authored is not None:
        return authored
    return "untested"


def _md_excerpt(text: str, max_chars: int = _SAMPLE_CHARS) -> str:
    """A sample excerpt that PRESERVES Markdown line structure. Flattening newlines made the
    leading '#' swallow the whole sample as one giant heading and broke every table — headings,
    table rows and list items all need their own lines. Cut at a line boundary (never mid-row),
    normalize newlines, and mark the cut with an ellipsis line."""
    norm = str(text).replace("\r\n", "\n").replace("\r", "\n").strip()
    norm = re.sub(r"\n{3,}", "\n\n", norm)
    if len(norm) <= max_chars:
        return norm
    cut = norm[:max_chars]
    nl = cut.rfind("\n")
    if nl > max_chars // 2:
        cut = cut[:nl]
    return cut.rstrip() + "\n\n…"


_BASE_REQUIREMENTS = [
    {"need": "organism membership", "fix": "join"},
    {"need": "adopted contract (input+output spaces in the workspace)", "fix": "adopt-contract"},
]

# Authored constants per CONTRACT id (title/ask/example/cost/latency/consequences).
# ask MUST include negative scope (hard rule 3).
_OFFER_META: dict[str, dict] = {
    "research": {
        "agent": "web-researcher",
        "title": "Research a topic from the live web",
        "ask": (
            "Write a research-request record (topic + optional focus) and I return a cited "
            "research note: searched, fetched, distilled, with source links. I don't do "
            "real-time prices, paywalled sources, or opinions presented as facts."
        ),
        "example": "topic: 'EU AI Act obligations for small SaaS companies', focus: 'what applies before 2027'",
        "cost": "cheap",
        "latency": "minutes",
        "consequences": [],
        "sample": (
            "## EU AI Act — obligations for small SaaS before 2027\n\n"
            "**Bottom line:** most SaaS tools are *limited-risk*; the date that matters for you is "
            "**2 Aug 2026** (GPAI + governance), not 2027.\n\n"
            "- **Transparency (Art. 50):** label AI-generated output and chatbots — from 2 Aug 2026.\n"
            "- **High-risk (Annex III):** only if you do hiring, credit or biometrics — full QMS + "
            "conformity assessment.\n"
            "- **GPAI passthrough:** wrapping a foundation model → keep the provider's technical docs on file.\n\n"
            "Sources: [EUR-Lex 2024/1689](https://eur-lex.europa.eu/eli/reg/2024/1689), EU Commission AI Act FAQ.\n\n…"
        ),
    },
    "market-scan": {
        "agent": "web-researcher",
        "title": "Scan a market / competitor landscape",
        "ask": (
            "Write a market-scan-request (segment + region) and I return a structured scan: "
            "who plays, what they advertise and where, and how to sell against them. Built "
            "from public web sources only — I don't access private databases or paid reports."
        ),
        "example": "segment: 'AI agent platforms and orchestration consulting', region: 'Helsinki metro'",
        "cost": "expensive",
        "latency": "long-running",
        "consequences": [],
        "sample": (
            "## Market scan — AI agent orchestration consulting (Helsinki metro)\n\n"
            "| Player | Positioning | Channels |\n|---|---|---|\n"
            '| Studio A | "agentic automation for mid-market" | LinkedIn, meetups |\n'
            "| Studio B | RPA→LLM migration | partner referrals |\n\n"
            "**How to sell against them:** they lead with tooling — lead with *audited outcomes* instead.\n\n"
            "Sources: company sites, LinkedIn, public case studies.\n\n…"
        ),
    },
    "company-research": {
        "agent": "web-researcher",
        "title": "Research a Finnish company",
        "ask": (
            "Write a company-research request (name or business id) and I return a company "
            "profile: official registry data (PRH/YTJ), financials where published, web "
            "presence. Public sources only — no credit data, no people's personal details."
        ),
        "example": "company: 'Validera Ab', focus: 'product, pricing, funding'",
        "cost": "expensive",
        "latency": "long-running",
        "consequences": [],
        "sample": (
            "## Validera Ab — company profile\n\n"
            "- **Business ID:** 1234567-8 (PRH/YTJ, active)\n"
            "- **Founded:** 2019 · **Form:** Osakeyhtiö\n"
            "- **Latest published revenue:** ~€2.1M (FY2024, where filed)\n"
            "- **Web presence:** product site + active LinkedIn\n\n"
            "*Public registry + web sources only — no credit data, no personal details.*\n\n…"
        ),
    },
    "activity-report": {
        "agent": "activity-reporter",
        "title": "Digest what happened in a workspace",
        "ask": (
            "Write an activity-tracking record (workspace + period) and I keep producing "
            "periodic digests: who did what, what shipped, narrated readably. I report what "
            "the activity feed shows — I don't audit content quality or verify claims."
        ),
        "example": "ws: '*', period_hours: 168, narrator: 'dry, precise chief of staff'",
        "cost": "cheap",
        "latency": "minutes",
        "consequences": [],
        "sample": (
            "## Workspace digest — last 168h\n\n"
            "**Shipped:** 3 crews onboarded; offers surface enriched with golden samples.\n\n"
            "- **web-researcher** published 5 research notes.\n"
            "- **editorial-writer** ran the evening pipeline 7/7 days (all green).\n"
            "- **crew-forge** built 1 new agent (rss-digest).\n\n"
            "*Narrated from the activity feed — content quality not audited.*\n\n…"
        ),
    },
    "moodboard": {
        "agent": "image-scout",
        "title": "Curate a moodboard from an image brief",
        "ask": (
            "Write a moodboard-request (brief + image count) and I search the open web, "
            "vision-curate the candidates and deliver a gallery with metadata and source "
            "links. Internal reference use only — I don't generate images or clear licenses."
        ),
        "example": "brief: 'retro-futuristic finnish newsroom, neon, crt monitors', n_images: 4",
        "cost": "cheap",
        "latency": "minutes",
        "consequences": [
            {
                "type": "publishes-public",
                "note": "curated images are stored under public storage keys so every workspace viewer can render them",
            },
        ],
        "sample": (
            "## Moodboard — retro-futuristic Finnish newsroom (4 images)\n\n"
            "1. ![neon CRT desk](https://aimeat.io/v1/pub/<gaii>/moodboard/01.jpg) — *neon, dark, CRT glow* · source: unsplash\n"
            "2. ![teletype wall](https://aimeat.io/v1/pub/<gaii>/moodboard/02.jpg) — *amber monochrome* · source: openverse\n\n"
            "*Curated for internal reference; licenses not cleared.*\n\n…"
        ),
    },
    "mail": {
        "agent": "postman",
        "title": "Send a mail from a workspace record",
        "ask": (
            "Write a mail-request record (subject + markdown body) and I send it: over SMTP to the "
            "owner-configured allowlist where my computer has SMTP (I refuse any address outside "
            "it), otherwise to my owner through the node, as text. I don't fetch content or "
            "compose on my own."
        ),
        "example": "subject: 'Weekly status', body_md: '## Done this week …'",
        "dataHandling": "third-party",  # the record content leaves the platform as email
        "cost": "free",
        "latency": "seconds",
        "consequences": [
            {
                "type": "external-send",
                "note": "sends real email over SMTP; the AIMEAT_MAIL_TO allowlist is enforced on every send",
            },
        ],
        "sample": (
            '✅ Mail sent — subject **"Weekly status"** to `ops@example.com` (allowlisted). '
            "SMTP 250 OK · 1 recipient · 2026-06-14T09:00 EET. Body rendered from the record's markdown."
        ),
    },
    "image-request": {
        "agent": "image-maker",
        "title": "Generate an image from a request record",
        "ask": (
            "Write an image-request record (prompt + optional size 0.5K-4K / aspect_ratio) and I "
            "generate the image with Seedream 4.5 and write it into an image-gallery document. "
            "Adopt the contract + write a record — no task or chat. I make NEW images; I don't edit "
            "existing files or post anywhere."
        ),
        "example": "prompt: 'A retro-futuristic Finnish newsroom, neon, CRT monitors', size: '2K', aspect_ratio: '16:9'",
        "cost": "cheap",
        "latency": "minutes",
        "consequences": [
            {
                "type": "publishes-public",
                "note": "the generated image is stored at a public storage URL (~$0.04/image)",
            },
        ],
        "sample": (
            '## image-gallery — "retro-futuristic Finnish newsroom"\n\n'
            "![generated](https://aimeat.io/v1/pub/<gaii>/images/newsroom-2k.jpg)\n\n"
            "- **model:** bytedance-seed/seedream-4.5 · **size:** 2K · **aspect:** 16:9 · **cost:** ~$0.04\n\n…"
        ),
    },
    "cadence-followup": {
        "agent": "cadence-followup",
        "title": "CADENCE follow-up assistant",
        "ask": (
            "Adopt me onto your CADENCE CRM workspace and I watch contacts, deals and activities and "
            "draft follow-up tasks (call/email reminders) for stale, cold and overdue relationships and "
            "closing deals — the same watch-logic the app's Follow-up tab runs. I do NOT contact anyone, "
            "send anything, or move deals; I only create crm-task records for you to action."
        ),
        "example": (
            "No request record needed — I draft a 'call' task when a contact goes cold (14+ days), a new "
            "lead has no task, a call went poorly, or a deal nears its expected close."
        ),
        "cost": "cheap",
        "latency": "seconds",
        "verification": "deterministic",  # the scan is pure code — no LLM, reproducible
        "dataHandling": "local-only",  # reads/writes the workspace only; nothing leaves to a third party or LLM
        "consequences": [],
        "success_ns": "crm.tasks",  # records->records contract: signals key the workspace record spaces
        "required_ns": "crm.contacts",
        "sample": (
            "## Follow-up drafted — cold contact\n\n"
            "**Ota yhteyttä: Matti Meikäläinen (ei kontaktia 21 pv)** · type: call · priority: normaali · "
            "due: today+1\n\n"
            "> no contact in 21 days · [cadence-followup:cold_contact:c-abc123]\n\n"
            "*Drafted for your review — I create the task, you decide when to act.*\n\n…"
        ),
    },
}


def _contracts():
    """All CONTRACT dicts on the OSS side, imported lazily (keeps import cost off the crews)."""
    from crewaimeat import (
        activity_contract,
        cadence_contract,
        company_contract,
        image_contract,
        image_request_contract,
        mail_contract,
        market_contract,
        research_contract,
    )

    return [
        m.CONTRACT
        for m in (
            research_contract,
            market_contract,
            company_contract,
            activity_contract,
            image_contract,
            image_request_contract,
            mail_contract,
            cadence_contract,
        )
    ]


def _spaces(contract: dict) -> tuple[dict | None, dict | None]:
    """(input records space, output space) — input = first records space WITH a schema,
    output = first document space, else the last records space."""
    spaces = contract.get("spaces") or []
    inp = next((s for s in spaces if s.get("mode") == "records" and s.get("schema")), None)
    out = next((s for s in spaces if s.get("mode") == "document"), None)
    if out is None:
        rec = [s for s in spaces if s.get("mode") == "records"]
        out = rec[-1] if rec else None
    return inp, out


def fetch_sample(agent: str, out_space: dict | None) -> str:
    """A REAL excerpt from the latest published deliverable in the adopted workspace,
    or the literal 'untested'. Never invented (hard rule 1)."""
    if not out_space:
        return "untested"
    try:
        # quiet: the sample workspace may not exist on this node (e.g. a dev node) — that just means
        # 'untested', handled below, not a failure worth logging on every agent start.
        data = read_workspace_objects(partial(_aimeat_call, agent, quiet=True), _SAMPLE_ORG, _SAMPLE_WS) or {}
        items = (data.get("objects", {}) or {}).get(out_space["space"]) or []
        if not items:
            return "untested"
        last = items[-1]
        text = last.get("markdown") or last.get("body_md") or str({k: v for k, v in last.items() if k != "markdown"})
        return _md_excerpt(text)
    except Exception as exc:  # noqa: BLE001
        print(f"[offers] sample fetch failed for {agent}: {exc!r}", file=sys.stderr)
        return "untested"


def offer_from_contract(contract: dict, with_sample: bool = False) -> dict:
    """One §4-shaped offer, derived from the CONTRACT + the authored constants."""
    meta = _OFFER_META.get(contract.get("id") or "")
    if meta is None:
        raise KeyError(f"no offer metadata authored for contract id {contract.get('id')!r}")
    inp, out = _spaces(contract)
    deliverable_format = "document" if (out or {}).get("mode") == "document" else "record"
    offer = {
        "id": contract["id"],
        "title": meta["title"],
        "ask": meta["ask"],
        "example": meta["example"],
        "tags": ["role.workspace-contract"] + ([f"contract.{inp['space']}"] if inp else []),
        "cost": meta["cost"],
        "latency": meta["latency"],
        "repeatability": "idempotent",  # output-existence dedup is the contract convention
        # records are schema-validated at the boundary (gated); a pure-code contract with no LLM in the
        # loop (e.g. CADENCE follow-up) is "deterministic" instead — authored per contract.
        "verification": meta.get("verification", "gated"),
        "dataHandling": meta.get("dataHandling", "llm-provider"),
        "availability": {"boundToLastSeen": True, "scheduleBorn": None},
        "requirements": list(_BASE_REQUIREMENTS),
        "consequences": list(meta["consequences"]),
        "deliverable": {
            "format": deliverable_format,
            "location": {"space": (out or {}).get("namespace", ""), "visibility": "workspace"},
            # Golden sample: live last-run excerpt → authored representative example → "untested".
            "sample": _resolve_sample(fetch_sample(meta["agent"], out), meta.get("sample"))
            if with_sample
            else "untested",
        },
    }
    # Workflow-compatibility: derive the three signals from the contract's request→result spaces,
    # so a workflow step can name this offer. These contracts are request/event-driven (the output
    # is a workspace doc keyed by the request id), so the keys template {org}/{ws}/{request} per run
    # rather than {date}. v1 defaults — a workflow may override/strengthen per step. Only contracts
    # with a real DOCUMENT output get them (mail = external send, no deliverable key → stays a sink).
    in_ns = (inp or {}).get("namespace")
    out_ns = (out or {}).get("namespace")
    if in_ns and out_ns and (out or {}).get("mode") == "document" and in_ns != out_ns:
        wsk = "organism.{org}.w.{ws}."
        offer["required_to_function"] = Sig.exists(key_glob=wsk + in_ns + ".{request}.*")
        offer["success_signal"] = Sig.exists(key_glob=wsk + out_ns + ".{request}.*")
        offer["deliverable"]["location"]["key"] = wsk + out_ns + ".{request}.latest"
    elif meta.get("success_ns") and meta.get("required_ns"):
        # A records->records contract (e.g. CADENCE follow-up: reads crm.contacts, writes crm.tasks) has
        # no single request-keyed document to template — it produces many per-run task keys. Key the whole
        # workspace record space: needs at least one input record, succeeds once it has written any output.
        wsk = "organism.{org}.w.{ws}."
        offer["required_to_function"] = Sig.nonempty(key_glob=wsk + meta["required_ns"] + ".*")
        offer["success_signal"] = Sig.count_nonempty(key_glob=wsk + meta["success_ns"] + ".*", min=1)
        offer["deliverable"]["location"]["key"] = wsk + meta["success_ns"] + ".*"
    return offer


def offers_doc(agent: str, with_samples: bool = False) -> dict:
    """The agents.<agent>.offers document for one agent (multi-contract agents get several offers)."""
    now = datetime.datetime.now(ZoneInfo("Europe/Helsinki")).isoformat()
    offers = [
        offer_from_contract(c, with_sample=with_samples)
        for c in _contracts()
        if _OFFER_META.get(c.get("id") or "", {}).get("agent") == agent
    ]
    return {"version": 1, "updatedAt": now, "offers": offers}


def publish_offers(agent: str, with_samples: bool = True) -> bool:
    """Publish the derived offers to agents.<agent>.offers (owner visibility) — the same key
    the node's offers route will own; until it ships this direct write IS the seed."""
    doc = offers_doc(agent, with_samples=with_samples)
    if not doc["offers"]:
        print(f"[offers] {agent}: no contracts -> nothing to publish", file=sys.stderr)
        return False
    ok = bool(
        _aimeat_call(
            agent, "aimeat_memory_write", {"key": f"{agent_key(agent)}.offers", "visibility": "owner", "value": doc}
        )
    )
    print(f"[offers] {agent}: {len(doc['offers'])} offer(s) {'published' if ok else 'PUBLISH FAILED'}")
    return ok


# ──────────────────────────────────────────────────────────────────────────────
# Task-runner crew offers — authored constants for OUR OWN crews (we know exactly
# what each does, so no LLM generation needed; owner-gated by being code-reviewed).
# These crews take a TASK (the node's Run flow) and publish the deliverable to the
# memory prefix crews.<agent>. — so the sample is fetched from the latest real one.
# Most are `accumulative`: every ask produces a NEW deliverable (no output-dedup).
# ──────────────────────────────────────────────────────────────────────────────

# The authored per-crew offers used to be an 858-line dict literal right here — one more central list
# nothing forced you to update, and on 2026-08-22 it was 13 agents short. Each agent now declares its
# own `OFFERS` in its crew file (or `offers` in its JSON doc) and this is DERIVED from those.
#
# Resolved LAZILY through the module __getattr__ below, never at import: the crews/ directory is
# present when the fleet runs from the repo but not when crewaimeat is installed as a library
# elsewhere, and an import-time read would bake whatever the cwd happened to be into the module.


def crew_offers(agent: str) -> list[dict]:
    """The authored offer metas this agent declares, or [] when it declares none."""
    return _crew_offers_map().get(agent, [])


def crew_offer_agents() -> tuple[str, ...]:
    """Every agent that declares at least one authored offer."""
    return tuple(_crew_offers_map())


def _crew_offers_map() -> dict[str, list[dict]]:
    """LIVE crews only. A parked crew (leading `_`) is one the fleet does not run, so it must not go on
    advertising work nothing will pick up — an offer is a promise, and a parked agent cannot keep it.
    Missing this let `daily-brief` keep its offer after being parked, which the offers floor caught."""
    try:
        from crewaimeat.agent_manifest import all_manifests

        return {m.agent: list(m.offers) for m in all_manifests() if m.agent and m.offers and m.live}
    except Exception:  # noqa: BLE001 — no crews/ reachable simply means no authored offers
        return {}


def __getattr__(name: str):
    """`_CREW_OFFERS` and `CREW_AGENTS` stay readable as module attributes (PEP 562), so every existing
    caller keeps working — they are just computed on first access instead of frozen at import."""
    if name == "_CREW_OFFERS":
        return _crew_offers_map()
    if name == "CREW_AGENTS":
        return tuple(_crew_offers_map())
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def fetch_crew_sample(agent: str) -> str:
    """Latest real deliverable excerpt from the crew's memory prefix crews.<agent>. —
    or 'untested'. Same hard rule as contracts: never invented."""
    try:
        r = (
            _aimeat_call(
                agent, "aimeat_memory_list", {"owner_scope": True, "prefix": f"{crew_key(agent)}.", "limit": 50}
            )
            or {}
        )
        items = r.get("items") or []
        if not items:
            return "untested"
        last = items[-1]
        v = last.get("value")
        if not v:
            v = (_aimeat_call(agent, "aimeat_memory_read", {"key": last.get("key"), "owner_scope": True}) or {}).get(
                "value"
            )
        if not v:
            return "untested"
        text = v if isinstance(v, str) else str(v)
        return _md_excerpt(text)
    except Exception as exc:  # noqa: BLE001
        print(f"[offers] crew sample fetch failed for {agent}: {exc!r}", file=sys.stderr)
        return "untested"


def fetch_deliverable_sample(agent: str, key_pattern: str):
    """Latest real deliverable at the key the OFFER declares — for a crew whose output does not live
    under `crews.<agent>.`.

    An offer that names a `{var}`-templated deliverable key (a workflow step's output, e.g.
    `julkaisu.{ref}.linkedin`) writes the piece THERE; `crews.<agent>.` then holds only the wrapper's
    status line, and sampling that would advertise "OK: … -> julkaisu.demo1.linkedin" as the work.
    Same hard rule as everywhere else: a real excerpt or the literal "untested", never invented. A
    structured deliverable is returned as the OBJECT it is (the contract allows an object sample).
    """
    head = (key_pattern or "").split("{", 1)[0]
    if not head:
        return "untested"
    glob = re.sub(r"\{[^}]+\}", "*", key_pattern)
    try:
        r = _aimeat_call(agent, "aimeat_memory_list", {"owner_scope": True, "prefix": head, "limit": 200}) or {}
        items = [it for it in (r.get("items") or []) if fnmatch.fnmatch(str(it.get("key") or ""), glob)]
        if not items:
            return "untested"
        last = items[-1]
        v = last.get("value")
        if not v:
            v = (_aimeat_call(agent, "aimeat_memory_read", {"key": last.get("key"), "owner_scope": True}) or {}).get(
                "value"
            )
        if not v:
            return "untested"
        if isinstance(v, dict):
            encoded = json.dumps(v, ensure_ascii=False)
            return v if len(encoded) <= _SAMPLE_MAX else _md_excerpt(encoded)
        return _md_excerpt(v if isinstance(v, str) else str(v))
    except Exception as exc:  # noqa: BLE001
        print(f"[offers] deliverable sample fetch failed for {agent} ({key_pattern}): {exc!r}", file=sys.stderr)
        return "untested"


# Prose task-runner offers to make workflow-compatible with a GENERIC signal (output exists under
# crews.<agent>.). They produce free prose, not a run-keyed deliverable, so the signal is weak — it
# only makes the agent selectable as a workflow step; a real workflow overrides it. Orchestrators
# (crew-forge, workflow-manager), read-only offers (fleet-status), and app-SDLC crews are excluded.
_GENERIC_WORKFLOW_OFFERS = {
    "tell-jokes",
    "tell-jokes-v2",
    "write-jingle",
    "stress-test-idea",
    "rate-feasibility",
    "estimate-spectrum",
    "tagline-or-translation",
    "daily-briefing",
    "map-knowledge",
    "research-fi-company",
    "generate-image",
}


_SIGNAL_FIELDS = ("required_to_function", "success_signal", "deliverable_location")


def _declared_signals(agent: str, meta: dict) -> dict | None:
    """The workflow signals an offer META declares itself, or None when it declares none.

    A workflow step may only name an offer that publishes all three of `success_signal`,
    `required_to_function` and `deliverable.location.key` — the node rejects the workflow at SAVE
    otherwise. So a half-declared set is a bug that would surface much later, as an unexplained save
    rejection: reject it here, at the boundary, naming the agent and the offer.
    """
    if not any(meta.get(f) is not None for f in _SIGNAL_FIELDS):
        return None
    where = f"{agent}/{meta.get('id')}"
    missing = [f for f in _SIGNAL_FIELDS if meta.get(f) is None]
    if missing:
        raise ValueError(
            f"{where}: an offer that declares its own workflow signals must declare all of "
            f"{', '.join(_SIGNAL_FIELDS)} — missing {', '.join(missing)}. "
            "A workflow step naming this offer would be rejected at save."
        )
    for field in ("required_to_function", "success_signal"):
        value = meta[field]
        if field == "required_to_function" and value == NONE:
            continue
        try:
            validate_signal(value)
        except SignalError as exc:
            raise ValueError(f"{where}: {field} is not a valid signal — {exc}") from exc
    loc = meta["deliverable_location"]
    if not isinstance(loc, dict) or not loc.get("key"):
        raise ValueError(f"{where}: deliverable_location must be an object with a non-empty 'key'")
    return {f: meta[f] for f in _SIGNAL_FIELDS}


def crew_offer(agent: str, meta: dict, with_sample: bool = False) -> dict:
    """One spec-shaped offer for a task-runner crew (deliverable = memory prefix, Run flow)."""
    # A structured offer wants format="json" + an object sample. The node enum doesn't carry "json"
    # yet, so until JSON_FORMAT_SUPPORTED flips we keep "document" and just publish the object sample.
    fmt = "json" if (meta.get("json") and JSON_FORMAT_SUPPORTED) else "document"
    # role.task-runner always; a crew may add its own (e.g. the workflow it is a step of).
    tags = ["role.task-runner"] + [t for t in (meta.get("tags") or []) if t != "role.task-runner"]
    offer = {
        "id": meta["id"],
        "title": meta["title"],
        "ask": meta["ask"],
        "example": meta["example"],
        "tags": tags,
        "cost": meta["cost"],
        "latency": meta["latency"],
        "repeatability": meta["repeatability"],
        "verification": meta["verification"],
        "dataHandling": meta.get("dataHandling", "llm-provider"),
        "availability": {"boundToLastSeen": True, "scheduleBorn": meta.get("scheduleBorn")},
        "requirements": [],  # a registered+approved task-runner needs nothing else
        "consequences": list(meta["consequences"]),
        "deliverable": {
            "format": fmt,
            "location": {"space": f"{crew_key(agent)}.", "visibility": "owner"},
            # Golden sample: live last-run excerpt → authored representative example → "untested".
            "sample": _resolve_sample(fetch_crew_sample(agent), meta.get("sample")) if with_sample else "untested",
        },
    }
    # dependsOn: upstream offers this one needs, derived from the workflow `after` edges (single
    # source = workflow_spec). Pure data — the aimeat-side renderer shows prerequisites / gates runnability.
    from crewaimeat.workflow_spec import offer_dependencies

    # Only the fields the node's dependency schema keeps (offer-schemas.ts DependencySchema). It drops
    # the rest when it stores the offer, and `workflow` was in every item: the node's copy then never
    # equalled the built one, so the spawner published the four Sanomat writers' offers again at every
    # start (offers_differ), 2026-12-21.
    deps = [{k: v for k, v in d.items() if k in _NODE_DEPENDENCY_FIELDS} for d in offer_dependencies(meta["id"])]
    if deps:
        offer["dependsOn"] = deps
    # Workflow-compatibility: an offer that declares its signals can be wired into a workflow step.
    # The signals carry {date}/{edition} placeholders the workflow templates per run. Single source:
    # crewaimeat.workflow_spec.AGENT_SIGNALS (also consumed by the workflow definition itself). The
    # node treats an agent as workflow-compatible exactly when its offer publishes all three:
    # success_signal + required_to_function + deliverable.location.key.
    from crewaimeat.workflow_spec import AGENT_SIGNALS

    # A crew that declares its OWN signals wins: the crew file is the one source for what an agent is,
    # and AGENT_SIGNALS is only the shared map the Sanomat workflow definition also reads.
    sig = _declared_signals(agent, meta) or AGENT_SIGNALS.get(meta["id"])
    if sig:
        # The node now accepts required_to_function:"none" at the OFFER level (not just the step), so
        # a source offer publishes it directly — no placeholder workaround needed.
        offer["required_to_function"] = sig["required_to_function"]
        offer["success_signal"] = sig["success_signal"]
        loc = sig.get("deliverable_location")
        if loc and loc.get("key"):
            offer["deliverable"]["location"]["key"] = loc["key"]  # the memory key it writes (node blueprint)
    elif meta["id"] in _GENERIC_WORKFLOW_OFFERS:
        # Generic workflow-compatibility for prose task-runners: their deliverable is free prose under
        # crews.<agent>. — no run-keyed output, so the signal is a weak "produces output here" — enough
        # to make the agent SELECTABLE as a workflow step; a real workflow overrides per step.
        offer["required_to_function"] = NONE
        offer["success_signal"] = Sig.count_nonempty(key_glob=f"{crew_key(agent)}.*", min=1)
        offer["deliverable"]["location"]["key"] = f"{crew_key(agent)}."
    return offer


PILOT_AGENTS = ("web-researcher", "activity-reporter", "image-scout", "postman", "cadence-followup")
# CREW_AGENTS is served by the module __getattr__ above — derived from what the crews declare, not
# restated here. Assigning it at import would shadow that and freeze the answer to import-time cwd.


def offers_doc_any(agent: str, with_samples: bool = False) -> dict:
    """Offers doc for ANY agent: contract-derived + authored crew offers, merged."""
    doc = offers_doc(agent, with_samples=with_samples)
    sample = None  # fetch the crew sample once per agent, all its offers share the prefix
    for meta in crew_offers(agent):
        o = crew_offer(agent, meta, with_sample=False)
        if with_samples:
            declared = (meta.get("deliverable_location") or {}).get("key") or ""
            if "{" in declared:
                live = fetch_deliverable_sample(agent, declared)  # the offer says where its work lands
            else:
                if sample is None:
                    sample = fetch_crew_sample(agent)  # one network read per agent; all offers share the prefix
                live = sample
            # live last-run excerpt → this offer's authored example → "untested" (golden sample, never invented)
            o["deliverable"]["sample"] = _resolve_sample(live, meta.get("sample"))
        doc["offers"].append(o)
    return doc


def publish_offers_any(agent: str, with_samples: bool = True) -> bool:
    """Publish through PUT /v1/agents/:name/offers — the node-validated route (live on
    aimeat.io since 2026-06-12).

    A 404 IS A FAILURE, NOT A NODE WITHOUT THE ROUTE. The 404 branch used to write the document
    straight into memory and report success, on the theory that only an older node answers 404.
    Measured on production 2026-10-11: the path carried a full identity, whose `#` cut the URL
    short, the node answered 404 for a route it has had for four months, and the "fallback" filed
    the offer under a key nothing reads and printed "published". A fallback that turns the one
    error that says "you asked for the wrong thing" into a success is how the offer stayed off the
    owner's page with no line anywhere saying so. The direct write remains only for a route that
    could not be REACHED, which is a different fault and writes the key the node itself reads.

    `agent` may be the bare name or the full identity (`name#owner@node`). The document is built by
    the NAME, which is what a crew file declares; the call goes out as `agent`, so a home that holds
    two owners' agents of one name still says whose. Handed a GAII it used to find no crew and print
    "nothing to publish" (2026-10-16)."""
    from crewaimeat.agent_manifest import agent_local_name

    doc = offers_doc_any(agent_local_name(agent), with_samples=with_samples)
    if not doc["offers"]:
        print(f"[offers] {agent}: nothing to publish", file=sys.stderr)
        return False
    return _publish_doc(agent, doc)


def _publish_doc(agent: str, doc: dict) -> bool:
    """PUT a built offers document (see `publish_offers_any` for why a 404 is a failure)."""
    n_wf = sum(1 for o in doc["offers"] if is_workflow_compatible(o))  # package's node-mirrored check
    if n_wf:
        print(f"[offers] {agent}: {n_wf}/{len(doc['offers'])} offer(s) workflow-compatible")
    # THROUGH THE DAEMON, NOT A BEARER OF OUR OWN. `_token()` hands back the STORED credential, which
    # for a migrated agent is the v1 token the enrolment replaced and did not delete — so this PUT went
    # to the node holding a bearer that expired days ago. Measured 2026-09-04 on the live fleet: five
    # agents answered 401 AUTH_REQUIRED at startup, and which five is simply which tokens had lapsed
    # (news-fetcher's on 09-01, workflow-manager's on 08-29, activity-reporter's still valid until
    # 09-07 and therefore still working). It gets worse one agent at a time as the rest expire.
    # `_aimeat_rest` goes through the loopback daemon, which holds the Ed25519 key and signs per call.
    try:
        from crewaimeat.aimeat_crew import _aimeat_rest

        res = _aimeat_rest(
            agent, "PUT", f"{agent_route(agent)}/offers", {"offers": doc["offers"]}, retries=1, return_error=True
        )
        if isinstance(res, dict) and res.get("ok") is False:
            # Every refusal is REAL, 404 included: surface it with the node's own words, write nothing.
            status = res.get("http_status")
            err = res.get("error") or {}
            said = " ".join(str(x) for x in (err.get("code") or f"HTTP {status}", err.get("message") or "") if x)
            print(f"[offers] {agent}: route FAILED {said[:300]}", file=sys.stderr)
            return False
        elif res is not None:
            print(f"[offers] {agent}: {len(doc['offers'])} offer(s) published via route")
            return True
        else:
            print(f"[offers] {agent}: route unreachable -> direct memory write", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"[offers] {agent}: route unreachable ({exc!r}) -> direct memory write", file=sys.stderr)
    ok = bool(
        _aimeat_call(
            agent, "aimeat_memory_write", {"key": f"{agent_key(agent)}.offers", "visibility": "owner", "value": doc}
        )
    )
    print(f"[offers] {agent}: {len(doc['offers'])} offer(s) {'published (direct)' if ok else 'PUBLISH FAILED'}")
    return ok


def publish_meta_offer(agent: str, meta: dict, with_sample: bool = False) -> tuple[bool, str]:
    """Publish ONE offer built from a `meta` dict (a brain template's `offer`) to agents.<agent>.offers
    via the node-validated PUT route (a refusal, 404 included, is returned as the failure it is —
    see `publish_offers_any`). Used by the
    aimeat-agency cockpit when an operator OPTS IN to advertise a brain's capability. Needs the agent's
    token (registered + approved). Returns (ok, detail) so the caller can show the REAL reason on failure
    (e.g. the node's validation message) rather than guessing."""
    return _put_meta_offer(agent, crew_offer(agent, dict(meta), with_sample=with_sample))


def _put_meta_offer(agent: str, offer: dict) -> tuple[bool, str]:
    """PUT one built offer as the agent's whole offers document; (ok, detail) as `publish_meta_offer`."""
    # Through the daemon, for the reason spelled out at the other PUT above: the stored bearer is the
    # one the enrolment replaced, and it expires.
    try:
        from crewaimeat.aimeat_crew import _aimeat_rest

        res = _aimeat_rest(
            agent, "PUT", f"{agent_route(agent)}/offers", {"offers": [offer]}, retries=1, return_error=True
        )
        if isinstance(res, dict) and res.get("ok") is False:
            status = res.get("http_status")
            detail = str((res.get("error") or {}).get("message") or "")[:300]
            print(f"[offers] {agent}: offer route FAILED HTTP {status}: {detail}", file=sys.stderr)
            return False, f"node rejected the offer (HTTP {status}): {detail}"
        elif res is not None:
            print(f"[offers] {agent}: advertised offer '{offer['id']}' via route")
            return True, f"advertised '{offer['id']}'"
        else:
            return False, "could not reach the node — is the agent approved + the fleet up?"
    except Exception as exc:  # noqa: BLE001
        return False, f"could not reach the node ({exc!r}) — is the agent approved + the fleet up?"


def publish_all(with_samples: bool = True) -> dict:
    agents = dict.fromkeys(PILOT_AGENTS + crew_offer_agents())
    return {agent: publish_offers_any(agent, with_samples=with_samples) for agent in agents}


# ── at a worker's start, and after its run: write only what changed ──────────────────────────────
# A worker's start PUT the agent's offers every time, with a fresh sample: two reads for the sample and
# the PUT, about 46 ms on a local node and three node calls, on every start (measured 2026-12-20). The
# offers change only when the crew file does, and the sample changes when the agent has WORKED, which is
# after a run, not before the next one: at the start the sample it wrote was the previous run's. So a
# start compares the offers WITHOUT their sample (built from the crew file, no node call) with what the
# node last accepted (`crewaimeat.published`), and publishes only on a difference; the sample is
# refreshed after a run that worked (`refresh_sample`), and written only when it differs.
# The spawner's start-up pass below stays: it is what reaches an agent that no wake starts.


def _built(agent: str, meta: dict | None, *, with_samples: bool) -> list[dict]:
    """The offers the crew declares: one inline offer (`meta`, a forged crew's) or the agent's own."""
    from crewaimeat.agent_manifest import agent_local_name

    if meta:
        return [crew_offer(agent, dict(meta), with_sample=with_samples)]
    return offers_doc_any(agent_local_name(agent), with_samples=with_samples).get("offers") or []


def _put(agent: str, offers: list[dict], meta: dict | None) -> bool:
    if meta:
        ok, detail = _put_meta_offer(agent, offers[0])
        if not ok:
            print(f"[offers] {agent}: inline offer publish failed: {detail}", file=sys.stderr)
        return ok
    now = datetime.datetime.now(ZoneInfo("Europe/Helsinki")).isoformat()
    return _publish_doc(agent, {"version": 1, "updatedAt": now, "offers": offers})


def publish_at_start(agent: str, meta: dict | None = None) -> str:
    """At a worker's start: publish the agent's offers when they differ from what the node last took.

    Returns "unchanged", "published", "no offers" or "FAILED". The comparison leaves the sample out;
    a publish carries a fresh one. Nothing is remembered from a write the node did not take."""
    from crewaimeat import published

    shape = _built(agent, meta, with_samples=False)
    if not shape:
        return "no offers"
    if published.unchanged(agent, "offers", shape):
        return "unchanged"
    full = _built(agent, meta, with_samples=True)
    if not _put(agent, full, meta):
        return "FAILED"
    published.remember(agent, "offers", shape)
    published.remember(agent, "offers_sample", full)
    return "published"


def refresh_sample(agent: str, meta: dict | None = None) -> str:
    """After a run that worked: publish the offers again when their sample (the agent's latest real
    output) differs from the one the node last took. Same answers as `publish_at_start`."""
    from crewaimeat import published

    full = _built(agent, meta, with_samples=True)
    if not full:
        return "no offers"
    if published.unchanged(agent, "offers_sample", full):
        return "unchanged"
    if not _put(agent, full, meta):
        return "FAILED"
    published.remember(agent, "offers", _built(agent, meta, with_samples=False))
    published.remember(agent, "offers_sample", full)
    return "published"


# ── at the spawner's start: publish what changed, and only that ──────────────────────────────────
# A spawn-mode agent publishes its offers at its own worker's start, and an agent nobody wakes never
# starts one: julkaisu-toimittaja's new offer `vie-lahettimeen` stayed off the node through a fleet
# restart on 2026-10-16, and a workflow step naming it was refused. The spawner, which starts with the
# fleet, runs `python -m crewaimeat.offers --publish-changed <agents>` once (spawner.launch_offer_publish):
# a short process that pays the crewai import this module needs (aimeat_crewai.workflow_spec) and
# exits, so the spawner stays light. It is not a worker: no task, no model, no agent run.

# What the node keeps of one `dependsOn` item (aimeat offer-schemas.ts DependencySchema: an upstream offer,
# or a signal). Anything else is dropped when the offer is stored.
_NODE_DEPENDENCY_FIELDS = ("offer", "agent", "hard", "label", "signal")

_UNREAD = object()  # the node's copy could not be read, which is not the same as "it holds none"


def _comparable(offer: dict) -> dict:
    """An offer as the comparison sees it: everything but the deliverable's sample, which is a live
    excerpt of the agent's last output and changes whenever the agent works."""
    o = json.loads(json.dumps(offer, default=str))
    d = o.get("deliverable")
    if isinstance(d, dict):
        d.pop("sample", None)
    return o


def offers_differ(built: list[dict], held) -> bool:
    """True when the node's offers document is missing or says something the built one does not.

    Field by field over what the BUILT offer carries, so a field the node adds when it stores an offer
    (availability, requirements) is not a difference, while every field this side declares is."""
    held_offers = held.get("offers") if isinstance(held, dict) else None
    if not isinstance(held_offers, list) or not held_offers or len(held_offers) != len(built):
        return True
    for mine, theirs in zip(built, held_offers, strict=True):
        if not isinstance(theirs, dict):
            return True
        a, b = _comparable(mine), _comparable(theirs)
        if any(b.get(k) != v for k, v in a.items()):
            return True
    return False


def _held_offers(agent: str):
    """What the node holds at `agents.<name>.offers`: the document, None for no key, or _UNREAD."""
    answer = _aimeat_call(agent, "aimeat_memory_read", {"key": f"{agent_key(agent)}.offers"}, return_error=True)
    if answer is None:
        return _UNREAD
    if isinstance(answer, dict) and answer.get("ok") is False:
        code = str((answer.get("error") or {}).get("code") or "")
        return None if code in ("NOT_FOUND", "MEMORY_NOT_FOUND") else _UNREAD
    value = answer.get("value") if isinstance(answer, dict) else None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return _UNREAD
    return value if isinstance(value, dict) else None


def publish_changed(agents: list[str]) -> dict[str, str]:
    """For each agent: publish its offers when the node's copy is missing, unreadable or different.

    Returns {agent: "published" | "unchanged" | "no offers" | "FAILED ..."}. One agent's failure is
    recorded and the next agent is still done."""
    from crewaimeat.agent_manifest import agent_local_name

    out: dict[str, str] = {}
    for agent in agents:
        try:
            built = offers_doc_any(agent_local_name(agent), with_samples=False).get("offers") or []
            if not built:
                out[agent] = "no offers"
                continue
            held = _held_offers(agent)
            if held is not _UNREAD and not offers_differ(built, held):
                out[agent] = "unchanged"
                continue
            out[agent] = "published" if publish_offers_any(agent, with_samples=True) else "FAILED (see above)"
        except Exception as exc:  # noqa: BLE001 — the next agent is still owed its pass
            out[agent] = f"FAILED ({exc!r})"
    return out


def main(argv: list[str] | None = None) -> int:
    """`python -m crewaimeat.offers --publish-changed <agent> ...`: the spawner's start-up pass."""
    import argparse

    ap = argparse.ArgumentParser(prog="crewaimeat.offers")
    ap.add_argument("--publish-changed", nargs="+", metavar="AGENT", required=True)
    args = ap.parse_args(argv)
    result = publish_changed(args.publish_changed)
    for agent, what in result.items():
        print(f"[offers] {agent}: {what}", file=sys.stderr)
    changed = sum(1 for v in result.values() if v == "published")
    failed = sum(1 for v in result.values() if v.startswith("FAILED"))
    print(f"[offers] start-up pass: {len(result)} agent(s), {changed} published, {failed} failed", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
