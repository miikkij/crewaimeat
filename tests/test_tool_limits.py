"""A definition's `tool_limits`: how many times one run may call a tool (crewaimeat.tool_limits).

Through `run_crew`'s real builder and a real crewai kickoff; only the model, the tool's own work and the node
are stubs. What the owner was promised (spec doc-mxjmoayizfx0 section 12): the number holds for the whole run
whichever agent calls, the run goes on, the person is told under the result every time and in their
notifications once for a definition, and a definition without the field does not change. The notification is
the node's to send where the node says so, and then the run says it was left to the node.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

pytest.importorskip("crewai")

NOTE = "The limit for the tool probe was reached: 2 calls were made, 4 were not."
TASK = {"id": "t1", "description": "do it", "title": "do it", "status": "active"}


def _doc(**extra) -> dict:
    """Two agents that both hold `probe`."""
    return {
        "agent_name": "limited",
        "agents": [
            {"name": n, "role": f"role {n}", "goal": "g", "backstory": "b", "tools": ["probe"]} for n in ("A", "B")
        ],
        "tasks": [
            {"id": "one", "agent": "A", "description": "{{ctx.prompt}}", "expected_output": "x"},
            {"id": "two", "agent": "B", "description": "write", "expected_output": "y", "context": ["one"]},
        ],
        **extra,
    }


@pytest.fixture
def probe(monkeypatch):
    """The tool id `probe`: one shared object for every agent and run, as `article_fetch` is."""
    from crewai.tools import tool

    from crewaimeat import crew_def

    ran: list[str] = []

    @tool("probe")
    def _probe(q: str) -> str:
        """Look something up."""
        ran.append(q)
        if q == "boom":
            raise RuntimeError("the source is down")
        return f"found {q}"

    monkeypatch.setitem(crew_def.TOOL_REGISTRY, "probe", lambda _agent, _ctx: [_probe])
    return SimpleNamespace(ran=ran, tool=_probe)


class _Harness:
    """`calls` tool calls per task, then the task's answer; as native tool calls or as ReAct text.

    `crew` is what the node answers to `GET /v1/agents/<name>/crew` (an exception is raised), and `reads`
    counts those reads. With `revision` the definition is published on the node under that number and each
    run is built from the node's copy (`json_agent.Definition`), as a node-defined agent's is."""

    def __init__(
        self,
        monkeypatch,
        tmp_path,
        doc,
        *,
        calls=3,
        native=False,
        answer="The answer is here.",
        notify=None,
        crew=None,
        revision=None,
    ):
        from crewai import Agent, BaseLLM
        from crewai.events.listeners.tracing.utils import set_suppress_tracing_messages

        from crewaimeat import aimeat_crew as ac
        from crewaimeat import json_agent, notify_tool, run_stats
        from crewaimeat.crew_def import crewspec_from_json

        set_suppress_tracing_messages(True)
        self.seen: list[str] = []
        self.calls: list[tuple[str, dict]] = []
        turn = {"n": 0}
        harness = self

        class _Model(BaseLLM):
            def call(self, messages, **_kw):
                harness.seen.append(str(messages))
                self._track_token_usage_internal({"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12})
                turn["n"] += 1
                k = turn["n"] % (calls + 1)
                if k == 0:
                    return answer if native else f"Thought: done\nFinal Answer: {answer}"
                q = json.dumps({"q": f"q{turn['n']}"})
                if native:
                    return [{"id": f"c{turn['n']}", "type": "function", "function": {"name": "probe", "arguments": q}}]
                return f"Thought: look\nAction: probe\nAction Input: {q}"

            def supports_function_calling(self):
                return native

            def supports_stop_words(self):
                return False

        self.model = _Model(model="stub")

        def call(_agent, name, payload, **_kw):
            self.calls.append((name, payload))
            if name == "aimeat_notify":
                return notify if notify is not None else {"ok": True, "emailed": "not_asked"}
            return {"ok": True}

        self.crew = crew
        self.reads: list[str] = []

        def rest(_agent, method, path, *_x, **_k):
            if not path.endswith("/crew"):
                return {"refusals": []}
            self.reads.append(f"{method} {path}")
            if isinstance(self.crew, Exception):
                raise self.crew
            return self.crew

        self.stats = tmp_path / "stats"
        captured: dict = {}
        monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "home"))
        monkeypatch.setattr(run_stats, "stats_dir", lambda: self.stats)
        monkeypatch.setattr(ac, "_aimeat_call", call)
        monkeypatch.setattr(notify_tool, "_aimeat_call", call)
        monkeypatch.setattr(ac, "_aimeat_rest", rest)
        monkeypatch.setattr(ac, "get_llm", lambda *a, **k: self.model)
        monkeypatch.setattr("crewaimeat.llm.report_road", lambda *_a: None)
        monkeypatch.setattr(ac, "run_crew_daemon", lambda *a, **k: captured.update(k))
        monkeypatch.setattr(ac, "_acquire_single_instance", lambda *_a: True)
        monkeypatch.setattr(ac, "_wait_for_auth", lambda *_a: None)
        monkeypatch.setattr(ac, "_serve_attach_bridge", lambda *_a: None)
        monkeypatch.setattr(ac, "ensure_serve", lambda **_k: {"port": 1})
        monkeypatch.setattr(ac, "_onboarding_state", lambda *_a: (True, 0))
        spec = crewspec_from_json(doc, owner="o")
        if revision is not None:
            self.publish(doc, revision)
            monkeypatch.setattr(json_agent, "read_owner_key_strict", lambda *_a, **_k: self.stored)
            spec.build_domain = json_agent.Definition(doc["agent_name"], doc, revision).build
        ac.run_crew(spec)
        self.build = captured["build_crew"]
        self.liaison = Agent(role="liaison", goal="g", backstory="b", llm=self.model)

    def publish(self, doc, revision):
        """The definition as the node's own publish route stores it."""
        self.stored = {"version": 1, "agent_name": doc["agent_name"], "doc": doc, "revision": revision}

    def recent(self) -> list[dict]:
        """The runs in the statistics record as it was last written to the node."""
        [*_, last] = [p for p in self.payloads("aimeat_memory_write") if p["key"].endswith(".statistics.custom.runs")]
        return last["value"]["recent"]

    def run(self, task=None):
        from contextlib import nullcontext

        from aimeat_crewai.liaison_handle import LiaisonHandle, liaison_for

        task = dict(task or TASK)
        return self.build(task, liaison_for(self.build, LiaisonHandle(lambda: nullcontext(self.liaison)))).kickoff()

    def payloads(self, name: str) -> list[dict]:
        return [p for n, p in self.calls if n == name]

    def published(self) -> str:
        return [
            str(p["value"])
            for p in self.payloads("aimeat_memory_write")
            if str(p.get("key", "")).endswith("latest_output")
        ][-1]

    def line(self) -> dict:
        from crewaimeat import run_stats

        return run_stats.read(root=self.stats)[-1]


