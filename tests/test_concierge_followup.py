"""The concierge follow-up of 2026-10-02: a declined request is not done, the verify report stays out of
the deliverable, and a crew definition can WRITE the owner's workspace.

The brief (aimeat-commercial docs/prompt-for-crewfive-concierge.md items 2 and 3, and the Yrittajan
peruspaketti CRM agent of aimeat-apps bundles/BUNDLE-AGENTS.md). The same three against a real node are
in test_concierge_followup_live.py.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from crewaimeat import decline, workspace_tools
from crewaimeat.lifecycle import LifecycleCallbacks
from crewaimeat.verify_report import report_message, split_verify


@pytest.fixture(autouse=True)
def _owner_default_is_not_the_node(monkeypatch):
    """The owner's default road is read from the node; offline it is the machine road unless a test says."""
    monkeypatch.setattr("crewaimeat.llm_choice.default_is_node_road", lambda agent_name: False)


# ── 1. a declined request ends as declined, not done ────────────────────────────────────────


class Recorder:
    def __init__(self, answer=...):
        self.calls: list[tuple[str, dict]] = []
        self.answer = {"ok": True} if answer is ... else answer  # Recorder(None): the node did not answer

    def __call__(self, agent_name, tool, payload, **kw):
        self.calls.append((tool, payload))
        return self.answer

    def tools(self):
        return [t for t, _ in self.calls]


def _callbacks(rec, refusals=None, todos=None):
    return LifecycleCallbacks(
        call=rec,
        eval_ctx=lambda info: None,
        mark_todos_done=lambda agent, tid: (todos if todos is not None else []).append(tid),
        deliverable_keys={},
        refusals=refusals,
    )


@pytest.fixture(autouse=True)
def _no_leftover_declines():
    decline._DECLINED.clear()
    yield
    decline._DECLINED.clear()


def test_a_declined_task_ends_as_declined_with_its_reason_and_not_completed():
    rec, todos = Recorder(), []
    decline.note_declined("t1", "I have no tool that writes to the CRM. The CADENCE agent can.")
    _callbacks(rec, todos=todos).complete_callback("concierge", "t1", mem_key="crews.concierge.t1")(None)

    assert rec.tools() == ["aimeat_task_decline"], "the node's own end, never a completion or a failure"
    reason = rec.calls[0][1]["reason"]
    assert "I have no tool that writes to the CRM" in reason and "The CADENCE agent can" in reason
    assert "crews.concierge.t1" in reason, "the person can find the full reply"
    assert not reason.startswith("Declined:"), "the node's status says it; the reason is only the why"
    assert todos == [], "its todos are not marked done either"


