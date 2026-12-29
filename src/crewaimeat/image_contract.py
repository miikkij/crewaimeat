"""image-scout: a DETERMINISTIC workspace-contract that turns image briefs into moodboards.

Contract:
  inputs : `moodboard-request` (records) — trigger: status == 'requested'
             { id, brief(required), n_images?(default 6, max 12), mode?('moodboard'|'upload-only'),
               status, requested_by?, result_ref?, error? }
  outputs: `moodboard` (DOCUMENT) — a gallery page (id = mood-<request id>): one section per image
             with the image itself (public storage URL), a vision-model description, style/color/tag
             metadata and the source link. 'upload-only' skips the document and just stores the images.
  lifecycle: requested -> in-progress (claim) -> done (+result_ref) | failed (+error)

Pipeline (plain code, per the canon — the LLM only looks at pictures):
  SearXNG image search (categories=images) -> download with guards (content-type, size caps,
  sha-256 dedup) -> vision metadata (qwen-vl via OpenRouter: subject/description/style/colors/tags
  + relevance) -> keep the top n by relevance -> upload to agent storage (visibility=public, so the
  document renders for every viewer via GET /v1/pub/<gaii>/<key>) -> write the moodboard document.

All use is INTERNAL (reference/moodboard); the agent never posts anywhere external. Uploads use
the PRESIGNED flow (POST /v1/storage mode='presigned' -> PUT raw bytes to the upload_url): the
binary never travels base64 through MCP or the tunnel — that is what the API is for. (The
aimeat_storage_upload shell-tool mapping is broken anyway: sends `content` where the route wants
`data`, drops `visibility`, no presigned mode — reported to the AIMEAT dev.)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import urllib.parse

import requests
from crewai.tools import tool

from crewaimeat import public_net
from crewaimeat.aimeat_crew import _aimeat_call, today_local
from crewaimeat.contract_workspaces import contract_pairs
from crewaimeat.ledger_report import report_llm_usage
from crewaimeat.web_source import Hits, not_searched, search
from crewaimeat.workspace_tools import read_workspace_objects

AGENT = "image-scout"
IN_SPACE, IN_NS = "moodboard-request", "shared.moodboard_requests"
OUT_SPACE, OUT_NS = "moodboard", "shared.moodboards"  # a DOCUMENT space

# Machine-readable contract declaration (§2) — what adopt-contract provisions into a workspace.
CONTRACT = {
    "id": "moodboard",
    "spaces": [
        {
            "space": IN_SPACE,
            "namespace": IN_NS,
            "mode": "records",
            "schema": {
                "type": "object",
                "required": ["id", "brief", "status"],
                "properties": {
                    "id": {"type": "string"},
                    "brief": {"type": "string"},
                    "n_images": {"type": "integer"},
                    "mode": {"type": "string", "enum": ["moodboard", "upload-only"]},
                    "requested_by": {"type": "string"},
                    "result_ref": {"type": "string"},
                    "error": {"type": "string"},
                    "status": {"type": "string", "enum": ["requested", "in-progress", "done", "failed"]},
                },
            },
        },
        {"space": OUT_SPACE, "namespace": OUT_NS, "mode": "document"},
    ],
}

_DEFAULT_VISION_MODEL = "qwen/qwen3-vl-30b-a3b-instruct"  # same default as browser_tool
_MAX_IMAGE_BYTES = 8 * 1024 * 1024  # sane moodboard cap (binary PUTs go straight to the node)
_MIN_IMAGE_BYTES = 5 * 1024  # skip icons/trackers
_IMAGE_MIMES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}

# Runaway guard (canon rule 5): ids handled THIS run; the OUTPUT-dedup below is the primary,
# restart-surviving guard.
_PROCESSED: set[str] = set()

_GAII_CACHE: dict[str, str] = {}


def _call(tool_name: str, payload: dict):
    return _aimeat_call(AGENT, tool_name, payload)


def _member_workspaces() -> list[tuple[str, str]]:
    """Workspaces this agent serves: those whose manifest declares the contract's spaces."""
    return contract_pairs(AGENT, CONTRACT)


def _own_gaii() -> str | None:
    """This agent's GAII (for /v1/pub/<gaii>/<key> URLs). Discovered once via agents_list."""
    if AGENT in _GAII_CACHE:
        return _GAII_CACHE[AGENT]
    data = _call("aimeat_agents_list", {}) or {}
    for a in data.get("agents") or []:
        if a.get("name") == AGENT and a.get("gaii"):
            _GAII_CACHE[AGENT] = a["gaii"]
            return a["gaii"]
    return None


