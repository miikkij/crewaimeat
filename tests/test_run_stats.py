"""crewaimeat.run_stats: one line per run, summed per agent, published as the agent's own rollup."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from crewaimeat import run_stats


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(run_stats, "stats_dir", lambda: tmp_path / "stats")
    return tmp_path / "stats"


def test_a_run_is_one_line(home):
    t = run_stats.Timer()
    rec = run_stats.record(
        "joker", "t1", path="model", timer=t, usage={"llm_requests": 4, "tokens_total": 900}, model="m"
    )
    [f] = list(home.glob("runs-*.jsonl"))
    [line] = f.read_text(encoding="utf-8").splitlines()
    assert json.loads(line) == rec
    assert rec["path"] == "model" and rec["llm_requests"] == 4 and rec["tokens_in"] == 0 and rec["outcome"] == "ok"


def test_summary_splits_the_paths(home):
    t = run_stats.Timer()
    run_stats.record("a", "1", path="model", timer=t, usage={"llm_requests": 3, "tokens_total": 100})
    run_stats.record("a", "2", path="deterministic", timer=t)
    run_stats.record("a", "3", path="deterministic", timer=t, outcome="error", error="boom")
    run_stats.record("b", "4", path="model", timer=t, usage={"llm_requests": 1, "tokens_total": 10})
    s = run_stats.summarize(run_stats.read())
    assert s["a"]["runs"] == 3 and s["a"]["model"] == 1 and s["a"]["deterministic"] == 2
    assert (
        s["a"]["failed"] == 1 and s["a"]["llm_requests"] == 3 and s["a"]["deterministic_share"] == pytest.approx(0.667)
    )
    assert s["b"]["tokens_total"] == 10
    assert run_stats.read(agent="b")[0]["task"] == "4"


def test_rollup_carries_the_last_runs(home):
    t = run_stats.Timer()
    for i in range(15):
        run_stats.record("a", str(i), path="deterministic", timer=t)
    r = run_stats.rollup("a")
    assert r["runs"] == 15 and len(r["recent"]) == run_stats.RECENT and r["recent"][-1]["task"] == "14"
    assert run_stats.rollup("nobody")["runs"] == 0


def test_publishing_writes_the_agents_own_key_and_never_raises(home):
    calls = []
    run_stats.publish_rollup("a", lambda *a: calls.append(a), "agents.a.statistics.custom.runs")
    [(agent, tool, payload)] = calls
    assert (agent, tool, payload["key"], payload["visibility"]) == (
        "a",
        "aimeat_memory_write",
        "agents.a.statistics.custom.runs",
        "owner",
    )

    def boom(*_a):
        raise RuntimeError("node down")

    run_stats.publish_rollup("a", boom, "k")  # no exception


def test_a_disk_that_refuses_does_not_fail_the_run(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(run_stats, "stats_dir", lambda: blocker / "stats")
    assert run_stats.record("a", "1", path="model", timer=run_stats.Timer())["agent"] == "a"


def test_usage_of_a_finished_crew():
    um = SimpleNamespace(
        successful_requests=2, prompt_tokens=50, completion_tokens=7, total_tokens=57, cached_prompt_tokens=0
    )
    assert run_stats.usage_of(SimpleNamespace(usage_metrics=um)) == {
        "llm_requests": 2,
        "tokens_in": 50,
        "tokens_out": 7,
        "tokens_total": 57,
        "tokens_cached": 0,
    }
    assert run_stats.usage_of(object()) == {}


def test_cli_prints_a_table(home, capsys):
    run_stats.record("a", "1", path="deterministic", timer=run_stats.Timer())
    assert run_stats.main([]) == 0
    out = capsys.readouterr().out
    assert "ALL" in out and "100%" in out


def test_a_provider_chain_reports_what_its_endpoints_counted():
    """crewai asks the agent's LLM for usage; for a chain that is the wrapper, which makes no call itself."""
    from crewaimeat.llm import MultiProviderLLM

    chain = MultiProviderLLM(
        [
            {"model": "openai/first", "label": "a", "context": 1000, "api_key": "k"},
            {"model": "openai/second", "label": "b", "context": 1000, "api_key": "k"},
        ],
        temperature=0.2,
    )
    chain._llms[0]._track_token_usage_internal({"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10})
    chain._llms[1]._track_token_usage_internal({"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})
    um = chain.get_token_usage_summary()
    assert (um.prompt_tokens, um.completion_tokens, um.total_tokens, um.successful_requests) == (8, 4, 12, 2)


def _counting_llm():
    from crewai import BaseLLM

    class _Model(BaseLLM):
        def call(self, messages, **_kw):
            self._track_token_usage_internal({"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6})
            return "ok"

    return _Model(model="configured/id")


def test_code_calls_count_an_llm_from_where_the_run_took_it():
    """An LLM that lived before the run (a resident thread keeps one) adds only what this run asked."""
    llm = _counting_llm()
    llm.call("before the run")
    with run_stats.code_calls() as ledger:
        run_stats.watch_llm(llm)
        run_stats.watch_llm(llm)  # handed twice, counted once
        llm.call("in the run")
        llm.call("in the run")
    assert ledger.calls == 2
    assert ledger.usage() == {
        "llm_requests": 2,
        "tokens_in": 10,
        "tokens_out": 2,
        "tokens_total": 12,
        "tokens_cached": 0,
    }


def test_code_calls_with_no_call_name_no_model():
    with run_stats.code_calls() as ledger:
        run_stats.watch_llm(_counting_llm())
    assert ledger.served() is None and ledger.usage().get("llm_requests") == 0


def test_an_llm_built_outside_a_run_is_left_as_it_is():
    llm = _counting_llm()
    run_stats.watch_llm(llm)
    assert "call" not in vars(llm), "no ledger is open, so nothing is wrapped"


def test_a_call_from_another_thread_is_counted():
    import threading

    llm = _counting_llm()
    with run_stats.code_calls() as ledger:
        run_stats.watch_llm(llm)
        t = threading.Thread(target=lambda: llm.call("from a worker thread"))
        t.start()
        t.join()
    assert ledger.calls == 1 and ledger.usage()["llm_requests"] == 1
