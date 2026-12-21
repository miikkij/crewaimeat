"""crewaimeat.memory_update: a read-modify-write under the node's version lock (suositus 11, osa B).

The live proof against a real node is tests/test_memory_version_live.py; these pin every branch of the
helper with a node double that answers the shapes measured there (a read carries `version`; a missing
key is NOT_FOUND; a moved key is VERSION_CONFLICT; a refusal's envelope has the protocol's "v1" under
`version`).
"""

from __future__ import annotations

import pytest

from crewaimeat import memory_update
from crewaimeat.memory_update import ATTEMPTS, MemoryUpdateFailed, update_key


def _err(code: str, message: str = "") -> dict:
    return {"ok": False, "version": "v1", "error": {"code": code, "message": message}}


class Node:
    """One key with a version. `moves` other writers land just before this writer's next writes."""

    def __init__(self, value=None, version: int = 0, moves: int = 0, write_answer=None, read_answer=None):
        self.value, self.version, self.moves = value, version, moves
        self.write_answer, self.read_answer = write_answer, read_answer
        self.writes: list[dict] = []

    def call(self, agent, tool, payload, **kw):  # noqa: ANN001, ANN003
        assert kw.get("return_error") is True
        if tool == "aimeat_memory_read":
            if self.read_answer is not None:
                return self.read_answer
            if self.version == 0:
                return _err("NOT_FOUND", f"Memory key not found: {payload['key']}")
            return {"key": payload["key"], "value": self.value, "version": self.version}
        assert tool == "aimeat_memory_write"
        self.writes.append(payload)
        if self.write_answer is not None:
            return self.write_answer
        if self.moves:
            self.moves -= 1
            self.value, self.version = (self.value or []) + ["other"], self.version + 1
        if payload["expected_version"] != self.version:
            return _err("VERSION_CONFLICT", f"at version {self.version}")
        self.value, self.version = payload["value"], self.version + 1
        return {"ok": True, "key": payload["key"], "version": self.version}


@pytest.fixture
def node(monkeypatch):
    def make(**kw):
        n = Node(**kw)
        monkeypatch.setattr(memory_update, "_aimeat_call", n.call)
        return n

    return make


def test_a_missing_key_is_created_with_expected_version_zero(node):
    n = node()
    assert update_key("a", "k", lambda cur: (cur or []) + ["mine"], visibility="public") == ["mine"]
    assert n.writes[0]["expected_version"] == 0 and n.version == 1


def test_a_key_that_moved_is_read_again_and_keeps_the_other_writer_s_change(node):
    n = node(value=["first"], version=3, moves=1)
    out = update_key("a", "k", lambda cur: cur + ["mine"], visibility="owner")
    assert out == ["first", "other", "mine"], "the change is made again on what the other writer left"
    assert [w["expected_version"] for w in n.writes] == [3, 4]
    assert n.value == out


def test_a_key_that_moves_under_every_attempt_raises_and_writes_nothing_more(node):
    n = node(value=[], version=1, moves=ATTEMPTS)
    with pytest.raises(MemoryUpdateFailed, match=f"changed under every one of {ATTEMPTS} attempts"):
        update_key("a", "k", lambda cur: cur + ["mine"], visibility="owner")
    assert len(n.writes) == ATTEMPTS and "mine" not in n.value


def test_another_refusal_is_raised_in_the_node_s_words(node):
    node(value=[], version=1, write_answer=_err("FORBIDDEN", "missing memory:write"))
    with pytest.raises(MemoryUpdateFailed, match="FORBIDDEN: missing memory:write"):
        update_key("a", "k", lambda cur: cur, visibility="owner")


def test_a_read_that_got_no_answer_is_not_taken_for_an_empty_key(node, monkeypatch):
    n = node()

    def call(agent, tool, payload, **kw):  # noqa: ANN001, ANN003
        return None if tool == "aimeat_memory_read" else n.call(agent, tool, payload, **kw)

    monkeypatch.setattr(memory_update, "_aimeat_call", call)
    with pytest.raises(MemoryUpdateFailed, match="got no answer, so it was not written over"):
        update_key("a", "k", lambda cur: ["mine"], visibility="owner")
    assert n.writes == []


def test_a_refused_read_is_raised_and_nothing_is_written(node):
    n = node(read_answer=_err("FORBIDDEN", "no memory:read"))
    with pytest.raises(MemoryUpdateFailed, match="Reading k failed: FORBIDDEN"):
        update_key("a", "k", lambda cur: ["mine"], visibility="owner")
    assert n.writes == []


def test_a_read_without_a_record_version_is_refused(node):
    n = node(read_answer={"key": "k", "value": [], "version": "v1"})
    with pytest.raises(MemoryUpdateFailed, match="without a record version"):
        update_key("a", "k", lambda cur: ["mine"], visibility="owner")
    assert n.writes == []


def test_a_write_with_no_answer_is_not_reported_as_written(node, monkeypatch):
    n = node(value=[], version=1)

    def call(agent, tool, payload, **kw):  # noqa: ANN001, ANN003
        return None if tool == "aimeat_memory_write" else n.call(agent, tool, payload, **kw)

    monkeypatch.setattr(memory_update, "_aimeat_call", call)
    with pytest.raises(MemoryUpdateFailed, match="got no answer from the node"):
        update_key("a", "k", lambda cur: ["mine"], visibility="owner")


def test_the_front_page_tools_report_a_failed_update_as_failed(monkeypatch):
    """index_frontpage answers FAILED with the reason; it never says OK for an index it did not write."""
    from crewaimeat import memory_tools

    def refuse(*a, **k):  # noqa: ANN002, ANN003
        raise MemoryUpdateFailed("newspaper.frontpage changed under every one of 5 attempts")

    monkeypatch.setattr(memory_tools, "update_key", refuse)
    tool = {t.name: t for t in memory_tools.make_memory_tools("e")}["index_frontpage"]
    out = tool.run(entries_json='[{"gaii": "g", "key": "news.2026-12-19.evening.editorial"}]')
    assert out.startswith("FAILED to write the front-page index") and "5 attempts" in out