def _searxng_images(query: str, n: int) -> Hits:
    """SearXNG image search -> [{img_src, url(source page), title}]; `not_searched` when it was not made."""
    found = search(query, 200, categories="images", timeout=20)
    out = Hits()
    out.not_searched = found.not_searched
    for it in found:
        src = it.get("img_src") or ""
        if src.startswith("http"):
            out.append({"img_src": src, "url": it.get("url") or src, "title": it.get("title") or ""})
        if len(out) >= n:
            break
    return out


def _download_image(url: str) -> tuple[bytes, str] | None:
    """Fetch one image with guards: public address on every hop (a search result chose it), image/*
    content-type, known format, size window. (bytes, mime)."""
    try:
        with public_net.session() as http:
            r = http.get(url, timeout=25, headers={"User-Agent": "Mozilla/5.0 (image-scout)"})
        mime = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if mime not in _IMAGE_MIMES:
            return None
        b = r.content
        if not (_MIN_IMAGE_BYTES <= len(b) <= _MAX_IMAGE_BYTES):
            return None
        return b, mime
    except Exception:  # noqa: BLE001
        return None


def _vision_meta(image: bytes, mime: str, brief: str, *, agent: str | None = None) -> dict | None:
    """Describe one image with the vision model -> {subject, description, style, colors, tags,
    relevance(0-10)}. Same OpenRouter wiring as browser_tool's screenshot describe.
    `agent` attributes the direct call to the ledger; pass it EXPLICITLY on the record/idle paths
    (on_record, postman's day-image) where no crew kickoff has set the usage_run contextvar."""
    from crewaimeat import node_ai

    who = agent or AGENT
    route = node_ai.road(who)
    if route == node_ai.NONE:
        print(f"[{AGENT}] {node_ai.no_route('vision describe', who)}", file=sys.stderr)
        return None
    model = os.getenv("VISION_MODEL", _DEFAULT_VISION_MODEL).removeprefix("openrouter/")
    data_uri = f"data:{mime};base64," + base64.b64encode(image).decode()
    prompt = (
        f'The moodboard brief is: "{brief}".\n'
        "Look at the image and answer with STRICT JSON only (no prose, no code fence):\n"
        '{"subject": "<3-8 words>", "description": "<1-2 factual sentences>", '
        '"style": "<visual style>", "colors": ["<dominant>", "..."], '
        '"tags": ["<5-8 short tags>"], "relevance": <0-10 fit to the brief>}'
    )
    if route == node_ai.NODE:
        # The node picks its vision model and its key pays; nothing here names a model.
        try:
            text = node_ai.complete_with_images(who, prompt, [data_uri]).strip()
        except node_ai.NodeAiError as exc:
            print(f"[{AGENT}] vision describe on the node failed: {exc}", file=sys.stderr)
            return None
        return _parse_vision_meta(text)
    api_key = os.getenv("OPENROUTER_API_KEY")
    try:
        r = requests.post(
            os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": data_uri}},
                        ],
                    }
                ],
                # No max_tokens. The answer here IS small — a few hundred characters of JSON — but a
                # cap sized for the answer is what silences a model that thinks first: the thinking
                # comes out of the same budget, and the caller sees an empty reply with no error.
                # Authoritative cost for the ledger (this direct call bypasses CrewAI's hook).
                "usage": {"include": True},
            },
            timeout=90,
        )
        resp_json = r.json()
        report_llm_usage(model, resp_json.get("usage"), agent=agent)
        text = (resp_json["choices"][0]["message"]["content"] or "").strip()
        return _parse_vision_meta(text)
    except Exception as exc:  # noqa: BLE001
        print(f"[{AGENT}] vision describe failed: {exc!r}", file=sys.stderr)
        return None


def _parse_vision_meta(text: str) -> dict | None:
    """The vision model's JSON answer -> the meta dict, or None when it carries no subject."""
    try:
        m = re.search(r"\{.*\}", text or "", re.DOTALL)
        meta = json.loads(m.group(0)) if m else None
        if isinstance(meta, dict) and meta.get("subject"):
            meta["relevance"] = max(0, min(10, int(meta.get("relevance") or 0)))
            return meta
    except (ValueError, TypeError) as exc:
        print(f"[{AGENT}] vision describe answered something that is not its JSON: {exc!r}", file=sys.stderr)
    return None