# ---- the field ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "says"),
    [
        ({"probe": 2}, None),
        ("5", "must be an object"),
        ({}, "must be an object"),
        ({"probe": 0}, "tool_limits.probe: must be a whole number above 0"),
        ({"probe": True}, "tool_limits.probe"),
        ({"probe": 1.5}, "tool_limits.probe"),
        ({"web": 5}, "no agent has the tool 'web'"),
    ],
)
def test_the_field_is_checked_by_name(probe, value, says):
    from crewaimeat.crew_def import validate_crew_doc

    errors = validate_crew_doc(_doc(tool_limits=value))
    assert errors == [] if says is None else any(says in e for e in errors), errors


def test_the_field_is_checked_beside_a_broken_agent_list():
    from crewaimeat.tool_limits import validation_errors

    for agents in (None, "x", [None, {"tools": "web"}, {"tools": [1]}]):
        assert validation_errors({"agents": agents, "tool_limits": {"web": 1}})


def test_the_runtime_says_it_honours_the_field():
    from crewaimeat.runtime_features import FEATURES

    assert "tool_limits" in FEATURES


# ---- the number holds for the run -----------------------------------------------------------------


@pytest.mark.parametrize("native", [False, True], ids=["react", "native"])
def test_two_agents_share_one_number_and_the_run_goes_on(monkeypatch, tmp_path, probe, native):
    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 2}), native=native)
    h.run()
    assert len(probe.ran) == 2, probe.ran
    assert any("LIMIT REACHED, NOTHING RAN" in m for m in h.seen), "the model is told"
    assert h.payloads("aimeat_task_complete") and not h.payloads("aimeat_task_fail")
    assert h.published().startswith("The answer is here.") and NOTE in h.published()
    assert NOTE in json.dumps(h.payloads("aimeat_task_complete")[-1])
    assert h.line()["tool_limits"] == {"probe": {"limit": 2, "used": 2, "refused": 4}}
    assert h.line()["outcome"] == "ok"


