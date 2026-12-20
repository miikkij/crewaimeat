"""A definition's `run_budget`: the owner's cap on one run (crewaimeat.run_budget).

Through `run_crew`'s real builder and a real crewai kickoff; only the model and the node are stubs. The
model counts like a real endpoint (12 tokens a call), so the cap reads the same counter as the run's
statistics line. The three things the owner was promised (spec doc-mxjmoayizfx0 section 11): a run under
its cap does not change, a run at its cap ends with what it wrote and says why, and a definition without
the field does not change.
"""

from __future__ import annotations

import pytest

pytest.importorskip("crewai")

TWO_TASKS = [
    {"id": "fetch", "agent": "E", "description": "{{ctx.prompt}}", "expected_output": "x"},
    {"id": "write", "agent": "E", "description": "write it up", "expected_output": "y", "context": ["fetch"]},
]


class _Harness:
    def __init__(self, monkeypatch, tmp_path, *, run_budget=None):
        from crewai import Agent, BaseLLM
        from crewai.events.listeners.tracing.utils import set_suppress_tracing_messages

        from crewaimeat import aimeat_crew as ac
        from crewaimeat import run_stats
        from crewaimeat.crew_def import crewspec_from_json

        set_suppress_tracing_messages(True)
        self.prompts: list[str] = []
        harness = self

        class _Model(BaseLLM):
            def call(self, messages, **_kw):
                harness.prompts.append(str(messages))
                self._track_token_usage_internal({"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12})
                return "Thought: done" + chr(10) + f"Final Answer: answer {len(harness.prompts)}"

            def supports_function_calling(self):
                return False

            def supports_stop_words(self):
                return False

        self.model = _Model(model="stub")
        self.calls: list[tuple[str, dict]] = []

        def call(agent, tool, payload, **_kw):
            self.calls.append((tool, payload))
            return {"ok": True}

        def rest(agent, method, path, body=None, **_kw):
            return {"refusals": []} if "/refusals" in path else {}

        self.stats = tmp_path / "stats"
        monkeypatch.setattr(run_stats, "stats_dir", lambda: self.stats)
        captured: dict = {}
        monkeypatch.setattr(ac, "_aimeat_call", call)
        monkeypatch.setattr(ac, "_aimeat_rest", rest)
        monkeypatch.setattr(ac, "get_llm", lambda *a, **k: self.model)
        monkeypatch.setattr("crewaimeat.llm.report_road", lambda *_a: None)
        monkeypatch.setattr(ac, "run_crew_daemon", lambda *a, **k: captured.update(k))
        monkeypatch.setattr(ac, "_acquire_single_instance", lambda *_a: True)
        monkeypatch.setattr(ac, "_wait_for_auth", lambda *_a: None)
        monkeypatch.setattr(ac, "_serve_attach_bridge", lambda *_a: None)
        monkeypatch.setattr(ac, "ensure_serve", lambda **_k: {"port": 1})
        monkeypatch.setattr(ac, "_onboarding_state", lambda *_a: (True, 0))
        doc = {
            "agent_name": "capped",
            "agents": [{"name": "E", "role": "r", "goal": "g", "backstory": "b"}],
            "tasks": [dict(t) for t in TWO_TASKS],
        }
        if run_budget is not None:
            doc["run_budget"] = run_budget
        self.spec = crewspec_from_json(doc, owner="o")
        ac.run_crew(self.spec)
        self.build = captured["build_crew"]
        self.liaison = Agent(role="liaison", goal="g", backstory="b", llm=self.model)

    def run(self, task: dict):
        # The builder is marked @lazy_liaison (aimeat-crewai 0.45.0): it takes the daemon's handle.
        from contextlib import nullcontext

        from aimeat_crewai.liaison_handle import LiaisonHandle, liaison_for

        phase = self.build(task, liaison_for(self.build, LiaisonHandle(lambda: nullcontext(self.liaison))))
        return phase, phase.kickoff()

    def tools(self, *names: str) -> list[str]:
        return [t for t, _ in self.calls if t in names]

    def payloads(self, tool: str) -> list[dict]:
        return [p for t, p in self.calls if t == tool]

    def deliverables(self) -> list[str]:
        return [
            str(p["value"])
            for t, p in self.calls
            if t == "aimeat_memory_write" and str(p.get("key", "")).endswith("latest_output")
        ]

    def lines(self) -> list[dict]:
        from crewaimeat import run_stats

        return run_stats.read(root=self.stats)


TASK = {"id": "t1", "description": "do it", "title": "do it", "status": "active"}


# ---- the field ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [{"tokens": 300000}, {"model_calls": 30}, {"tokens": 1, "model_calls": 1}],
)
def test_a_cap_of_whole_numbers_is_accepted(value):
    from crewaimeat.crew_def import validate_crew_doc
    from crewaimeat.run_budget import validation_errors

    assert validation_errors(value) == []
    doc = {
        "agent_name": "a",
        "agents": [{"name": "E", "role": "r", "goal": "g", "backstory": "b"}],
        "tasks": [dict(TWO_TASKS[0])],
        "run_budget": value,
    }
    assert not [e for e in validate_crew_doc(doc) if "run_budget" in e]


@pytest.mark.parametrize(
    ("value", "says"),
    [
        ("300000", "must be an object"),
        ({}, "must be an object"),
        ({"tokens": 0}, "run_budget.tokens: must be a whole number above 0"),
        ({"tokens": -5}, "run_budget.tokens"),
        ({"tokens": 1.5}, "run_budget.tokens"),
        ({"model_calls": True}, "run_budget.model_calls"),
        ({"usd": 0.5}, "unknown field(s) usd"),
        ({"tokens": 10, "max_tokens": 5}, "unknown field(s) max_tokens"),
    ],
)
def test_a_wrong_cap_is_refused_by_name(value, says):
    from crewaimeat.crew_def import validate_crew_doc

    doc = {
        "agent_name": "a",
        "agents": [{"name": "E", "role": "r", "goal": "g", "backstory": "b"}],
        "tasks": [dict(TWO_TASKS[0])],
        "run_budget": value,
    }
    assert any(says in e for e in validate_crew_doc(doc)), validate_crew_doc(doc)


def test_the_runtime_says_it_holds_a_run_to_its_cap():
    from crewaimeat.runtime_features import FEATURES

    assert "run_budget" in FEATURES


def test_the_cap_reaches_the_crewspec_and_names_the_tasks():
    from crewaimeat.crew_def import crewspec_from_json

    doc = {
        "agent_name": "a",
        "agents": [{"name": "E", "role": "r", "goal": "g", "backstory": "b"}],
        "tasks": [dict(t) for t in TWO_TASKS],
        "run_budget": {"model_calls": 3},
    }
    assert crewspec_from_json(doc, owner="o").run_budget == {"model_calls": 3}
    doc.pop("run_budget")
    assert crewspec_from_json(doc, owner="o").run_budget is None


# ---- a run under its cap does not change -----------------------------------------------------------


def test_a_run_under_its_cap_runs_and_closes_as_before(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, run_budget={"tokens": 1000, "model_calls": 10})
    _, result = h.run(dict(TASK))
    assert len(h.prompts) == 2 and str(result) == "answer 2"
    assert h.tools("aimeat_task_complete", "aimeat_task_fail") == ["aimeat_task_complete"]
    assert h.deliverables() == ["answer 2"]
    [line] = h.lines()
    assert line["outcome"] == "ok" and "budget" not in line and line["llm_requests"] == 2
    assert "call" not in h.model.__dict__, "the guard is off the model once the run is over"


def test_a_run_exactly_at_its_call_count_is_not_stopped(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, run_budget={"model_calls": 2})
    h.run(dict(TASK))
    assert len(h.prompts) == 2
    assert h.tools("aimeat_task_complete", "aimeat_task_fail") == ["aimeat_task_complete"]


# ---- a run at its cap ends with what it wrote, and says why ----------------------------------------


def test_a_run_at_its_call_cap_stops_before_the_next_call_and_fails_with_the_numbers(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, run_budget={"model_calls": 1})
    phase, result = h.run(dict(TASK))  # returned, not raised: the run is closed, and nothing runs it again
    assert len(h.prompts) == 1, "the second task's call was not made"
    assert h.tools("aimeat_task_complete", "aimeat_task_fail") == ["aimeat_task_fail"]
    [fail] = h.payloads("aimeat_task_fail")
    assert fail["task_id"] == "t1"
    assert fail["message"].startswith("RUN_BUDGET_REACHED: model calls 1 / 1.")
    assert "Done: fetch. Not done: write." in fail["message"]
    assert h.deliverables() == ["answer 1"], "what the finished task wrote is the deliverable"
    assert "RUN_BUDGET_REACHED" in str(result)
    [line] = h.lines()
    assert line["outcome"] == "budget" and line["budget"] == {"model_calls": 1}
    assert line["llm_requests"] == 1 and line["tokens_total"] == 12
    assert "RUN_BUDGET_REACHED" in line["error"]
    assert "call" not in h.model.__dict__, "the guard is off the model once the run is over"


def test_a_run_at_its_token_cap_stops_and_says_how_far_it_went(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, run_budget={"tokens": 10})
    h.run(dict(TASK))
    assert len(h.prompts) == 1, "a call in flight is not cut, the next one is not made"
    [fail] = h.payloads("aimeat_task_fail")
    assert fail["message"].startswith("RUN_BUDGET_REACHED: tokens 12 / 10 after 1 model calls.")


def test_a_run_stopped_before_any_task_finished_writes_nothing_and_says_so(monkeypatch, tmp_path):
    from crewaimeat import run_budget

    h = _Harness(monkeypatch, tmp_path, run_budget={"model_calls": 1})
    monkeypatch.setattr(run_budget, "_over", lambda budget, used: ["model_calls"])  # at the cap from the start
    h.run(dict(TASK))
    assert h.prompts == []
    assert h.deliverables() == [], "nothing finished, so nothing is published as if it had"
    [fail] = h.payloads("aimeat_task_fail")
    assert "Done: none. Not done: fetch, write." in fail["message"]


def test_a_stopped_run_skips_the_required_outcome_check(monkeypatch, tmp_path):
    from crewaimeat import required_outcome

    checked: list = []
    monkeypatch.setattr(required_outcome, "record_versions", lambda *_a: {})
    monkeypatch.setattr(required_outcome, "write_answer", lambda *a, **k: checked.append("write"))
    h = _Harness(monkeypatch, tmp_path, run_budget={"model_calls": 1})
    h.spec.required_outcome = {"memory_prefix": "x.", "namespace": "agent", "write_answer": "owner"}
    h.run(dict(TASK))
    [fail] = h.payloads("aimeat_task_fail")
    assert fail["message"].startswith("RUN_BUDGET_REACHED"), "the cap is the reason, not a missing record"
    assert checked == [], "no answer of the last task, so nothing is written from it"


def test_a_message_run_stopped_at_its_cap_replies_with_the_reason(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, run_budget={"model_calls": 1})
    h.run({"id": "msg-1", "description": "hei", "_source": "message", "_original": {"id": "m1", "from": "jouni"}})
    [reply] = h.payloads("aimeat_message_send")
    assert reply["content"].startswith("RUN_BUDGET_REACHED: model calls 1 / 1.")
    assert "answer 1" in reply["content"]
    assert h.tools("aimeat_task_complete", "aimeat_task_fail") == []
    assert h.lines()[0]["outcome"] == "budget"


# ---- a definition without the field does not change ------------------------------------------------


def test_a_definition_without_a_cap_runs_as_before(monkeypatch, tmp_path):
    from crewaimeat import run_budget

    installed: list = []
    real = run_budget.Guard.install
    monkeypatch.setattr(run_budget.Guard, "install", lambda self: installed.append(self) or real(self))
    h = _Harness(monkeypatch, tmp_path)
    phase, result = h.run(dict(TASK))
    assert installed == [], "no guard is put on a run whose definition has no cap"
    assert len(h.prompts) == 2 and str(result) == "answer 2"
    assert h.tools("aimeat_task_complete", "aimeat_task_fail") == ["aimeat_task_complete"]
    assert all(t.name is None for t in phase.tasks), "its tasks are built exactly as before"
    [line] = h.lines()
    assert line["outcome"] == "ok" and "budget" not in line


# ---- the pieces --------------------------------------------------------------------------------------


def test_the_message_names_both_numbers_when_both_are_set():
    from crewaimeat.run_budget import stopped_message

    msg = stopped_message(
        {"tokens": 300000, "model_calls": 30},
        {"tokens_total": 312400, "llm_requests": 14},
        ["scan", "runtime"],
        ["act", "report"],
    )
    assert msg.startswith("RUN_BUDGET_REACHED: tokens 312 400 / 300 000, model calls 14 / 30. ")
    assert "Done: scan, runtime. Not done: act, report." in msg


def test_a_guard_keeps_a_wrapper_the_llm_already_had():
    from crewaimeat.run_budget import Guard

    class _LLM:
        def call(self, *_a, **_k):
            return "class"

        def get_token_usage_summary(self):
            raise RuntimeError("no counter")

    class _Agent:
        def __init__(self, llm):
            self.llm = llm

    class _Crew:
        def __init__(self, llm):
            self.agents = [_Agent(llm)]

    llm = _LLM()
    llm.__dict__["call"] = lambda *_a, **_k: "own"  # as run_stats.CodeCalls wraps an LLM
    own = llm.__dict__["call"]
    guard = Guard({"model_calls": 5}, _Crew(llm))
    guard.install()
    assert llm.call() == "own", "the guard calls through to the wrapper it found"
    guard.uninstall()
    assert llm.__dict__["call"] is own