def _upload_public(key: str, image: bytes, mime: str) -> bool:
    """Upload to this agent's storage with visibility=public, the PRESIGNED way (binary stays
    binary — never base64 through MCP/the tunnel):

      1. POST /v1/storage {key, mime_type, visibility, mode:'presigned'} — small JSON, fine over
         the loopback proxy (direct REST with the agent token as the no-daemon fallback).
      2. PUT the raw bytes to the returned upload_url — the token IS the capability, the body
         goes straight to the node as binary."""
    presign = {"key": key, "mime_type": mime, "visibility": "public", "mode": "presigned"}
    try:
        from crewaimeat.aimeat_crew import _aimeat_request

        r = _aimeat_request(AGENT, "POST", "/v1/storage", json=presign, timeout=60)
        upload_url = ((r.json() or {}).get("data") or {}).get("upload_url") if r.status_code == 200 else None
        if not upload_url:
            print(f"[{AGENT}] presign {key} failed: HTTP {r.status_code} {r.text[:160]}", file=sys.stderr)
            return False
        put = requests.put(upload_url, data=image, headers={"Content-Type": mime}, timeout=180)
        return put.status_code in (200, 201)
    except Exception as exc:  # noqa: BLE001
        print(f"[{AGENT}] upload {key} failed: {exc!r}", file=sys.stderr)
        return False


def _pub_url(gaii: str, key: str) -> str | None:
    """The link a PERSON opens in the moodboard: the place's public address in front
    (crewaimeat.public_url), never the crew's own loopback connection. None when none is known."""
    from crewaimeat.public_url import person_link

    return person_link(f"/v1/pub/{urllib.parse.quote(gaii, safe='')}/{key}", AGENT)


def build_moodboard(rid: str, brief: str, n_images: int = 6) -> tuple[list[dict], str | None]:
    """Search -> download -> vision -> top-n -> upload. Returns (kept_items, error)."""
    gaii = _own_gaii()
    if not gaii:
        return [], "could not resolve this agent's GAII for public image URLs"
    candidates = _searxng_images(brief, n_images * 3)
    if not candidates:
        return [], not_searched(candidates) or "image search found nothing for this brief"
    seen_hashes: set[str] = set()
    rated: list[dict] = []
    for c in candidates:
        if len(rated) >= n_images * 2:  # enough rated candidates to choose from
            break
        got = _download_image(c["img_src"])
        if not got:
            continue
        image, mime = got
        h = hashlib.sha256(image).hexdigest()
        if h in seen_hashes:
            continue
        seen_hashes.add(h)
        meta = _vision_meta(image, mime, brief, agent=AGENT)
        if not meta:
            continue
        rated.append({**c, "image": image, "mime": mime, "hash": h, "meta": meta})
    rated.sort(key=lambda x: x["meta"]["relevance"], reverse=True)
    kept = []
    for i, item in enumerate(rated[:n_images], start=1):
        key = f"moodboards/{rid}/{i:02d}-{item['hash'][:8]}.{_IMAGE_MIMES[item['mime']]}"
        if not _upload_public(key, item["image"], item["mime"]):
            continue
        pub = _pub_url(gaii, key)
        if not pub:
            from crewaimeat.public_url import NO_PUBLIC_ADDRESS

            return [], f"the images are stored under moodboards/{rid}/, but {NO_PUBLIC_ADDRESS}"
        kept.append({**{k: item[k] for k in ("url", "title", "meta")}, "pub": pub})
    if not kept:
        return [], "no image survived download/vision/upload"
    return kept, None


def _moodboard_markdown(brief: str, items: list[dict], today: str) -> str:
    head = (
        f"*{len(items)} images · curated by image-scout · {today} · internal reference use only "
        f"(sourced from the open web)*\n"
    )
    parts = [head]
    for i, it in enumerate(items, start=1):
        m = it["meta"]
        parts.append(
            f"## {i} · {m.get('subject', 'Untitled')}\n\n"
            f"![{m.get('subject', '')}]({it['pub']})\n\n"
            f"{m.get('description', '')}\n\n"
            f"**Style:** {m.get('style', '?')} · **Colors:** {', '.join(m.get('colors') or [])} · "
            f"**Tags:** {', '.join(m.get('tags') or [])}\n\n"
            f"Source: {it['url']} · relevance {m.get('relevance')}/10\n"
        )
    return "\n".join(parts)