def test_the_next_run_starts_from_zero_and_leaves_the_shared_tool_alone(monkeypatch, tmp_path, probe):
    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 2}))
    h.run()
    h.run(dict(TASK, id="t2"))
    assert len(probe.ran) == 4
    assert probe.tool.run(q="outside") == "found outside"


def test_a_number_that_was_enough_says_nothing(monkeypatch, tmp_path, probe):
    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 6}))
    h.run()
    assert len(probe.ran) == 6
    assert h.published() == "The answer is here."
    assert "tool_limits" not in h.line() and not h.payloads("aimeat_notify")


def test_a_definition_without_the_field_does_not_change(monkeypatch, tmp_path, probe):
    h = _Harness(monkeypatch, tmp_path, _doc())
    h.run()
    assert len(probe.ran) == 6 and h.published() == "The answer is here."
    assert "tool_limits" not in h.line() and not h.payloads("aimeat_notify")


def test_calls_at_the_same_time_do_not_pass_the_number():
    from crewaimeat.tool_limits import Limits

    limits = Limits({"probe": 7})
    gate = threading.Barrier(16)

    def one(_):
        gate.wait()
        return [limits.claim(["probe"]) for _ in range(25)]

    with ThreadPoolExecutor(16) as pool:
        answers = [a for batch in pool.map(one, range(16)) for a in batch]
    assert answers.count(None) == 7
    assert limits.reached() == {"probe": {"limit": 7, "used": 7, "refused": 393}}


def _held(limits, *built):
    return limits.hold([t for _, t in built], list(built))


def test_a_failed_call_counts(probe):
    from crewaimeat.tool_limits import Limits

    [held] = _held(Limits({"probe": 1}), ("probe", probe.tool))
    with pytest.raises(RuntimeError):
        held.run(q="boom")
    assert "LIMIT REACHED" in held.run(q="again") and probe.ran == ["boom"]


def test_every_tool_an_id_builds_draws_on_its_one_number_and_a_class_tool_is_held_too():
    from crewai.tools import BaseTool

    from crewaimeat.tool_limits import Limits

    class _Look(BaseTool):
        name: str = "look"
        description: str = "look"

        def _run(self, q: str) -> str:
            return f"{self.name} {q}"

    first, second, free = _Look(), _Look(name="read"), _Look(name="free")
    limits = Limits({"pair": 2})
    a, b, c = _held(limits, ("pair", first), ("pair", second), ("other", free))
    assert a.run(q="1") == "look 1"
    assert b.to_structured_tool().invoke({"q": "2"}) == "read 2"
    assert "LIMIT REACHED" in a.run(q="3") and "LIMIT REACHED" in b.run(q="4")
    assert c is free and c.run(q="5") == "free 5"
    assert first.run(q="6") == "look 6", "the factory's own object is not the one that is held"


def test_a_tool_two_ids_bring_counts_for_the_limited_one(probe):
    from crewaimeat.tool_limits import Limits

    limits = Limits({"narrow": 1})
    [held] = limits.hold([probe.tool], [("wide", probe.tool), ("narrow", probe.tool)])
    assert held.run(q="a") == "found a" and "LIMIT REACHED" in held.run(q="b")


def test_a_limited_browser_still_leaves_its_record(monkeypatch):
    """The record under the result is read from the browser the agent holds, which a limit has copied."""
    from crewaimeat import crew_def, fenced_browser

    given: list = []
    monkeypatch.setattr(
        fenced_browser, "record_guardrail", lambda tools: given.extend(tools) or (lambda out: (True, out))
    )
    doc = _doc(tool_limits={"browser": 1}, browser_domains=["example.com"])
    for a in doc["agents"]:
        a["tools"] = ["browser"]
    ctx = SimpleNamespace(prompt="p", today="", llm=None)
    agents, _tasks = crew_def.build_domain_from_json(doc, ctx)
    assert [id(t) for t in given] == [id(a.tools[0]) for a in agents]


# ---- the person is told ----------------------------------------------------------------------------


def test_the_owner_is_notified_once_for_a_definition_and_again_for_a_new_one(monkeypatch, tmp_path, probe):
    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 2}))
    h.run()
    h.run(dict(TASK, id="t2"))
    [notice] = h.payloads("aimeat_notify")
    assert notice["email"] is False and NOTE in notice["body"] and "limited" in notice["title"]
    names = [n for n, _ in h.calls]
    assert names.index("aimeat_notify") > names.index("aimeat_task_complete"), "after the task is closed"
    changed = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 1}))
    changed.run()
    assert len(changed.payloads("aimeat_notify")) == 1


