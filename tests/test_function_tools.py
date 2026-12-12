"""AI functions from a crew: one call, three endings, counted in the run's statistics.

The node's side is the AI-functions contract of 2026-12-12 (aimeat_capabilities_invoke; the answer's
`result` is always an object). The node here is a stub that answers in the contract's shapes.
"""

from __future__ import annotations

import json

import pytest

from crewaimeat import function_tools as ft
from crewaimeat import run_stats

FID = "aifn:alice/rate-offer"


class _Node:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[tuple[str, dict, dict]] = []

    def __call__(self, agent, tool, payload, **kw):
        self.calls.append((tool, payload, kw))
        return self.answers.pop(0) if self.answers else None


@pytest.fixture
def node(monkeypatch):
    from crewaimeat import aimeat_crew

    n = _Node()
    monkeypatch.setattr(aimeat_crew, "_aimeat_call", n)
    return n


def _ok(result, ms=120):
    return {"capability": FID, "result": result, "duration_ms": ms, "source": {"type": "ai-function", "ref": FID}}


def _refused(code, message="why"):
    return {"ok": False, "error": {"code": code, "message": message}}


def test_a_call_is_made_once_and_answers_the_result_object(node):
    node.answers = [_ok({"score": 4, "reason": "clear"})]
    timer = run_stats.Timer()
    result, why = ft.invoke("rater", FID, {"offer": "x"}, version="1.2.0")
    assert result == {"score": 4, "reason": "clear"} and why == ""
    [(tool, payload, kw)] = node.calls
    assert tool == "aimeat_capabilities_invoke" and payload == {"id": FID, "input": {"offer": "x"}, "version": "1.2.0"}
    assert kw["retries"] == 1, "a function is paid model work: never retried"
    assert timer.functions() == (1, 120)


def test_no_answer_is_not_retried_and_not_called_done(node):
    run_stats.Timer()
    result, why = ft.invoke("rater", FID, {})
    assert result is None and why.startswith(ft.NO_ANSWER) and len(node.calls) == 1


@pytest.mark.parametrize(
    "code",
    [
        "INPUT_SHAPE",
        "INPUT_TOO_LARGE",
        "OUTPUT_SHAPE",
        "VERSION_NOT_FOUND",
        "AI_ROLE_LACKS_CAPABILITY",
        "BUDGET_EXCEEDED",
    ],
)
def test_the_function_said_no(node, code):
    node.answers = [_refused(code, "details")]
    timer = run_stats.Timer()
    result, why = ft.invoke("rater", FID, {})
    assert result is None and why.startswith(ft.FUNCTION_SAID_NO) and code in why and "details" in why
    assert timer.functions()[0] == 1, "it was asked, so it counts"


@pytest.mark.parametrize("code", ["SCOPE_DENIED", "NOT_FOUND", "FUNCTION_CALLER_NOT_SUPPORTED", "UNAUTHORIZED"])
def test_nothing_ran(node, code):
    node.answers = [_refused(code)]
    timer = run_stats.Timer()
    result, why = ft.invoke("rater", FID, {})
    assert result is None and why.startswith(ft.NOT_ALLOWED) and "work:request and ai:use" in why
    assert timer.functions()[0] == 0


def test_the_permissions_are_both_words():
    assert ft.USE_SCOPES == ("work:request", "ai:use")


def test_a_missing_ai_use_says_which_word(node):
    node.answers = [
        {"ok": False, "error": {"code": "SCOPE_DENIED", "message": "denied", "details": {"required": "ai:use"}}}
    ]
    run_stats.Timer()
    why = ft.invoke("rater", FID, {})[1]
    assert why.startswith(ft.NOT_ALLOWED) and "needs ai:use" in why


def test_the_ai_call_limit_is_the_function_saying_no_with_its_wait(node):
    node.answers = [
        {"ok": False, "error": {"code": "RATE_LIMITED", "message": "limit", "details": {"retry_after_seconds": 12}}}
    ]
    run_stats.Timer()
    why = ft.invoke("rater", FID, {})[1]
    assert why.startswith(ft.FUNCTION_SAID_NO) and "RATE_LIMITED" in why and "12 s" in why


def test_the_mcp_text_of_a_failed_call_is_read_too(node):
    node.answers = ["Invoke failed: SCOPE_DENIED: work:request is not granted"]
    run_stats.Timer()
    assert ft.invoke("rater", FID, {})[1].startswith(ft.NOT_ALLOWED)


def test_an_answer_without_a_result_object_is_not_a_result(node):
    node.answers = [{"capability": FID, "result": "text"}]
    run_stats.Timer()
    result, why = ft.invoke("rater", FID, {})
    assert result is None and why.startswith(ft.FUNCTION_SAID_NO)


