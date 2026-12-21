"""The deliverable write keeps the shape the node's workplace step reads (suositus 11, osa C).

When the owner names a workplace for an agent, the node shares each completed task's result records
with that workspace (aimeat-protocol services/agent/workplace.ts, shareFinishedWork). It finds them by
the completion's `deliverable_key` and by the tag `task:<id>`, and it widens only a record that is
private or owner-only. tests/test_workplace_live.py proves the whole road on a real node; this guards
the write in CI, where that test skips. The completion's `deliverable_key` is guarded in
tests/test_run_refusals.py.
"""

from __future__ import annotations


def test_the_deliverable_is_written_owner_only_and_tagged_with_its_task(monkeypatch):
    import crewaimeat.aimeat_crew as ac

    calls: list = []
    monkeypatch.setattr(ac, "_aimeat_call", lambda agent, tool, payload: calls.append((tool, payload)) or {"ok": True})

    class _Out:
        raw = "the result"

    ac._make_publish_cb("jakaja", "crews.jakaja.t1", task_id="t1-abc")(_Out())

    [write] = [p for (t, p) in calls if t == "aimeat_memory_write" and p["key"] == "crews.jakaja.t1"]
    # A public record is left as the agent wrote it, so a wider level here would keep the result out of
    # the workspace the owner chose (and show it to everybody instead).
    assert write["visibility"] in ("private", "owner")
    assert "task:t1-abc" in write["tags"]
