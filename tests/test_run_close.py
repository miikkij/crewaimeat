"""A task run is closed in code: no model call for the liaison's "done", and every run leaves one statistics line.

Through `run_crew`'s real builder and a real crewai kickoff; only the model and the node are stubs. The model
counts its calls, which is the number this change is about (spec doc-mxjmoayizfx0, phase 1).
"""

from __future__ import annotations

import pytest

pytest.importorskip("crewai")


class _Harness:
    def __init__(self, monkeypatch, tmp_path, *, on_task=None, mode=None):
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
                # Count like a real endpoint does, so the run's statistics have something to read.
                self._track_token_usage_internal({"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12})
                return "Thought: done" + chr(10) + "Final Answer: the work"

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
        # The start says the model road to the node (llm.report_road); not what this test is about.
        monkeypatch.setattr("crewaimeat.llm.report_road", lambda *_a: None)
        monkeypatch.setattr(ac, "run_crew_daemon", lambda *a, **k: captured.update(k))
        monkeypatch.setattr(ac, "_acquire_single_instance", lambda *_a: True)
        monkeypatch.setattr(ac, "_wait_for_auth", lambda *_a: None)
        monkeypatch.setattr(ac, "_serve_attach_bridge", lambda *_a: None)
        monkeypatch.setattr(ac, "ensure_serve", lambda **_k: {"port": 1})
        monkeypatch.setattr(ac, "_onboarding_state", lambda *_a: (True, 0))
        doc = {
            "agent_name": "closer",
            "agents": [{"name": "E", "role": "r", "goal": "g", "backstory": "b"}],
            "tasks": [{"id": "t", "agent": "E", "description": "{{ctx.prompt}}", "expected_output": "x"}],
        }
        spec = crewspec_from_json(doc, owner="o")
        if on_task is not None:
            spec.on_task = on_task
        if mode is not None:
            spec.mode = mode
        ac.run_crew(spec)
        self.build = captured["build_crew"]
        self.propose = captured["build_propose_crew"]
        self.liaison = Agent(role="liaison", goal="g", backstory="b", llm=self.model)
        self.handle = None

    def _handle(self):
        # The daemon's own handle (aimeat-crewai 0.45.0): it loads the liaison at the first get().
        from contextlib import nullcontext

        from aimeat_crewai.liaison_handle import LiaisonHandle

        self.handle = LiaisonHandle(lambda: nullcontext(self.liaison), label="closer")
        return self.handle

    def run(self, task: dict):
        from aimeat_crewai.liaison_handle import liaison_for

        phase = self.build(task, liaison_for(self.build, self._handle()))
        return phase, phase.kickoff()

    def plan(self, task: dict):
        from aimeat_crewai.liaison_handle import liaison_for

        return self.propose(task, liaison_for(self.propose, self._handle()))

    def tools(self, *names: str) -> list[str]:
        return [t for t, _ in self.calls if t in names]

    def lines(self) -> list[dict]:
        from crewaimeat import run_stats

        return run_stats.read(root=self.stats)


TASK = {"id": "t1", "description": "do it", "title": "do it", "status": "active"}


def test_a_task_run_asks_the_model_only_for_the_work(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path)
    phase, _ = h.run(dict(TASK))
    assert len(h.prompts) == 1, "one domain task, one model call: no liaison 'done'"
    assert "single word: done" not in " ".join(h.prompts)
    assert all(t.agent.role != "liaison" for t in phase.tasks), "the liaison has no task in a task run"
    assert any(a.role == "liaison" for a in phase.agents), "but stays in the crew for delegation"
    assert h.tools("aimeat_task_complete") == ["aimeat_task_complete"], "and the task is closed in code"


def test_the_close_follows_the_deliverable(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path)
    h.run(dict(TASK))
    order = [
        t
        for t, p in h.calls
        if t == "aimeat_task_complete" or (t == "aimeat_memory_write" and "latest_output" in p["key"])
    ]
    assert order == ["aimeat_memory_write", "aimeat_task_complete"]


def test_a_model_run_leaves_one_line_and_the_agents_rollup(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path)
    h.run(dict(TASK))
    h.run(dict(TASK, id="t2"))
    first, second = h.lines()
    assert first["path"] == "model" and first["task"] == "t1" and first["outcome"] == "ok"
    assert (first["llm_requests"], first["tokens_total"]) == (1, 12), "one call, and its tokens"
    assert (second["llm_requests"], second["tokens_total"]) == (1, 12), "a run counts its own, not the LLM's life"
    rollups = [p for t, p in h.calls if t == "aimeat_memory_write" and p["key"].endswith(".statistics.custom.runs")]
    assert rollups and rollups[-1]["value"]["runs"] == 2 and rollups[-1]["visibility"] == "owner"


def test_a_run_answered_in_code_asks_no_model_and_is_counted(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, on_task=lambda task: "done in code")
    phase, result = h.run(dict(TASK))
    assert result == "done in code" and h.prompts == []
    assert h.tools("aimeat_task_complete") == ["aimeat_task_complete"]
    [line] = h.lines()
    assert line["path"] == "deterministic" and line["llm_requests"] == 0


# THE LIAISON IS LOADED ONLY WHERE A CREW IS BUILT (aimeat-crewai 0.45.0, `@lazy_liaison`). Its load is
# an MCP session, a tool list and a tool object per tool: 2.6-3.0 s and 5 requests per run, measured.


def test_both_builders_take_the_daemons_handle(monkeypatch, tmp_path):
    from aimeat_crewai.liaison_handle import wants_handle

    h = _Harness(monkeypatch, tmp_path)
    assert wants_handle(h.build) and wants_handle(h.propose)


def test_a_run_answered_in_code_loads_no_liaison(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, on_task=lambda task: "done in code")
    _, result = h.run(dict(TASK))
    assert result == "done in code"
    assert not h.handle.loaded, "no crew was built, so the liaison's tools were never listed"


def test_a_run_the_model_does_loads_the_liaison_once_and_puts_it_first(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, on_task=lambda task: None)  # None: the model does this one
    phase, _ = h.run(dict(TASK))
    assert h.handle.loaded
    assert phase.agents[0] is h.liaison and len(phase.agents) == 2


def test_a_task_runners_plan_loads_no_liaison(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, mode="task-runner")
    h.plan({"id": "t1", "title": "do it", "description": "do it", "status": "active"}).kickoff()
    assert not h.handle.loaded
    assert h.tools("aimeat_task_propose_todos") == ["aimeat_task_propose_todos"], "the plan is sent in code"


def test_a_plan_a_person_reads_first_is_written_with_the_liaison(monkeypatch, tmp_path):
    from crewaimeat import aimeat_crew as ac

    seen: list = []
    monkeypatch.setattr(ac, "_default_propose_crew", lambda task, liaison: seen.append(liaison) or "crew")
    h = _Harness(monkeypatch, tmp_path, mode="interactive")
    assert h.plan({"id": "t1", "title": "do it", "description": "do it", "status": "queued"}) == "crew"
    assert seen == [h.liaison], "the package's propose crew is handed the loaded Agent, not the handle"


def _tool_that_writes(monkeypatch, calls: int):
    """An `on_task` whose tool writes with a model of its own, as the newspaper's writers do: it calls
    `get_llm()` inside the tool and no crew is kicked off."""
    from crewai import BaseLLM

    from crewaimeat import llm as llm_mod

    class _ToolModel(BaseLLM):
        def call(self, messages, **_kw):
            self._track_token_usage_internal({"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120})
            llm_mod._LAST_RESPONSE_MODEL.set("deepseek/deepseek-v4.1-flash")  # what the response reported
            llm_mod._LAST_SERVED_PROVIDER.set("openrouter")
            return "an article"

    monkeypatch.setattr(llm_mod, "_build_llm", lambda *_a, **_k: _ToolModel(model="configured/head"))

    def on_task(task):
        llm = llm_mod.get_llm(for_tool_use=False)
        return " ".join(llm.call([{"role": "user", "content": "write"}]) for _ in range(calls)) or "fetched, no writing"

    return on_task


def test_a_run_whose_tool_writes_with_a_model_names_it_and_counts_it(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, on_task=_tool_that_writes(monkeypatch, calls=2))
    _, result = h.run(dict(TASK))
    assert result == "an article an article" and h.prompts == [], "the crew's own model was not asked"
    [close] = [p for t, p in h.calls if t == "aimeat_task_complete"]
    assert (close["model"], close["provider"]) == ("deepseek/deepseek-v4.1-flash", "openrouter")
    [line] = h.lines()
    assert line["path"] == "deterministic", "the loop is still code"
    assert (line["llm_requests"], line["tokens_in"], line["tokens_out"], line["tokens_total"]) == (2, 200, 40, 240)
    assert line["model"] == "deepseek/deepseek-v4.1-flash"


def test_a_run_whose_tool_calls_no_model_names_none(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, on_task=_tool_that_writes(monkeypatch, calls=0))
    h.run(dict(TASK))
    [close] = [p for t, p in h.calls if t == "aimeat_task_complete"]
    assert "model" not in close and "provider" not in close, "no model is named for work no model did"
    [line] = h.lines()
    assert line["llm_requests"] == 0 and line["model"] is None


def test_each_run_counts_its_own_tool_calls(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, on_task=_tool_that_writes(monkeypatch, calls=1))
    h.run(dict(TASK))
    h.run(dict(TASK, id="t2"))
    assert [(line["task"], line["llm_requests"], line["tokens_total"]) for line in h.lines()] == [
        ("t1", 1, 120),
        ("t2", 1, 120),
    ]


THREAD = "0b5c9f5e-2f4d-4c8a-9a1e-3d2b1c0a9f8e"


def _message(**original):
    return {
        "id": "msg-1",
        "description": "hei",
        "_source": "message",
        "_original": {"id": "m1", "from": "jouni", **original},
    }


def _replies(h):
    return [p for t, p in h.calls if t == "aimeat_message_send"]


def test_a_message_run_is_answered_in_its_thread_in_code(monkeypatch, tmp_path):
    """Jouni 2026-12-12 (Q3): the reply is the deliverable, sent in code; the liaison writes nothing."""
    h = _Harness(monkeypatch, tmp_path)
    phase, _ = h.run(_message(thread_id=THREAD))
    assert len(h.prompts) == 1, "the work's one call, and no liaison summary"
    assert all(t.agent.role != "liaison" for t in phase.tasks)
    [reply] = _replies(h)
    assert reply["content"] == "the work" and reply["thread_id"] == THREAD
    assert reply["ai_provenance"]["level"] == "ai-generated"
    assert h.tools("aimeat_task_complete") == [], "a message is no task to complete"
    assert h.lines()[0]["source"] == "message"


def test_a_message_answered_in_code_says_no_model_wrote_it(monkeypatch, tmp_path):
    h = _Harness(monkeypatch, tmp_path, on_task=lambda task: "done in code")
    h.run(_message())
    assert h.prompts == []
    [reply] = _replies(h)
    assert reply["content"] == "done in code" and "thread_id" not in reply
    assert reply["ai_provenance"]["level"] == "machine"


def test_an_undelivered_reply_fails_the_run(monkeypatch, tmp_path):
    from crewaimeat import aimeat_crew as ac

    h = _Harness(monkeypatch, tmp_path, on_task=lambda task: "x")
    real = ac._aimeat_call
    monkeypatch.setattr(
        ac, "_aimeat_call", lambda a, t, p, **k: None if t == "aimeat_message_send" else real(a, t, p, **k)
    )
    with pytest.raises(RuntimeError, match="not delivered"):
        h.run(_message())
    assert h.lines()[-1]["outcome"] == "error"


def test_a_reply_longer_than_the_node_takes_says_where_the_rest_is():
    from crewaimeat import aimeat_crew as ac

    long = "x" * (ac.MESSAGE_MAX_CHARS + 10)
    out = ac._message_reply(long, "crews.a.k.latest_output")
    assert len(out) == ac.MESSAGE_MAX_CHARS and out.endswith("`crews.a.k.latest_output`.")
    assert ac._message_reply("short", "k") == "short"
    assert "nothing was written" in ac._message_reply("  ", "k")


def test_a_failed_close_fails_the_run_and_is_counted(monkeypatch, tmp_path):
    from crewaimeat import aimeat_crew as ac

    h = _Harness(monkeypatch, tmp_path)

    def boom(*_a, **_k):
        def _cb(_out):
            raise RuntimeError("node refused the close")

        return _cb

    monkeypatch.setattr(ac, "_make_complete_cb", boom)
    with pytest.raises(RuntimeError, match="refused the close"):
        h.run(dict(TASK))
    [line] = h.lines()
    assert line["outcome"] == "error" and "refused the close" in line["error"]
