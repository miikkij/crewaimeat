"""A worker's start writes the agent's capabilities, services, offers, README and model road only when they
changed, and a run answered in code chooses no model (suositus 02, 2026-12-20).

Through `run_crew`'s real start and builder; the node is a recorder whose answers each test sets, and the
connector home is the test's own (conftest), which is where the digests are kept (crewaimeat.published).
Each kind is held to the same three things: unchanged content is not written, changed content is, and a
write the node did not take is tried again at the next start.
"""

from __future__ import annotations

import pytest

pytest.importorskip("crewai")

AGENT = "pubber"
CAPS = {"technical": [{"name": "pubber", "type": "skill"}], "domain": ["publishing on change"], "languages": ["en"]}
SERVICES = [{"name": "publish", "description": "publishes on change"}]
OFFER = {
    "id": "publish-on-change",
    "title": "Publish only what changed",
    "ask": "Give me a value and I publish it when it differs.",
    "example": "value: 1",
    "cost": "cheap",
    "latency": "seconds",
    "repeatability": "idempotent",
    "verification": "ungated",
    "consequences": [],
    "sample": "authored sample",
}
README = "# pubber\n\nPublishes on change."

WRITES = {
    "capabilities": "aimeat_agent_capabilities_report",
    "services": "aimeat_onboarding_declare_services",
    "readme": "readme",
    "offers": "offers",
    "llm_road": "aimeat_agent_runtime_report",
}


class _Node:
    """The node as the calls a start makes. `refuse` names the writes it does not take."""

    def __init__(self):
        self.calls: list[tuple[str, object]] = []
        self.refuse: set[str] = set()
        self.latest_output = "the first deliverable"

    def call(self, agent, tool, payload, **_kw):
        kind = "readme" if tool == "aimeat_memory_write" and str(payload.get("key", "")).endswith(".readme") else tool
        self.calls.append((kind, payload))
        if kind in self.refuse:
            return {"ok": False, "error": {"code": "SCOPE_DENIED"}} if kw_return_error(_kw) else None
        if tool == "aimeat_onboarding_status":
            return {"summary": {"completable": True}}
        if tool == "aimeat_memory_list":
            return {"items": [{"key": f"crews.{AGENT}.x.latest_output", "value": self.latest_output}]}
        return {"ok": True}

    def rest(self, agent, method, path, body=None, **_kw):
        kind = "offers" if method == "PUT" and path.endswith("/offers") else f"{method} {path}"
        self.calls.append((kind, body))
        if kind in self.refuse:
            return {"ok": False, "http_status": 403, "error": {"code": "SCOPE_DENIED", "message": "no"}}
        return {"refusals": []} if "/refusals" in path else {"ok": True}

    def writes(self) -> list[str]:
        kinds = set(WRITES.values())
        return [k for k, _ in self.calls if k in kinds]

    def payloads(self, kind: str) -> list:
        return [p for k, p in self.calls if k == kind]


def kw_return_error(kw: dict) -> bool:
    return bool(kw.get("return_error"))


class _Start:
    """`run_crew`'s start, as often as a test asks, in one connector home."""

    def __init__(self, monkeypatch, tmp_path):
        from crewaimeat import aimeat_crew as ac
        from crewaimeat import llm, offers, run_stats

        monkeypatch.chdir(tmp_path)  # the README cache is the working directory's
        self.node = _Node()
        self.models_chosen: list[dict] = []
        self.daemon: dict = {}
        self.onboarded = True
        node = self.node

        def get_llm(*a, **k):
            self.models_chosen.append(k)
            from crewai import BaseLLM

            class _Model(BaseLLM):
                def call(self, messages, **_kw):
                    return "Thought: done\nFinal Answer: the work"

                def supports_function_calling(self):
                    return False

                def supports_stop_words(self):
                    return False

            return _Model(model="stub/model")

        monkeypatch.setattr(run_stats, "stats_dir", lambda: tmp_path / "stats")
        monkeypatch.setattr(ac, "_aimeat_call", lambda *a, **k: node.call(*a, **k))
        monkeypatch.setattr(offers, "_aimeat_call", lambda *a, **k: node.call(*a, **k))
        monkeypatch.setattr(ac, "_aimeat_rest", lambda *a, **k: node.rest(*a, **k))
        monkeypatch.setattr(ac, "get_llm", get_llm)
        monkeypatch.setattr(llm, "get_llm", get_llm)
        monkeypatch.setattr(llm, "_node_road_choice", lambda _agent: self.road)
        monkeypatch.setattr(ac, "run_crew_daemon", lambda *a, **k: self.daemon.update(k))
        monkeypatch.setattr(ac, "_acquire_single_instance", lambda *_a: True)
        monkeypatch.setattr(ac, "_wait_for_auth", lambda *_a: None)
        monkeypatch.setattr(ac, "_serve_attach_bridge", lambda *_a: None)
        monkeypatch.setattr(ac, "_wait_for_serve", lambda *_a: None)
        monkeypatch.setattr(ac, "ensure_serve", lambda **_k: {"port": 1})
        monkeypatch.setattr(ac, "_onboarding_state", lambda *_a: (self.onboarded, 0 if self.onboarded else 3))
        monkeypatch.setattr(ac, "_onboarding_attempted_recently", lambda *_a: True)
        monkeypatch.setattr(ac, "_run_onboarding_only", lambda *_a, **_k: None)
        monkeypatch.setattr(ac, "_maybe_take_capability_test", lambda *_a, **_k: None)
        self.road = None
        self.fields = {"capabilities": CAPS, "services": SERVICES, "offer": OFFER, "readme_md": README}

    def spec(self, **over):
        from crewaimeat.aimeat_crew import CrewSpec

        fields = {**self.fields, **over}
        return CrewSpec(agent_name=AGENT, build_domain=_one_task_domain, **fields)

    def __call__(self, **over) -> list[str]:
        """One start; returns the writes it made."""
        from crewaimeat import aimeat_crew as ac
        from crewaimeat import llm_choice, llm_road

        llm_road.forget()  # a new worker is a new process: only the home remembers
        llm_choice.forget()
        self.node.calls.clear()
        ac.run_crew(self.spec(**over))
        return self.node.writes()


