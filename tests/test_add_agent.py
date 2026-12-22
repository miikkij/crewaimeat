"""`crewaimeat add <agent>`: what it asks for, through whom, and how each ending is told.

Deterministic: the connector and the node are faked at the module's own functions. The same command
against a real node and a real connector is tests/test_add_agent_live.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from crewaimeat import add_agent, concierge_propose, llm_choice

URL = "https://node.example/v1/home?new-agent=1&proposal=p1"
CREW = '''"""support-bot: answers support questions from the handbook."""
AGENT_NAME = "support-bot"
TOOLS = ["memory", "schedule"]
RUN_MODE = "spawn"
def build_domain(ctx):
    return [], []
def run():
    pass
'''


class World:
    def __init__(self) -> None:
        self.identities: list[str] | None = ["concierge#alice@n"]
        self.home = (1, False)
        self.held = {"concierge#alice@n": ["*"]}
        self.sent: list[tuple[str, dict]] = []
        self.answer: object = None
        self.states: list[str | None] = ["proposed"]
        self.registered: list[tuple] = []
        self.clock = 0.0
        self.on_sleep = None

    def rest(self, agent, method, path, payload=None, **_k):
        assert (method, path) == ("POST", "/v1/agents/v2/agent-proposals")
        self.sent.append((agent, payload))
        if self.answer is not None:
            return self.answer
        row = {"id": "p1", "scopes": payload["scopes"], "mode": payload["mode"], "run_mode": "spawn"}
        return {"proposal": row, "already_waiting": False, "approval_url": URL}

    def state(self, *_a):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def sleep(self, s):
        self.clock += s
        if self.on_sleep:
            self.on_sleep(self)


@pytest.fixture
def w(monkeypatch, tmp_path):
    from crewaimeat import aimeat_crew, forge

    world = World()
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(add_agent, "connected", lambda: world.identities)
    monkeypatch.setattr(add_agent, "home_agents", lambda: world.home)
    monkeypatch.setattr(add_agent, "proposal_state", world.state)
    monkeypatch.setattr(concierge_propose, "own_scopes", lambda a: world.held.get(a))
    monkeypatch.setattr(llm_choice, "default_is_node_road", lambda _a: False)
    monkeypatch.setattr(aimeat_crew, "_aimeat_rest", world.rest)
    monkeypatch.setattr("crewaimeat.spawner.install_id", lambda: "install-7")
    monkeypatch.setattr(add_agent.time, "sleep", world.sleep)
    monkeypatch.setattr(add_agent.time, "monotonic", lambda: world.clock)
    monkeypatch.setattr(
        forge, "register_agent", lambda *a, **k: world.registered.append((a, k)) or (True, "enter code ABCD")
    )
    monkeypatch.setattr(forge, "_has_credential", lambda *_a: True)
    return world


@pytest.fixture
def repo(tmp_path) -> Path:
    (tmp_path / "crews").mkdir()
    (tmp_path / "crews" / "support_bot_crew.py").write_text(CREW, encoding="utf-8")
    return tmp_path


def _run(repo: Path, *args: str) -> int:
    from crewaimeat import agent_manifest

    agent_manifest._load.cache_clear()
    return add_agent.main(["support-bot", "--root", str(repo), *args])


def test_it_proposes_what_the_crew_file_declares_and_waits_until_it_is_here(w, repo, capsys):
    w.on_sleep = lambda s: s.identities.append("support-bot#alice@n")
    assert _run(repo) == 0
    (agent, p), out = w.sent[0], capsys.readouterr().out
    assert agent == "concierge#alice@n"
    assert p["crew_file"] is True and "crew_def" not in p
    assert p["mode"] == "task-runner" and p["run_mode"] == "spawn" and p["connector"] == "install-7"
    assert p["purpose"] == "support-bot: answers support questions from the handbook."
    assert {"memory:read", "memory:write", "task:write"} <= set(p["scopes"])
    assert URL in out and "connected on this computer" in out


def test_a_word_the_proposer_lacks_is_left_out_and_named(w, repo, capsys):
    w.held = {"concierge#alice@n": ["memory:*"]}
    assert _run(repo, "--no-wait") == 0
    out = capsys.readouterr().out
    assert "task:write" not in w.sent[0][1]["scopes"]
    assert "NOT ASKED FOR" in out and "task:write" in out.split("NOT ASKED FOR", 1)[1]


def test_the_proposer_is_one_that_holds_every_word(w, repo):
    w.identities = ["concierge#alice@n", "narrow#alice@n", "wide#alice@n"]
    w.held = {"concierge#alice@n": ["memory:*"], "narrow#alice@n": ["memory:read"], "wide#alice@n": ["*"]}
    assert _run(repo, "--no-wait") == 0
    assert w.sent[0][0] == "wide#alice@n"


def test_an_agent_that_may_not_propose_is_not_used(w, repo, capsys):
    w.held = {"concierge#alice@n": ["memory:read"]}
    assert _run(repo, "--no-wait") == 2
    assert not w.sent and "memory:write" in capsys.readouterr().err


def test_two_owners_on_one_computer_must_be_told_apart(w, repo, capsys):
    w.identities = ["concierge#alice@n", "concierge#bob@n"]
    w.held = {i: ["*"] for i in w.identities}
    assert _run(repo, "--no-wait") == 2 and "--owner" in capsys.readouterr().err
    assert _run(repo, "--no-wait", "--owner", "bob") == 0
    assert w.sent[0][0] == "concierge#bob@n"


def test_a_crew_file_without_tools_is_refused_not_guessed(w, repo, capsys):
    f = repo / "crews" / "support_bot_crew.py"
    f.write_text(CREW.replace('TOOLS = ["memory", "schedule"]\n', ""), encoding="utf-8")
    assert _run(repo, "--no-wait") == 2
    assert "TOOLS" in capsys.readouterr().err and not w.sent
    assert _run(repo, "--no-wait", "--tools", "memory") == 0
    assert "task:write" not in w.sent[0][1]["scopes"]


def test_no_crew_file_says_how_to_make_one(w, tmp_path, capsys):
    (tmp_path / "crews").mkdir()
    assert _run(tmp_path) == 2
    assert "new-crew support-bot" in capsys.readouterr().err


def test_a_refused_proposal_gives_the_nodes_own_words(w, repo, capsys):
    w.answer = {"ok": False, "error": {"code": "NAME_TAKEN", "message": 'You already have an agent called "x".'}}
    assert _run(repo) == 1
    out = capsys.readouterr().out
    assert "NAME_TAKEN" in out and "already have an agent" in out and "Approve it here" not in out


def test_a_node_that_does_not_answer_is_not_a_proposal(w, repo, capsys, monkeypatch):
    monkeypatch.setattr("crewaimeat.aimeat_crew._aimeat_rest", lambda *a, **k: None)
    assert _run(repo) == 1
    assert "nothing was proposed" in capsys.readouterr().out


def test_an_owner_who_does_not_approve_ends_at_the_limit_with_how_to_go_on(w, repo, capsys):
    assert _run(repo, "--wait", "1") == 1
    out = capsys.readouterr().out
    assert "still waits" in out and URL in out and "uv run crewaimeat add support-bot" in out
    assert 60 <= w.clock < 70


def test_a_declined_proposal_ends_the_wait(w, repo, capsys):
    w.states = ["proposed", "declined"]
    assert _run(repo) == 1
    assert "declined" in capsys.readouterr().out and w.clock < 60


def test_approved_and_never_taken_on_says_where_the_reason_is(w, repo, capsys):
    w.states = ["approved"]
    assert _run(repo) == 1
    out = capsys.readouterr().out
    assert "has not taken it on" in out and "Attach" in out and w.clock < 120


def test_an_agent_already_here_is_not_proposed_again(w, repo, capsys):
    w.identities.append("support-bot#alice@n")
    assert _run(repo) == 0
    assert "already connected" in capsys.readouterr().out and not w.sent


def test_a_stopped_connector_is_named_and_nothing_is_started(w, repo, capsys):
    w.identities = None
    assert _run(repo) == 1
    assert "is not running" in capsys.readouterr().out and not w.sent and not w.registered


def test_the_first_agent_is_registered_with_a_code_and_told_why(w, repo, capsys):
    w.home, w.identities = (0, False), None
    assert _run(repo, "--owner", "alice") == 0
    (args, kw), out = w.registered[0], capsys.readouterr().out
    assert args[:2] == ("support-bot", "alice") and kw["mode"] == "task-runner"
    assert {"task:write", "agent:read", "agent:write"} <= set(kw["scopes"])
    assert "no agent yet" in out and "ABCD" in out and not w.sent


def test_a_first_agent_that_answers_strangers_does_not_ask_to_approve_agents(w, repo, capsys):
    w.home, w.identities = (0, False), None
    assert _run(repo, "--owner", "alice", "--tools", "memory,dm") == 0
    assert "agent:write" not in w.registered[0][1]["scopes"]
    assert "connect anchor" in capsys.readouterr().out


def test_with_a_connector_anchor_the_first_agent_needs_no_agent_write(w, repo):
    w.home, w.identities = (0, True), ["connector-anchor#alice@n"]
    assert _run(repo, "--owner", "alice") == 0
    assert "agent:write" not in w.registered[0][1]["scopes"]


def test_the_first_agent_needs_its_owner(w, repo, capsys, monkeypatch):
    monkeypatch.delenv("AIMEAT_OWNER", raising=False)
    w.home, w.identities = (0, False), None
    assert _run(repo) == 2
    assert "--owner" in capsys.readouterr().err and not w.registered


def test_a_new_crew_from_the_template_can_be_added(w, tmp_path, monkeypatch, capsys):
    """new-crew, then add: the template declares its (empty) TOOLS, and only the purpose is asked for."""
    from crewaimeat import scaffold

    monkeypatch.chdir(tmp_path)
    assert scaffold.main(["new-crew", "support-bot"]) == 0
    assert "crewaimeat add support-bot" in capsys.readouterr().out
    assert _run(tmp_path, "--no-wait") == 2
    assert "--purpose" in capsys.readouterr().err
    assert _run(tmp_path, "--no-wait", "--purpose", "Answers support questions") == 0
    assert w.sent[0][1]["scopes"] == ["memory:read", "memory:write"]