class PerTool:
    """A node that answers each tool its own way: an envelope, data, or None (no answer)."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls: list[tuple[str, dict, dict]] = []

    def __call__(self, agent_name, tool, payload, **kw):
        self.calls.append((tool, payload, kw))
        return self.answers.get(tool, {"ok": True})

    def tools(self):
        return [t for t, _, _ in self.calls]


@pytest.mark.parametrize(
    "code, who",
    [("NOT_FOUND", "a node without POST .../decline"), ("UNKNOWN_TOOL", "a connector without the tool")],
)
def test_a_node_or_connector_without_decline_gets_the_old_end(code, who):
    node = PerTool(aimeat_task_decline={"ok": False, "error": {"code": code, "message": "?"}, "http_status": 404})
    decline.note_declined("t1", "Not mine to do.")
    _callbacks(node).complete_callback("concierge", "t1", mem_key="crews.concierge.t1")(None)

    assert node.tools() == ["aimeat_task_decline", "aimeat_task_fail"], who
    assert node.calls[0][2].get("return_error") is True, "the decline's refusal is read, not swallowed"
    msg = node.calls[1][1]["message"]
    assert msg.startswith("Declined:") and "Not mine to do" in msg and "crews.concierge.t1" in msg


def test_a_decline_whose_answer_never_arrived_gets_the_old_end():
    node = PerTool(aimeat_task_decline=None)
    decline.note_declined("t1", "Not mine to do.")
    _callbacks(node).complete_callback("concierge", "t1")(None)
    assert node.tools() == ["aimeat_task_decline", "aimeat_task_fail"]


def test_a_decline_the_node_refuses_for_this_task_is_raised_in_its_words_and_not_failed_instead():
    refusal = {
        "code": "INVALID_STATE",
        "message": "Only queued, active or stalled tasks can be declined (current: done)",
    }
    node = PerTool(aimeat_task_decline={"ok": False, "error": refusal, "http_status": 409})
    decline.note_declined("t1", "Not mine to do.")
    with pytest.raises(decline.DeclineNotRecorded, match="INVALID_STATE.*current: done"):
        _callbacks(node).complete_callback("concierge", "t1")(None)
    assert node.tools() == ["aimeat_task_decline"], "failing it would be refused the same way"


def test_a_long_reason_is_cut_to_the_node_s_limit_and_keeps_where_the_full_reply_is():
    text = decline.decline_reason("x" * 5000, "crews.concierge.t1", " The node could not be asked.")
    assert len(text) <= decline.DECLINE_REASON_MAX
    assert text.endswith("The full reply is in memory at crews.concierge.t1. The node could not be asked.")
    assert decline.decline_reason("Short.", None) == "The request was not carried out. Short."


def test_a_task_nobody_declined_completes_as_before():
    rec = Recorder()
    _callbacks(rec).complete_callback("concierge", "t1", mem_key="k")(None)
    assert rec.tools() == ["aimeat_task_complete"]


def test_a_refusal_by_the_node_wins_over_a_decline_and_the_decline_is_cleared():
    rec = Recorder()
    decline.note_declined("t1", "I could not write it.")
    refused = [{"call": "POST /v1/organisms/o/publish", "needed": ["organism:write"]}]
    _callbacks(rec, refusals=lambda a, s: refused).complete_callback(
        "concierge", "t1", since="2026-10-02T00:00:00.000Z"
    )(None)
    assert rec.tools() == ["aimeat_task_fail"]
    assert "organism:write" in rec.calls[0][1]["message"], "the more fundamental reason is the one named"
    assert decline.take_declined("t1") is None, "and nothing is carried to the next run"


def test_a_decline_the_node_does_not_take_fails_loudly():
    with pytest.raises(RuntimeError, match="Declining task t1 failed"):
        decline.note_declined("t1", "no")
        _callbacks(Recorder(answer=None)).complete_callback("concierge", "t1")(None)


def test_the_decline_tool_records_against_its_own_task_only():
    tool = decline.make_decline_tool("concierge", "t1")
    out = tool.run(reason="Not mine to do.")
    assert "declined" in out
    assert decline.take_declined("t1") == "Not mine to do."
    assert decline.take_declined("t1") is None, "taken once"

    no_task = decline.make_decline_tool("concierge", None)
    no_task.run(reason="whatever")
    assert decline._DECLINED == {}, "a run without a task has nothing to mark"


def test_the_first_reason_stands():
    decline.note_declined("t1", "first")
    decline.note_declined("t1", "second")
    assert decline.take_declined("t1") == "first"


def test_a_crew_definition_gets_decline_bound_to_the_run_s_task():
    from crewaimeat.crew_def import TOOL_PURPOSES, resolve_tool, validate_crew_doc

    [tool] = resolve_tool("decline")("crm", SimpleNamespace(task={"id": "t9"}))
    assert tool.name == "decline_request"
    tool.run(reason="That is LAHETIN's work.")
    assert decline.take_declined("t9") == "That is LAHETIN's work."
    assert "decline" in TOOL_PURPOSES
    doc = {
        "agent_name": "crm",
        "agents": [{"role": "Clerk", "goal": "g", "backstory": "b", "tools": ["workspace_write", "decline"]}],
        "tasks": [{"id": "run", "agent": "Clerk", "description": "Do {{ctx.prompt}}", "expected_output": "x"}],
    }
    assert validate_crew_doc(doc) == []


@pytest.fixture
def concierge():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "crews" / "concierge_crew.py"
    spec = importlib.util.spec_from_file_location("concierge_crew_followup", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_concierge_can_decline_an_assigned_task(concierge):
    from crewaimeat.aimeat_crew import BuildContext

    ctx = BuildContext(task={"id": "t5"}, prompt="Add a contact to the CRM", llm="gpt-4o-mini", today="2026-10-02")
    [agent], [task] = concierge.build_domain(ctx)
    assert "decline_request" in [t.name for t in agent.tools]
    assert "decline_request" in task.description
    assert "Proposing an agent for it IS doing it" in task.description, "a proposal is not a refusal"


def test_a_direct_message_has_no_list_to_decline_on(concierge):
    task = concierge._task("Add a contact to the CRM", "", None, "2026-10-02")
    assert "decline_request" not in task.description
    names = [t.name for t in concierge._concierge_tools({"attachments": []}, ask_to="u", ask_conv="c")]
    assert "decline_request" not in names


def test_every_proposed_agent_can_decline():
    from crewaimeat.concierge_propose import build_crew_def

    d = build_crew_def(
        name="morning-deals",
        display_name="Morning deals",
        purpose="Reads the open deals.",
        instructions="Read them.",
        tools=["workspace"],
        workspace=None,
        delivers="",
    )
    assert d["agents"][0]["tools"] == ["workspace", "decline"]
    assert "decline_request" in d["agents"][0]["backstory"]


# ── 2. the verify report stays out of the deliverable ───────────────────────────────────────

MEASURED = (
    "Acme Oy offers bookkeeping for small firms.\n\n"
    "Our service is GDPR compliant [unverified: not in sources] and costs 49 EUR a month.\n\n"
    "---\n"
    "Verify: faithfulness | score=1 | unsupported=1 | GDPR claim not found in sources\n"
)


def test_the_measured_deliverable_comes_out_clean_and_the_report_is_kept():
    body, report = split_verify(MEASURED)
    assert "Verify:" not in body and "[unverified" not in body
    assert body.startswith("Acme Oy offers bookkeeping") and "costs 49 EUR a month." in body
    assert not body.rstrip().endswith("---"), "the rule before the verdict goes with it"
    assert report["score"] == 1 and report["unsupported"] == 1
    assert "GDPR claim not found in sources" in report["verdict"]
    assert report["flagged"] == ["Our service is GDPR compliant [unverified: not in sources] and costs 49 EUR a month."]
    assert "1 line(s) carried an [unverified] mark" in report_message(report)


@pytest.mark.parametrize(
    "line",
    [
        "Verify: pass",
        "Verify: fixed - added the missing date",
        "**Verify: faithfulness | score=5 | unsupported=0 | all supported**",
        "- Verify: pass",
        "`Verify: pass`",
    ],
)
def test_every_verdict_shape_the_reviewer_writes_is_taken_out(line):
    body, report = split_verify(f"The answer.\n\n{line}\n")
    assert body.strip() == "The answer."
    assert report and report["verdict"]


def test_a_deliverable_s_own_verify_line_is_left_alone():
    text = "Checklist:\n- Verify: the door is locked\n- Leave"
    assert split_verify(text) == (text, None)


def test_text_without_a_report_is_untouched():
    assert split_verify("Plain answer.") == ("Plain answer.", None)
    assert split_verify("") == ("", None)


def test_a_trailing_rule_goes_with_the_verdict_and_a_tab_tail_cannot_stall_the_clean():
    # CodeQL py/redos: the old trailing-rule pattern backtracked exponentially on "\n" + many "\t\n".
    import time

    from crewaimeat.verify_report import split_provenance

    assert split_verify("Answer.\n\n --- \t\nVerify: pass\n") == (
        "Answer.\n",
        {
            "verdict": "Verify: pass",
            "score": None,
            "unsupported": None,
            "flagged": [],
        },
    )
    hostile = "Answer.\n" + "\t\n" * 5000 + "x"
    started = time.perf_counter()
    split_verify(hostile + "\nVerify: pass")
    split_provenance(hostile + "\nai_provenance: ai-generated")
    assert time.perf_counter() - started < 2


def test_the_published_deliverable_is_the_clean_one_and_the_crew_s_cleaner_still_runs():
    from crewaimeat.aimeat_crew import _for_the_reader

    rec = Recorder()
    cb = _callbacks(rec).publish_callback(
        "concierge", "crews.concierge.t1", task_id="t1", clean=_for_the_reader(str.upper, verified=True)
    )
    cb(SimpleNamespace(raw=MEASURED))
    published = rec.calls[0][1]["value"]
    assert "VERIFY:" not in published and "[UNVERIFIED" not in published
    assert published.startswith("ACME OY"), "the crew's own cleaner ran after"


def test_a_report_only_output_ships_no_verdict_line():
    """Hosted place 2026-10-02: a customer who asked for a new agent was answered with
    "Verify: faithfulness | score=1 | unsupported=5 | ..." alone. The verdict is never the deliverable,
    whatever remains; the cleaner hands back nothing, and the publish step decides what stands in."""
    from crewaimeat.aimeat_crew import _for_the_reader

    assert _for_the_reader(None, verified=True)("Verify: pass") == ""
    assert (
        _for_the_reader(str.upper, verified=True)("Verify: faithfulness | score=1 | unsupported=5 | all invented") == ""
    )


VERDICT_ONLY = (
    "Verify: faithfulness | score=1 | unsupported=5 | Multiple invented specifics not in the contributions.\n"
)


def test_when_the_clean_leaves_nothing_the_original_stands_in_without_the_report():
    from crewaimeat.aimeat_crew import _for_the_reader

    rec = Recorder()
    cb = _callbacks(rec).publish_callback(
        "concierge", "crews.concierge.t1", task_id="t1", clean=_for_the_reader(lambda _t: "", verified=True)
    )
    cb(SimpleNamespace(raw="The proposal.\n\n" + VERDICT_ONLY))
    assert rec.calls[0][1]["value"].strip() == "The proposal."


def test_a_verdict_only_deliverable_fails_the_publish_with_a_reason():
    from crewaimeat.aimeat_crew import _for_the_reader

    rec = Recorder()
    cb = _callbacks(rec).publish_callback(
        "concierge", "crews.concierge.t1", task_id="t1", clean=_for_the_reader(None, verified=True)
    )
    with pytest.raises(RuntimeError, match="verify pass removed the whole deliverable"):
        cb(SimpleNamespace(raw=VERDICT_ONLY))
    assert rec.calls == [], "the verdict line was not published as the answer"


def test_when_the_reviewer_removes_everything_the_authors_reply_is_kept(monkeypatch, capsys):
    """A proposal's name, schedule and format are the agent's own authorship, not claims about sources.
    When the reviewer strikes the whole reply, the author's reply is published as it was, and the task's
    verification event says so."""
    from crewaimeat import aimeat_crew

    rec = Recorder()
    monkeypatch.setattr(aimeat_crew, "_aimeat_call", rec)
    author = "Ehdotin agentin morning-deals. Hyväksy se täällä: http://node/agents/proposals/morning-deals\n"
    published = []
    task = SimpleNamespace(
        callback=lambda out: published.append(out.raw),
        context=[SimpleNamespace(output=SimpleNamespace(raw=author))],
    )
    aimeat_crew._keep_verify_report_out("concierge", "t1", task)
    out = SimpleNamespace(raw=VERDICT_ONLY)
    task.callback(out)

    assert published == [author], "the publish chain got the author's reply, not the verdict"
    assert out.raw == author, "and so does the finalize step"
    [(tool, ev)] = rec.calls
    assert tool == "aimeat_task_event" and ev["type"] == "verification"
    assert "the author's reply was kept" in ev["message"] and ev["details"]["score"] == 1
    assert "removed the whole reply; keeping the author's" in capsys.readouterr().err


def test_without_an_author_reply_a_verdict_only_output_goes_down_the_chain_as_before(monkeypatch):
    from crewaimeat import aimeat_crew

    monkeypatch.setattr(aimeat_crew, "_aimeat_call", Recorder())
    seen = []
    task = SimpleNamespace(callback=lambda out: seen.append(out.raw), context=[])
    aimeat_crew._keep_verify_report_out("concierge", "t1", task)
    task.callback(SimpleNamespace(raw=VERDICT_ONLY))
    assert seen == [VERDICT_ONLY], "the chain's own cleaner and publish step decide; nothing is invented here"


def test_the_verify_link_logs_the_report_feeds_the_chain_raw_and_leaves_the_output_clean(monkeypatch, capsys):
    from crewaimeat import aimeat_crew

    rec = Recorder()
    monkeypatch.setattr(aimeat_crew, "_aimeat_call", rec)
    seen = []
    task = SimpleNamespace(callback=lambda out: seen.append(out.raw))
    aimeat_crew._keep_verify_report_out("concierge", "t1", task)
    out = SimpleNamespace(raw=MEASURED)
    task.callback(out)

    assert seen == [MEASURED], "the publish chain (and the score link in it) still read the raw text"
    assert "Verify:" not in out.raw and "[unverified" not in out.raw, "what the finalize step sees is clean"
    [(tool, ev)] = rec.calls
    assert tool == "aimeat_task_event" and ev["type"] == "verification" and ev["task_id"] == "t1"
    assert ev["details"]["score"] == 1 and "GDPR claim" in ev["message"]
    err = capsys.readouterr().err
    assert "verify report (kept out of the deliverable)" in err and "unverified: Our service is GDPR" in err


def test_a_message_run_logs_the_report_but_has_no_task_to_attach_it_to(monkeypatch):
    from crewaimeat import aimeat_crew

    rec = Recorder()
    monkeypatch.setattr(aimeat_crew, "_aimeat_call", rec)
    task = SimpleNamespace(callback=None)
    aimeat_crew._keep_verify_report_out("concierge", "msg-1", task)
    task.callback(SimpleNamespace(raw=MEASURED))
    assert rec.calls == []


def test_a_failed_publish_still_fails_through_the_verify_link(monkeypatch):
    from crewaimeat import aimeat_crew

    monkeypatch.setattr(aimeat_crew, "_aimeat_call", Recorder())

    def broken(out):
        raise RuntimeError("Deliverable publication failed")

    task = SimpleNamespace(callback=broken)
    aimeat_crew._keep_verify_report_out("concierge", "t1", task)
    with pytest.raises(RuntimeError, match="Deliverable publication failed"):
        task.callback(SimpleNamespace(raw=MEASURED))


def test_the_reviewer_is_told_to_remove_not_mark():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src" / "crewaimeat" / "aimeat_crew.py").read_text(encoding="utf-8")
    assert "remove or mark '[unverified]'" not in src
    assert "REMOVE anything not in the contributions" in src


# ── 3. writing the owner's workspace ────────────────────────────────────────────────────────

MANIFEST = {
    "objectTypes": [
        {"name": "contact", "namespace": "crm.contacts", "backing": "memory", "mode": "records"},
        {"name": "mailmessage", "namespace": "crm.mail", "backing": "rows"},
    ]
}


class WsNode:
    """The four workspace tools as the connector answers them; refuses what it is told to.

    THE READ HAS TWO ANSWERS, AS MEASURED 2026-10-12 on a local node through the connector's
    /local/call (the published 3.26.1, the build the fleet ran that day and the next candidate all
    answer alike). Without `ids`: the manifest and an INDEX, titles only -- no record values. With
    `ids`: `items`, one per record found, with `value` (the published copy, or the draft of a record
    never published) and `draft` when a draft exists, and `missing` for the ids it does not have.
    `records` is `{id: {"value": ..., "draft": ...}}`; `read_ids` is what the by-id read answers
    instead (a refusal, a body of another shape).
    """

    def __init__(self, *, refuse=(), records=None, read_ids=...):
        self.calls: list[tuple[str, dict]] = []
        self.refuse = set(refuse)
        self.records = records or {}
        self.read_ids = read_ids

    def __call__(self, agent_name, tool, payload, **kw):
        self.calls.append((tool, payload))
        if tool in self.refuse:
            return {"ok": False, "error": {"code": "SCOPE_DENIED", "message": "This needs organism:write."}}
        if tool == "aimeat_organism_list":
            return {"organisms": [{"id": "o", "name": "Koe Oy"}]}
        if tool == "aimeat_workspace_list":
            return {"workspaces": [{"id": "w", "name": "CADENCE"}]}
        if tool == "aimeat_workspace_read" and "ids" in payload:
            if self.read_ids is not ...:
                return self.read_ids
            items = [
                {"space": "contact", "id": i, "published": "value" in r, "_version": 3, "_updatedAt": "x", **r}
                for i, r in self.records.items()
                if i in payload["ids"]
            ]
            missing = [i for i in payload["ids"] if i not in self.records]
            return {"organism_id": "o", "ws": "w", "mode": "content", "items": items, "missing": missing}
        if tool == "aimeat_workspace_read":
            index = [
                {"id": i, "title": i, "published": True, "has_draft": "draft" in r} for i, r in self.records.items()
            ]
            return {
                "manifest": MANIFEST,
                "mode": "index",
                "index": {"contact": index},
                "counts": {"contact": len(index)},
                "hint": "Titles only. Open the ones you need with aimeat_workspace_read(ids:[...]).",
            }
        if tool == "aimeat_workspace_write":
            return {"written": "k", "id": payload.get("id") or "gen-1", "space": payload["space"], "mode": "records"}
        if tool == "aimeat_workspace_publish":
            return {"published": True}
        if tool == "aimeat_workspace_rows_append":
            return {"written": len(payload["rows"]), "row_ids": [r.get("row_id", "r") for r in payload["rows"]]}
        return None

    def sent(self, tool):
        return [p for t, p in self.calls if t == tool]


@pytest.fixture
def ws(monkeypatch):
    def install(**kw):
        n = WsNode(**kw)
        monkeypatch.setattr(workspace_tools, "_aimeat_call", n)
        return n

    return install


def test_a_new_record_is_written_and_published_under_the_space_s_namespace(ws):
    n = ws()
    done = workspace_tools.write_record("crm", "o", "w", "contact", {"name": "Testi Asiakas"})
    rid = done["id"]
    assert re.fullmatch(r"contact-[0-9a-f]{12}", rid), "the node makes no id for a record, so code does"
    assert done == {"id": rid, "space": "contact", "namespace": "crm.contacts", "created": True}
    [w] = n.sent("aimeat_workspace_write")
    assert w["space"] == "contact" and w["value"] == {"name": "Testi Asiakas"} and w["id"] == rid
    [p] = n.sent("aimeat_workspace_publish")
    assert p == {"organism_id": "o", "ws": "w", "namespace": "crm.contacts", "id": rid}


def test_an_update_is_merged_onto_the_record_as_it_stands(ws):
    published = {"id": "c1", "name": "Testi Asiakas", "email": "t@example.com"}
    draft = {"id": "c1", "name": "Testi Asiakas", "email": "t@example.com", "phone": "040", "title": "CEO"}
    n = ws(records={"c1": {"value": published, "draft": draft}})
    done = workspace_tools.write_record("crm", "o", "w", "contact", {"phone": "050", "email": None}, "c1")
    assert done["created"] is False
    assert {"organism_id": "o", "ws": "w", "ids": ["c1"]} in n.sent("aimeat_workspace_read"), "read by its id"
    [w] = n.sent("aimeat_workspace_write")
    assert w["id"] == "c1"
    assert w["value"] == {"id": "c1", "name": "Testi Asiakas", "phone": "050", "title": "CEO"}, (
        "the newer draft is the base, the node's _meta is not the record's, a None removes a field"
    )


def test_an_update_of_a_published_record_keeps_every_field_it_did_not_name(ws):
    """Measured 2026-10-12 against a local node: the connector's read without ids answers titles only
    (aimeat-protocol 6fc3ef4d5, 2026-10-06). The record was looked for in that answer's `objects`,
    which is no longer there, so every update called itself a create and wrote ONLY the new field
    over the record: a phone number added to a contact removed its name and its email."""
    n = ws(records={"c1": {"value": {"id": "c1", "name": "Testi Asiakas", "email": "t@example.com"}}})
    done = workspace_tools.write_record("crm", "o", "w", "contact", {"phone": "040 123 4567"}, "c1")
    assert done["created"] is False
    [w] = n.sent("aimeat_workspace_write")
    assert w["value"] == {"id": "c1", "name": "Testi Asiakas", "email": "t@example.com", "phone": "040 123 4567"}


def test_an_update_that_cannot_read_the_record_writes_nothing(ws):
    """A record this call could not see is not a record that is not there. Writing then would replace it."""
    refusal = {"ok": False, "error": {"code": "SCOPE_DENIED", "message": "This needs organism:read."}}
    for answer, said in (
        (refusal, "SCOPE_DENIED"),
        (None, "did not answer"),
        ({"manifest": MANIFEST, "objects": {}}, "without `items`"),
    ):
        n = ws(read_ids=answer)
        with pytest.raises(workspace_tools.WorkspaceWriteError) as exc:
            workspace_tools.write_record("crm", "o", "w", "contact", {"phone": "050"}, "c1")
        assert said in str(exc.value), (answer, str(exc.value))
        assert n.sent("aimeat_workspace_write") == [] and n.sent("aimeat_workspace_publish") == []


def test_a_record_of_the_same_id_in_another_space_is_not_the_one_updated(ws):
    other = {"space": "deal", "id": "c1", "value": {"id": "c1", "title": "A deal"}, "published": True}
    n = ws(read_ids={"mode": "content", "items": [other], "missing": []})
    done = workspace_tools.write_record("crm", "o", "w", "contact", {"name": "X"}, "c1")
    assert done["created"] is True
    assert n.sent("aimeat_workspace_write")[0]["value"] == {"name": "X"}


def test_a_given_id_that_does_not_exist_yet_is_created_under_it(ws):
    n = ws()
    done = workspace_tools.write_record("crm", "o", "w", "contact", {"name": "X"}, "c-new")
    assert done["created"] is True and done["id"] == "c-new"
    assert n.sent("aimeat_workspace_write")[0]["id"] == "c-new"


def test_a_space_that_is_not_there_names_the_ones_that_are(ws):
    ws()
    with pytest.raises(workspace_tools.WorkspaceWriteError, match="no space 'deals'.*contact, mailmessage"):
        workspace_tools.write_record("crm", "o", "w", "deals", {"x": 1})


def test_a_row_space_is_never_written_with_the_record_tools(ws, monkeypatch):
    n = ws()
    monkeypatch.setattr(workspace_tools, "_row", lambda *a: None)
    workspace_tools.write_record("crm", "o", "w", "mailmessage", {"x": 1}, "m-1")
    assert n.sent("aimeat_workspace_write") == []
    assert n.sent("aimeat_workspace_rows_append")[0]["rows"] == [{"row_id": "m-1", "body": {"x": 1}}]


def test_a_refused_publish_says_the_draft_is_there_but_not_shown(ws):
    ws(refuse={"aimeat_workspace_publish"})
    with pytest.raises(workspace_tools.WorkspaceWriteError) as exc:
        workspace_tools.write_record("crm", "o", "w", "contact", {"name": "X"})
    msg = str(exc.value)
    assert "organism:write" in msg, "the node's own words"
    assert re.search(r"draft of contact-[0-9a-f]{12} was written but is not published", msg)


def test_a_refused_write_publishes_nothing(ws):
    n = ws(refuse={"aimeat_workspace_write"})
    with pytest.raises(workspace_tools.WorkspaceWriteError, match="refused the write"):
        workspace_tools.write_record("crm", "o", "w", "contact", {"name": "X"})
    assert n.sent("aimeat_workspace_publish") == []


def test_an_empty_record_is_not_sent(ws):
    n = ws()
    with pytest.raises(workspace_tools.WorkspaceWriteError):
        workspace_tools.write_record("crm", "o", "w", "contact", {})
    assert n.calls == []


def test_rows_are_appended_and_a_known_row_id_replaces_its_row(ws):
    n = ws()
    done = workspace_tools.append_rows(
        "crm", "o", "w", "mailmessage", [{"body": {"subject": "Hei"}, "row_id": "m-1", "extra": "dropped"}]
    )
    assert done["row_ids"] == ["m-1"]
    [a] = n.sent("aimeat_workspace_rows_append")
    assert a == {
        "organism_id": "o",
        "ws": "w",
        "space": "mailmessage",
        "rows": [{"body": {"subject": "Hei"}, "row_id": "m-1"}],
    }


@pytest.mark.parametrize("rows", [[], [{"row_id": "x"}], [{"body": "text"}]])
def test_a_row_without_a_body_object_is_not_sent(ws, rows):
    n = ws()
    with pytest.raises(workspace_tools.WorkspaceWriteError):
        workspace_tools.append_rows("crm", "o", "w", "mailmessage", rows)
    assert n.calls == []


def test_the_tools_answer_the_model_in_words_and_never_raise(ws):
    ws(refuse={"aimeat_workspace_publish"})
    tools = {t.name: t for t in workspace_tools.make_workspace_write_tools("crm")}
    assert set(tools) == {"list_workspaces", "read_workspace", "write_workspace_record", "append_workspace_rows"}
    out = tools["write_workspace_record"].run(workspace="CADENCE", space="contact", fields_json='{"name": "X"}')
    assert out.startswith("NOT WRITTEN.") and "organism:write" in out
    out = tools["write_workspace_record"].run(workspace="CADENCE", space="contact", fields_json="{not json")
    assert out.startswith("NOT WRITTEN.") and "not valid JSON" in out


def test_the_tools_say_what_they_did(ws):
    ws()
    tools = {t.name: t for t in workspace_tools.make_workspace_write_tools("crm")}
    out = tools["write_workspace_record"].run(workspace="CADENCE", space="contact", fields_json='{"name": "X"}')
    assert re.fullmatch(r"Created and published contact contact-[0-9a-f]{12} in workspace CADENCE\.", out)
    out = tools["append_workspace_rows"].run(workspace="CADENCE", space="mailmessage", rows_json='{"body": {"a": 1}}')
    assert out.startswith("Wrote 1 row(s) to mailmessage")


def test_reading_and_writing_are_two_tool_ids_and_the_menu_lists_both():
    import crewaimeat.crew_invoke as ci
    from crewaimeat.crew_def import TOOL_PURPOSES, TOOL_REGISTRY

    assert {"workspace", "workspace_write", "decline"} <= set(TOOL_REGISTRY) & set(TOOL_PURPOSES)
    assert "Read-only" in TOOL_PURPOSES["workspace"] and "organism:write" in TOOL_PURPOSES["workspace_write"]
    ok, menu = ci.handle("crew.menu", {}, agent_name="concierge")
    assert ok and {"workspace", "workspace_write", "decline"} <= {t["id"] for t in menu["tools"]}


def test_a_proposed_writer_asks_for_what_the_node_enforces():
    from crewaimeat.concierge_propose import PROPOSABLE_TOOLS, compute_scopes

    assert PROPOSABLE_TOOLS["workspace_write"] == ("organism:read", "memory:write", "organism:write")
    assert PROPOSABLE_TOOLS["workspace"] == ("organism:read",)
    scopes, left_out = compute_scopes(["workspace_write"], ["*"])
    assert {"organism:read", "memory:write", "organism:write"} <= set(scopes) and left_out == []


def test_a_proposed_writer_is_told_to_look_up_before_it_writes():
    from crewaimeat.concierge_propose import build_crew_def

    d = build_crew_def(
        name="crm-clerk",
        display_name="CRM clerk",
        purpose="Adds and updates contacts in CADENCE.",
        instructions="Add or update what you are asked.",
        tools=["workspace_write"],
        workspace={"name": "CADENCE", "organism_id": "o", "ws": "w"},
        delivers="",
    )
    desc = d["tasks"][0]["description"]
    assert "write_workspace_record" in desc and "look the record up first" in desc
    assert d["agents"][0]["tools"] == ["workspace_write", "decline"]


def test_the_build_wires_both_halves_when_a_verify_pass_runs():
    """_build is a closure inside run_crew and is reached only by a live daemon, so its wiring is read
    from the source: the publish strips the report, and the verify task carries the outermost link --
    both only when a verify pass was added."""
    import ast
    import inspect

    from crewaimeat import aimeat_crew

    tree = ast.parse(inspect.getsource(aimeat_crew.run_crew))
    build = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_build")
    src = ast.unparse(build)
    assert "_clean = _for_the_reader(spec.clean_deliverable, verified=verified)" in src
    assert "clean=_clean" in src
    guarded = [
        n
        for n in ast.walk(build)
        if isinstance(n, ast.If)
        and ast.unparse(n.test) == "verified"
        and "_keep_verify_report_out(spec.agent_name, tid, tasks[-1])" in ast.unparse(n)
    ]
    assert guarded, "the verify task's report link is attached, and only when a verify pass ran"


def test_the_reviewer_is_told_that_authored_content_is_not_a_claim():
    """A proposal's name, schedule and format, and the address a tool returned, are the deliverable's own
    work, not claims about sources (hosted place 2026-10-02)."""
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src" / "crewaimeat" / "aimeat_crew.py").read_text(encoding="utf-8")
    assert "AUTHORED content is not a claim" in src
    assert "text a tool returned to the agent" in src


# ── a tool's no-information phrase is not the opening of a customer's reply ────────────────


@pytest.mark.parametrize(
    "opener",
    ["Ei julkista tietoa löytynyt.", "**Ei julkista tietoa löytynyt.**", "No public information found.", "Not found"],
)
def test_a_stock_no_information_opener_is_taken_off_the_top(opener):
    from crewaimeat.verify_report import split_stock_opener

    body, taken = split_stock_opener(f"{opener}\n\nTässä on ehdotus uudesta agentista: aamun-kaupat.\n")
    assert body.startswith("Tässä on ehdotus") and taken


def test_a_reply_that_is_nothing_found_stays_as_the_honest_answer():
    from crewaimeat.verify_report import split_stock_opener

    assert split_stock_opener("Ei julkista tietoa löytynyt.\n") == ("Ei julkista tietoa löytynyt.\n", "")
    assert split_stock_opener("Not found anywhere in the sources we checked, sorry.\n") == (
        "Not found anywhere in the sources we checked, sorry.\n",
        "",
    )


def test_the_publish_cleaner_drops_the_opener_for_every_crew(capsys):
    from crewaimeat.aimeat_crew import _for_the_reader

    out = _for_the_reader(None, verified=False)("Ei julkista tietoa löytynyt.\n\nEhdotan agenttia aamun-kaupat.\n")
    assert out == "Ehdotan agenttia aamun-kaupat.\n"
    assert "no-information phrase off the top" in capsys.readouterr().err


def test_the_grounding_rule_dictates_no_stock_phrase():
    from crewaimeat.aimeat_crew import _GROUNDING_RULE

    assert "löytynyt" not in _GROUNDING_RULE and "'not found'" not in _GROUNDING_RULE
    assert "a reply never opens with one" in _GROUNDING_RULE