def _one_task_domain(ctx):
    from crewai import Agent, Task

    a = Agent(role="w", goal="g", backstory="b", llm=ctx.llm)
    return [a], [Task(description=ctx.prompt, expected_output="x", agent=a)]


@pytest.fixture
def start(monkeypatch, tmp_path):
    return _Start(monkeypatch, tmp_path)


# ── the store ────────────────────────────────────────────────────────────────────────────────────────


def test_the_store_remembers_only_what_it_is_told_and_forgets_on_request():
    from crewaimeat import published

    assert not published.unchanged("a#o@n", "readme", {"v": 1})
    published.remember("a#o@n", "readme", {"v": 1})
    assert published.unchanged("a#o@n", "readme", {"v": 1})
    assert not published.unchanged("a#o@n", "readme", {"v": 2})
    assert not published.unchanged("b#o@n", "readme", {"v": 1}), "another agent's digest is its own"
    published.forget("a#o@n", "readme")
    assert not published.unchanged("a#o@n", "readme", {"v": 1})


def test_key_order_is_not_a_change_and_an_unreadable_file_means_write():
    from crewaimeat import published

    published.remember("a", "capabilities", {"x": 1, "y": [1, 2]})
    assert published.unchanged("a", "capabilities", {"y": [1, 2], "x": 1})
    published.path_for("a").write_text("{not json", encoding="utf-8")
    assert not published.unchanged("a", "capabilities", {"x": 1, "y": [1, 2]})


@pytest.mark.parametrize(
    ("answer", "taken"),
    [(None, False), ({}, False), ({"ok": False, "error": {}}, False), ({"ok": True}, True), ({"key": "k"}, True)],
)
def test_only_an_answer_that_is_not_a_refusal_counts_as_taken(answer, taken):
    from crewaimeat import published

    assert published.accepted(answer) is taken


# ── the start ────────────────────────────────────────────────────────────────────────────────────────


def test_the_first_start_writes_everything_and_an_unchanged_one_nothing(start):
    first = start()
    assert sorted(first) == sorted(
        ["aimeat_onboarding_declare_services", "aimeat_agent_capabilities_report"]
        + ["offers", "readme", "aimeat_agent_runtime_report"]
    )
    assert start() == [], "nothing changed, so nothing is written"
    assert start() == []


@pytest.mark.parametrize(
    ("field", "value", "write"),
    [
        (
            "capabilities",
            {**CAPS, "domain": ["publishing on change", "a new skill"]},
            "aimeat_agent_capabilities_report",
        ),
        ("services", [*SERVICES, {"name": "second", "description": "another"}], "aimeat_onboarding_declare_services"),
        ("offer", {**OFFER, "title": "Publish only what changed, now in two languages"}, "offers"),
        ("readme_md", README + "\n\nA new paragraph.", "readme"),
    ],
)
def test_a_crew_file_change_is_written_at_the_next_start_and_only_it(start, field, value, write):
    start()
    assert start(**{field: value}) == [write]
    assert start(**{field: value}) == [], "and once taken, not again"


def test_the_changed_value_is_what_reaches_the_node(start):
    start()
    caps = {**CAPS, "domain": ["a new skill"]}
    start(capabilities=caps)
    [sent] = start.node.payloads("aimeat_agent_capabilities_report")
    assert sent["domain"] == ["a new skill"]