def _advance(oid: str, wid: str, req: dict, **changes) -> None:
    rec = {k: v for k, v in {**req, **changes}.items() if not k.startswith("_")}
    if _call(
        "aimeat_workspace_write", {"organism_id": oid, "ws": wid, "space": IN_SPACE, "id": rec["id"], "value": rec}
    ):
        _call("aimeat_workspace_publish", {"organism_id": oid, "ws": wid, "namespace": IN_NS, "id": rec["id"]})


def process_moodboards(max_items: int = 2, targets: list[tuple[str, str]] | None = None) -> dict:
    """Fulfil pending `moodboard-request` records across the agent's member workspaces.

    Deterministic: discover -> claim -> search/download/vision/upload -> write the moodboard
    document -> advance. Bounded (max_items per pass — images are heavy); output-dedup settles a
    request whose document already exists. Returns counts."""
    pairs = targets if targets is not None else _member_workspaces()
    if targets is None:  # gate the discovery path on engagements (0.14.0 gates only the push path)
        from crewaimeat.engagements import engaged_pairs

        pairs = engaged_pairs(AGENT, pairs, contract=CONTRACT["id"])
    today = today_local()
    processed = failed = 0
    for oid, wid in pairs:
        if processed + failed >= max_items:
            break
        data = read_workspace_objects(_call, oid, wid, spaces=(IN_SPACE, OUT_SPACE))
        if not data or data.get("manifest") is None:
            continue
        reqs = (data.get("objects", {}) or {}).get(IN_SPACE) or []
        existing = {r.get("id") for r in ((data.get("objects", {}) or {}).get(OUT_SPACE) or [])}
        for req in reqs:
            rid = req.get("id")
            if req.get("status") != "requested" or not rid:
                continue
            if rid in _PROCESSED:  # per-run guard against a stale 'requested' read
                continue
            if f"mood-{rid}" in existing:  # output-dedup: already fulfilled -> settle
                _PROCESSED.add(rid)
                _advance(oid, wid, req, status="done", result_ref=f"mood-{rid}")
                continue
            if processed + failed >= max_items:
                break
            _PROCESSED.add(rid)
            _advance(oid, wid, req, status="in-progress")  # CLAIM
            n = max(1, min(12, int(req.get("n_images") or 6)))
            items, err = build_moodboard(rid, req.get("brief", ""), n)
            if err:
                _advance(oid, wid, req, status="failed", error=err[:300])
                failed += 1
                print(f"[{AGENT}] moodboard FAILED for {rid}: {err}", file=sys.stderr)
                continue
            if (req.get("mode") or "moodboard") == "upload-only":
                keys = "\n".join(f"- {it['pub']}" for it in items)
                _advance(oid, wid, req, status="done", result_ref=f"{len(items)} images uploaded:\n{keys}"[:900])
                processed += 1
                continue
            out_id = f"mood-{rid}"
            title = f"Moodboard · {(req.get('brief') or '').strip()[:70]}"
            wrote = _call(
                "aimeat_workspace_write",
                {
                    "organism_id": oid,
                    "ws": wid,
                    "space": OUT_SPACE,
                    "id": out_id,
                    "value": {"title": title, "markdown": _moodboard_markdown(req.get("brief", ""), items, today)},
                },
            )
            pub = (
                _call("aimeat_workspace_publish", {"organism_id": oid, "ws": wid, "namespace": OUT_NS, "id": out_id})
                if wrote
                else None
            )
            if wrote and pub:
                _advance(oid, wid, req, status="done", result_ref=out_id)
                processed += 1
            else:
                _advance(oid, wid, req, status="failed", error="moodboard write failed")
                failed += 1
    return {"processed": processed, "failed": failed}


def make_image_tools(agent_name: str) -> list:
    """The single contract-processing tool: fulfil moodboard-requests; never posts externally."""

    @tool("process_moodboards")
    def _process(max_items: int = 2) -> str:
        """Fulfil pending `moodboard-request` records in the workspaces this agent belongs to:
        search images for the brief (SearXNG), analyse each with a vision model (subject, style,
        colors, tags, relevance), upload the best to storage and write a `moodboard` document with
        the images embedded. Deterministic; internal use only. Returns the counts."""
        res = process_moodboards(max_items=max_items)
        return f"image-scout: processed {res['processed']} request(s), {res['failed']} failed."

    return [_process]
