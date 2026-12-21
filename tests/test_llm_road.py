"""Which crewaimeat runs, in the runtime report (suositus 10, 2026-12-21).

`aimeat_agent_runtime_report` takes `commit`, `file` and `sha256`; crewaimeat sent none of them. The commit
comes from a git checkout, else from what a fleet image baked in (env CREWAIMEAT_COMMIT or the file
CREWAIMEAT_COMMIT beside the checkout), else it is left out. A python crew also sends its crew file and
the file's sha256. A value that cannot be read is left out, never guessed.
"""

from __future__ import annotations

import hashlib

import pytest

from crewaimeat import llm_road, published

SHA = "6f5e079814072f40d940e3806e8047b0b642c46b"


class Reports:
    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, agent, tool, payload, **kw):
        assert tool == "aimeat_agent_runtime_report"
        self.calls.append(payload)
        return {"ok": True}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "home"))
    llm_road.forget()
    llm_road.runtime_commit.cache_clear()
    published.forget("crm")
    yield
    llm_road.runtime_commit.cache_clear()


def _checkout(tmp_path, monkeypatch, *, git: bool):
    root = tmp_path / "checkout"
    root.mkdir()
    if git:
        (root / ".git").mkdir()
    monkeypatch.setattr(llm_road, "_CHECKOUT", root)
    return root


def test_a_git_checkout_reports_its_head(tmp_path, monkeypatch):
    root = _checkout(tmp_path, monkeypatch, git=True)
    monkeypatch.setenv("CREWAIMEAT_COMMIT", "a" * 40)  # the checkout wins over a stray env
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / ".git" / "refs" / "heads").mkdir(parents=True)
    (root / ".git" / "refs" / "heads" / "main").write_text(SHA + "\n", encoding="utf-8")
    assert llm_road.runtime_commit() == SHA


def test_a_worktree_and_packed_refs_are_read_too(tmp_path):
    common = tmp_path / "repo.git"
    wt = common / "worktrees" / "w1"
    wt.mkdir(parents=True)
    (wt / "commondir").write_text("../..\n", encoding="utf-8")
    (wt / "HEAD").write_text("ref: refs/heads/feature\n", encoding="utf-8")
    (common / "packed-refs").write_text(f"# pack-refs\n{SHA} refs/heads/feature\n", encoding="utf-8")
    dot_git = tmp_path / "checkout" / ".git"
    dot_git.parent.mkdir()
    dot_git.write_text(f"gitdir: {wt}\n", encoding="utf-8")
    assert llm_road._git_head(dot_git) == SHA
    (wt / "HEAD").write_text("b" * 40 + "\n", encoding="utf-8")  # detached
    assert llm_road._git_head(dot_git) == "b" * 40


def test_the_real_checkout_reads_its_own_head():
    # This repository, read with no git process: what git itself says HEAD is (the test reads .git only).
    head = llm_road._git_head(llm_road._CHECKOUT / ".git")
    assert head and len(head) == 40


def test_a_fleet_image_reports_what_it_baked_in(tmp_path, monkeypatch):
    root = _checkout(tmp_path, monkeypatch, git=False)
    monkeypatch.setenv("CREWAIMEAT_COMMIT", SHA)
    assert llm_road.runtime_commit() == SHA
    llm_road.runtime_commit.cache_clear()
    monkeypatch.delenv("CREWAIMEAT_COMMIT")
    (root / "CREWAIMEAT_COMMIT").write_text(SHA.upper() + "\n", encoding="utf-8")
    assert llm_road.runtime_commit() == SHA, "the file beside the checkout, when the env is not passed"


def test_nothing_to_read_leaves_the_commit_out(tmp_path, monkeypatch):
    root = _checkout(tmp_path, monkeypatch, git=False)
    monkeypatch.delenv("CREWAIMEAT_COMMIT", raising=False)
    assert llm_road.runtime_commit() is None
    llm_road.runtime_commit.cache_clear()
    monkeypatch.setenv("CREWAIMEAT_COMMIT", "unknown")  # the image's default build-arg: not a commit
    assert llm_road.runtime_commit() is None
    (root / "CREWAIMEAT_COMMIT").write_text("unknown\n", encoding="utf-8")
    assert llm_road.runtime_commit() is None


def test_a_python_crew_reports_the_commit_its_file_and_the_files_sha256(tmp_path, monkeypatch):
    _checkout(tmp_path, monkeypatch, git=False)
    monkeypatch.setenv("CREWAIMEAT_COMMIT", SHA)
    crew = tmp_path / "crews" / "crm_crew.py"
    crew.parent.mkdir()
    crew.write_text('AGENT_NAME = "crm"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    from crewaimeat import agent_manifest

    agent_manifest.all_manifests(refresh=True)
    reports = Reports()
    monkeypatch.setattr("crewaimeat.aimeat_crew._aimeat_call", reports)
    assert llm_road.report("crm", "machine") is True
    sent = reports.calls[0]
    assert sent["commit"] == SHA and sent["kind"] == "python"
    assert sent["file"] == "crews/crm_crew.py"
    assert sent["sha256"] == hashlib.sha256(crew.read_bytes()).hexdigest()


def test_a_crew_def_sends_no_file_and_a_missing_commit_is_not_sent(tmp_path, monkeypatch):
    _checkout(tmp_path, monkeypatch, git=False)
    monkeypatch.delenv("CREWAIMEAT_COMMIT", raising=False)
    reports = Reports()
    monkeypatch.setattr("crewaimeat.aimeat_crew._aimeat_call", reports)
    llm_road.note_definition("crm", 3)
    assert llm_road.report("crm", "node") is True
    sent = reports.calls[0]
    assert sent["kind"] == "crew-def" and sent["definition_revision"] == 3
    assert "commit" not in sent and "file" not in sent and "sha256" not in sent


def test_a_new_commit_is_reported_again_and_the_same_one_is_not(tmp_path, monkeypatch):
    # The record is sent when what it says changes (suositus 02), and a new commit is such a change.
    _checkout(tmp_path, monkeypatch, git=False)
    monkeypatch.setenv("CREWAIMEAT_COMMIT", SHA)
    reports = Reports()
    monkeypatch.setattr("crewaimeat.aimeat_crew._aimeat_call", reports)
    llm_road.note_definition("crm", 3)
    assert llm_road.report("crm", "node") is True
    llm_road.forget()  # a new process
    llm_road.note_definition("crm", 3)
    assert llm_road.report("crm", "node") is False, "the node holds this already"
    llm_road.forget()
    llm_road.runtime_commit.cache_clear()
    monkeypatch.setenv("CREWAIMEAT_COMMIT", "b" * 40)
    llm_road.note_definition("crm", 3)
    assert llm_road.report("crm", "node") is True
    assert [c["commit"] for c in reports.calls] == [SHA, "b" * 40]