@pytest.mark.parametrize(
    "kind",
    [
        "aimeat_agent_capabilities_report",
        "aimeat_onboarding_declare_services",
        "offers",
        "readme",
        "aimeat_agent_runtime_report",
    ],
)
def test_a_write_the_node_did_not_take_is_tried_again_at_the_next_start(start, kind):
    start.node.refuse = {kind}
    assert kind in start()
    start.node.refuse = set()
    assert start() == [kind], "the refused write again, and only it"
    assert start() == []


def test_a_change_of_model_road_is_reported_once(start):
    start()
    start.road = {"kind": "node"}
    assert start() == ["aimeat_agent_runtime_report"]
    [sent] = start.node.payloads("aimeat_agent_runtime_report")
    assert sent["llm"] == "node"
    assert start() == []


def test_a_start_that_drove_hello_integration_writes_capabilities_and_services_again(start):
    start()
    start.onboarded = False  # the node says onboarding is incomplete: the drive reports generic capabilities
    writes = start()
    assert "aimeat_agent_capabilities_report" in writes
    start.onboarded = True
    assert start() == []


def test_the_start_chooses_no_model(start):
    from crewaimeat.llm import DeferredLLM

    start()
    assert start.models_chosen == [], "no README to expand and no model to build at a start"
    liaison_llm = start.daemon["llm"]
    assert isinstance(liaison_llm, DeferredLLM) and not liaison_llm.chosen


# ── the run ──────────────────────────────────────────────────────────────────────────────────────────


TASK = {"id": "t1", "description": "do it", "title": "do it", "status": "active"}


def _run(start, task=None):
    from crewai import Agent

    liaison = Agent(role="liaison", goal="g", backstory="b", llm=start.daemon["llm"])
    phase = start.daemon["build_crew"](dict(task or TASK), liaison)
    return phase.kickoff()


def test_a_run_answered_in_code_chooses_no_model_and_sets_no_temperature(start, capsys):
    start(on_task=lambda task: "done in code", temperature=0.2)
    capsys.readouterr()
    assert _run(start) == "done in code"
    assert start.models_chosen == []
    assert "temperature" not in capsys.readouterr().err
    assert start.node.payloads("aimeat_task_complete"), "and the task is still closed in code"


def test_a_run_the_code_hands_to_the_model_chooses_it_with_the_crews_temperature(start, capsys):
    start(on_task=lambda task: None, temperature=0.2)
    _run(start)
    # The work's model with the crew's temperature; then the liaison's, which crewai asks whether it calls
    # tools when it sets up the crew's agents at the kickoff (it was chosen at the start before).
    assert [k.get("temperature") for k in start.models_chosen] == [0.2, None]
    assert "enforced temperature=0.2" in capsys.readouterr().err


def test_the_offer_sample_follows_the_run_and_only_when_it_changed(start):
    from crewaimeat import aimeat_crew as ac

    spec = start.spec()
    start()
    start.node.calls.clear()
    _run(start)
    ac._refresh_offer_sample(spec)
    assert start.node.writes() == [], "the run's output is the sample the start already put on"

    start.node.latest_output = "a newer deliverable"
    start.node.calls.clear()
    _run(start, dict(TASK, id="t2"))
    ac._refresh_offer_sample(spec)
    assert start.node.writes() == ["offers"]
    [sent] = start.node.payloads("offers")
    assert sent["offers"][0]["deliverable"]["sample"] == "a newer deliverable"


def test_a_refused_sample_is_put_on_after_the_next_run(start):
    from crewaimeat import aimeat_crew as ac

    spec = start.spec()
    start()
    start.node.latest_output = "a newer deliverable"
    start.node.refuse = {"offers"}
    _run(start)
    ac._refresh_offer_sample(spec)
    start.node.refuse = set()
    start.node.calls.clear()
    _run(start, dict(TASK, id="t2"))
    ac._refresh_offer_sample(spec)
    assert start.node.writes() == ["offers"]


def test_no_run_means_no_sample_refresh(start):
    from crewaimeat import aimeat_crew as ac

    start()
    start.node.calls.clear()
    ac._refresh_offer_sample(start.spec())
    assert start.node.calls == [], "nothing was published, so nothing is read"


# ── the agent's files ────────────────────────────────────────────────────────────────────────────────


def test_a_deleted_agents_digests_go_with_its_other_runtime_files(tmp_path):
    from crewaimeat import agent_files, published

    ident = "gone#owner@node"
    published.remember(ident, "readme", "x")
    assert published.path_for(ident) in agent_files.runtime_files(tmp_path, [ident])
