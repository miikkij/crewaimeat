"""The Morning Brief agent face: the daily sync writes the app's current name, not the old one.

The app aamukatsaus.html was renamed Morning Brief on 3.12.2026 and the face was set by hand; the
sync rewrites the whole record every morning, so the name has to live here or the old title returns.
"""

from __future__ import annotations

from crewaimeat import share_public


def test_face_carries_the_new_name_and_address(monkeypatch):
    writes = []

    def fake_call(agent, tool, args, **_kw):
        writes.append((agent, tool, args))
        return {"ok": True}

    monkeypatch.setattr(share_public, "_aimeat_call", fake_call)
    pulse = {"edition": {"date": "2026-12-03", "edition": "morning"}, "spend": {"totals": {"calls": 1}}}
    queue = {"items": [], "backlog": {"drafts_expired": 0, "posted_total": 0}}

    assert share_public._agent_face({}, pulse, queue) is True
    (agent, tool, args) = writes[-1]
    assert tool == "aimeat_memory_write"
    assert args["key"] == "apps.aamukatsaus.html.agentface"
    assert args["visibility"] == "public" and args["owner_scope"] is True
    face = args["value"]
    assert face.splitlines()[0] == "# Morning Brief"
    assert "https://morning-brief.apps.aimeat.io/" in face
    assert "https://aamukatsaus.apps.aimeat.io/ still works" in face
    assert "# Aamukatsaus" not in face
    assert "—" not in face