def test_a_refused_notification_is_tried_again_and_does_not_fail_the_run(monkeypatch, tmp_path, probe):
    refused = {"ok": False, "error": {"code": "SCOPE_DENIED", "message": "notifications:send"}}
    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 2}), notify=refused)
    h.run()
    h.run(dict(TASK, id="t2"))
    assert len(h.payloads("aimeat_notify")) == 2 and not h.payloads("aimeat_task_fail")
    assert NOTE in h.published()


# ---- who sends the notification -------------------------------------------------------------------

NODE_TELLS = {"node_features": ["something_else", "tool_limit_notice"]}


def _left(revision):
    return {"by": "node", "revision": revision}


def test_a_node_that_sends_the_notice_is_left_to_it(monkeypatch, tmp_path, probe):
    """Every run of the revision says so: the node remembers what it told, the runtime does not."""
    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 2}), crew=NODE_TELLS, revision=7)
    h.run()
    h.run(dict(TASK, id="t2"))
    assert [r["tool_limits_notice"] for r in h.recent()] == [_left(7), _left(7)]
    assert [r["tool_limits"]["probe"]["refused"] for r in h.recent()] == [4, 4]
    assert not h.payloads("aimeat_notify")
    assert h.reads == ["GET /v1/agents/limited/crew"] * 2, "one read per run"
    assert NOTE in h.published() and h.line()["outcome"] == "ok" and not h.payloads("aimeat_task_fail")


@pytest.mark.parametrize(
    "crew",
    [
        {"published": {}},
        {"node_features": []},
        {"node_features": "tool_limit_notice"},
        {"ok": False, "error": {"code": "SCOPE_DENIED", "message": "This needs memory:read."}},
        None,
        RuntimeError("the tunnel is down"),
    ],
    ids=["older-node", "not-this-feature", "not-a-list", "refused", "no-answer", "raises"],
)
def test_without_the_node_s_word_the_runtime_tells_the_owner_itself(monkeypatch, tmp_path, probe, crew):
    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 2}), crew=crew, revision=7)
    h.run()
    assert h.reads and "tool_limits_notice" not in h.recent()[-1]
    [notice] = h.payloads("aimeat_notify")
    assert NOTE in notice["body"]
    names = [n for n, _ in h.calls]
    assert names.index("aimeat_notify") > names.index("aimeat_task_complete"), "after the task is closed"
    assert h.line()["outcome"] == "ok" and not h.payloads("aimeat_task_fail")


def test_a_run_without_a_revision_is_the_runtime_s_to_tell(monkeypatch, tmp_path, probe):
    """The node notifies only for the live revision, so a definition without a number is never told there."""
    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 2}), crew=NODE_TELLS)
    h.run()
    assert "tool_limits_notice" not in h.recent()[-1] and len(h.payloads("aimeat_notify")) == 1


def test_an_owner_the_runtime_has_told_is_not_told_again_by_the_node(monkeypatch, tmp_path, probe):
    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 2}), crew={}, revision=7)
    h.run()
    assert len(h.payloads("aimeat_notify")) == 1
    h.crew = NODE_TELLS  # the node was updated between the runs
    h.run(dict(TASK, id="t2"))
    assert len(h.payloads("aimeat_notify")) == 1
    assert not any("tool_limits_notice" in r for r in h.recent())


def test_a_run_that_was_refused_nothing_asks_the_node_nothing(monkeypatch, tmp_path, probe):
    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 6}), crew=NODE_TELLS, revision=7)
    h.run()
    assert not h.reads and not h.payloads("aimeat_notify")
    assert set(h.recent()[-1]) == {"at", "task", "path", "duration_s", "llm_requests", "tokens_total", "outcome"}
    assert not {"tool_limits", "tool_limits_notice"} & set(h.line())


def test_the_same_document_published_again_is_told_under_its_new_number(monkeypatch, tmp_path, probe):
    doc = _doc(tool_limits={"probe": 2})
    h = _Harness(monkeypatch, tmp_path, doc, crew=NODE_TELLS, revision=7)
    h.run()
    h.publish(doc, 8)
    h.run(dict(TASK, id="t2"))
    assert [r.get("tool_limits_notice") for r in h.recent()] == [_left(7), _left(8)]