def test_the_tool_is_one_function_and_says_its_input(node):
    node.answers = [
        {"capability": {"description": "Rates an offer 1-5", "inputSchema": {"type": "object", "required": ["offer"]}}},
        _ok({"score": 5}),
    ]
    [tool] = ft.make_function_tool("rater", FID)
    assert tool.name == "call_rate_offer"
    assert "Rates an offer 1-5" in tool.description and '"required": ["offer"]' in tool.description
    assert json.loads(tool.run(input_json='{"offer": "x"}')) == {"score": 5}
    assert tool.run(input_json="not json").startswith(ft.FUNCTION_SAID_NO)
    assert tool.run(input_json="[1]").startswith(ft.FUNCTION_SAID_NO)


# The capability row as aimeat.io answered aimeat_capabilities_get on 2026-12-12 (trimmed): what the
# function does is in `summary` and `whenToUse`, and the row has no `description`.
_REAL_ROW = {
    "id": "aifn:happydude500001/sanity-checker",
    "name": "Tarkista idea",
    "summary": "Checks an idea from three sides: the holes in it, what it takes, and a verdict.",
    "source": {"type": "ai-function", "ref": "aifn:happydude500001/sanity-checker", "version": "1.0.0"},
    "inputSchema": {"type": "object", "required": ["idea"], "properties": {"idea": {"type": "string"}}},
    "whenToUse": "Someone wants a quick, honest second opinion on an idea.",
    "function": {"current": "1.0.0", "definition": {"name": "sanity-checker", "title": "Tarkista idea"}},
}


def test_the_description_is_the_rows_summary_as_the_node_answers(node):
    node.answers = [_REAL_ROW]
    text, schema = ft.describe("checker", "aifn:happydude500001/sanity-checker")
    assert text.startswith("Checks an idea from three sides") and "second opinion" in text
    assert schema == _REAL_ROW["inputSchema"]


def test_a_cached_answer_is_a_result_too(node):
    # aimeat.io 2026-12-12, the second call of the same input: no model ran, and the answer has
    # `cached_at` and no `key_source` or `provenance_id`.
    node.answers = [
        {
            "capability": FID,
            "result": {"score": 4},
            "duration_ms": 3,
            "source": {"type": "ai-function", "ref": FID},
            "mode": "normal",
            "function": {
                "version": "1.0.0",
                "model": "qwen/qwen4-35b-a3b",
                "cached": True,
                "cached_at": "2026-12-12T04:24:22.789Z",
                "model_calls": 0,
                "cost_usd": 0,
            },
        }
    ]
    timer = run_stats.Timer()
    assert ft.invoke("rater", FID, {}) == ({"score": 4}, "")
    assert timer.functions() == (1, 3)


def test_the_proposer_asks_both_words_for_a_function():
    from crewaimeat import concierge_propose
    from crewaimeat.runtime_features import FEATURES

    assert concierge_propose.tool_scopes(f"function:{FID}") == ft.USE_SCOPES == ("work:request", "ai:use")
    assert concierge_propose.tool_scopes("function:rate-offer") is None, "not a function id"
    assert concierge_propose.tool_scopes("function:") is None
    assert "ai_functions" in FEATURES


def test_a_definition_names_one_function_by_its_id():
    from crewaimeat.crew_def import resolve_tool, validate_crew_doc

    assert resolve_tool(f"function:{FID}") is not None
    assert resolve_tool("function:rate-offer") is None, "not a function id"
    doc = {
        "agent_name": "rater",
        "agents": [{"name": "R", "role": "r", "goal": "g", "backstory": "b", "tools": [f"function:{FID}"]}],
        "tasks": [{"id": "t", "agent": "R", "description": "{{ctx.prompt}}", "expected_output": "x"}],
    }
    assert validate_crew_doc(doc) == []


def test_on_task_answers_with_the_result_and_fails_on_a_refusal(node):
    from crewaimeat import direct

    on_task = direct.function("rater", FID, lambda task: {"offer": task["description"]})
    node.answers = [_ok({"score": 3})]
    assert json.loads(on_task({"description": "x"})) == {"score": 3}
    node.answers = [_refused("OUTPUT_SHAPE")]
    with pytest.raises(RuntimeError, match="THE FUNCTION SAID NO"):
        on_task({"description": "x"})
    assert direct.function("rater", FID, lambda task: None)({"description": "x"}) is None


def test_the_run_line_carries_the_function_calls(tmp_path, monkeypatch, node):
    monkeypatch.setattr(run_stats, "stats_dir", lambda: tmp_path)
    timer = run_stats.Timer()
    node.answers = [_ok({"a": 1}, ms=40), _ok({"a": 2}, ms=60)]
    ft.invoke("rater", FID, {})
    ft.invoke("rater", FID, {})
    rec = run_stats.record("rater", "t1", path="deterministic", timer=timer)
    assert (rec["function_calls"], rec["function_ms"]) == (2, 100)
    assert run_stats.summarize(run_stats.read(root=tmp_path))["rater"]["function_calls"] == 2