def test_a_run_that_failed_still_says_who_tells(monkeypatch, tmp_path, probe):
    from crewaimeat import aimeat_crew as ac

    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 2}), crew=NODE_TELLS, revision=7)

    def refuse(*_a, **_k):
        raise RuntimeError("the close was refused")

    monkeypatch.setattr(ac, "_make_complete_cb", lambda *_a, **_k: refuse)
    with pytest.raises(RuntimeError, match="the close was refused"):
        h.run()
    assert h.line()["outcome"] == "error" and h.recent()[-1]["tool_limits_notice"] == _left(7)


def test_a_message_s_reply_carries_the_note(monkeypatch, tmp_path, probe):
    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 2}))
    h.run({"id": "msg-1", "title": "m", "description": "m", "_source": "message", "_original": {"id": "1"}})
    [reply] = h.payloads("aimeat_message_send")
    assert reply["content"].count(NOTE) == 1 and reply["content"].startswith("The answer is here.")


def test_the_model_s_answer_is_left_alone_and_json_gets_no_note(monkeypatch, tmp_path, probe):
    """A result a program reads stays JSON; the task's closing words say what the note would have."""
    h = _Harness(monkeypatch, tmp_path, _doc(tool_limits={"probe": 2}), answer='[{"key": "a", "value": 1}]')
    result = h.run()
    assert json.loads(str(result)) == json.loads(h.published()) == [{"key": "a", "value": 1}]
    assert NOTE in json.dumps(h.payloads("aimeat_task_complete")[-1])


def test_the_required_outcome_check_reads_the_answer_without_the_note(monkeypatch, tmp_path, probe):
    from crewaimeat import required_outcome

    monkeypatch.setattr(required_outcome, "record_versions", lambda *_a: {})
    doc = _doc(
        tool_limits={"probe": 2},
        required_outcome={"memory_prefix": "notes.", "namespace": "agent", "none_when": "NOTHING TO DO"},
    )
    h = _Harness(monkeypatch, tmp_path, doc, answer="NOTHING TO DO")
    h.run()
    assert not h.payloads("aimeat_task_fail") and h.payloads("aimeat_task_complete")
    assert "was reached" in h.published()


@pytest.mark.parametrize(
    ("text", "languages", "says"),
    [
        ("Haku on tehty ja tulos on tässä.", ["en"], "Työkalun web käyttöraja tuli täyteen: 1 kutsu tehtiin, 1 jäi"),
        (
            "The search is done and here it is.",
            ["fi"],
            "The limit for the tool web was reached: 1 call was made, 1 was",
        ),
        ("42", ["fi", "en"], "Työkalun web käyttöraja"),
        ("42", None, "The limit for the tool web"),
    ],
)
def test_the_note_is_in_the_language_of_the_result(text, languages, says):
    from crewaimeat.tool_limits import Limits

    limits = Limits({"web": 1}, {"capabilities": {"languages": languages}} if languages else {})
    limits.claim(["web"])
    assert limits.under(text) == text
    limits.claim(["web"])
    assert limits.under(text).startswith(text) and says in limits.under(text)


def test_the_node_s_summary_shows_which_run_met_its_limit(tmp_path):
    from crewaimeat import run_stats

    met = {"web": {"limit": 5, "used": 5, "refused": 3}}
    import unittest.mock as mock

    with mock.patch.object(run_stats, "stats_dir", lambda: tmp_path):
        run_stats.record("a", "t1", path="model", timer=run_stats.Timer())
        run_stats.record("a", "t2", path="model", timer=run_stats.Timer(), tool_limits=met)
        run_stats.record("a", "t3", path="model", timer=run_stats.Timer(), tool_limits=met, tool_limits_notice=_left(3))
        first, second, third = run_stats.rollup("a", root=tmp_path)["recent"]
    assert "tool_limits" not in first and second["tool_limits"] == met
    assert "tool_limits_notice" not in second and third["tool_limits_notice"] == _left(3)


def test_a_trial_says_it_too(monkeypatch, probe):
    from crewaimeat import crew_invoke

    monkeypatch.setattr("crewaimeat.llm.get_llm", lambda **_k: None)
    monkeypatch.setattr("crewaimeat.llm.resolved_model", lambda _l: "stub")

    class _Crew:
        def __init__(self, agents, **_k):
            self.agents = agents

        def kickoff(self):
            for a in self.agents:
                a.tools[0].run(q="x")
            return "The trial is over."

    monkeypatch.setattr("crewai.Crew", _Crew)
    ok, out = crew_invoke._run_trial(_doc(tool_limits={"probe": 1}), "p", agent_name="limited")
    assert ok and "1 call was made, 1 was not" in out["output"]
