"""contract_workspaces: a contract agent subscribes and scans only where its contract lives.

Measured on the fleet 2026-12-20/21: image-maker, image-scout, web-researcher and cadence-followup
subscribed their contract's record spaces in all 141 of the owner's member workspaces, and the package's
start-up catch-up read each one on every worker start (78-492 s a start, nine starts a day). Only a
workspace whose manifest declares the contract's space can hold a request.
"""

from __future__ import annotations

import threading
import time

import pytest

from crewaimeat import aimeat_crew, contract_workspaces, spawn_state

IMAGE = {
    "id": "image-request",
    "spaces": [
        {"space": "image-request", "namespace": "shared.image_requests", "mode": "records"},
        {"space": "image-gallery", "namespace": "shared.image_gallery", "mode": "document"},
    ],
}
RESEARCH = {"id": "research", "spaces": [{"space": "rq", "namespace": "shared.research_requests", "mode": "records"}]}


class _Resp:
    def __init__(self, status: int, body: dict | None = None):
        self.status_code = status
        self._body = body or {}

    def json(self):
        return self._body


class Node:
    """64-organism shape in small: organisms -> workspaces -> manifests -> engagements."""

    def __init__(self, orgs: dict[str, list[str]], manifests: dict[str, list[str]], *, engagements=None, status=None):
        self.orgs = orgs
        self.manifests = manifests  # ws -> namespaces its manifest declares
        self.engagements = engagements or {}  # ws -> [{agentName, contract, state}]
        self.status = status or {}  # ws -> HTTP status of its manifest read
        self.paths: list[str] = []
        self.inflight = 0
        self.peak = 0
        self._lock = threading.Lock()

    def call(self, agent, tool, payload, **_kw):
        if tool == "aimeat_organism_list":
            return {"organisms": [{"id": o} for o in self.orgs]}
        if tool == "aimeat_workspace_list":
            return {"workspaces": [{"id": w} for w in self.orgs.get(payload["organism_id"], [])]}
        raise AssertionError(f"unexpected tool {tool}")

    def request(self, agent, method, path, params=None, **_kw):
        with self._lock:
            self.paths.append(path)
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
        try:
            time.sleep(0.01)
            ws = (params or {}).get("ws")
            if path.endswith("/workspace/engagements"):
                return _Resp(200, {"data": {"engagements": self.engagements.get(ws, [])}})
            assert path.endswith("/workspace/index"), path  # never the whole-content read
            assert params.get("limit") == "1"
            if ws in self.status:
                return _Resp(self.status[ws])
            kinds = [{"name": ns.split(".")[-1], "namespace": ns} for ns in self.manifests.get(ws, [])]
            return _Resp(200, {"data": {"manifest": {"objectTypes": kinds}, "index": {}}})
        finally:
            with self._lock:
                self.inflight -= 1


@pytest.fixture
def node(monkeypatch):
    contract_workspaces.forget()
    contract_workspaces._SUBSCRIBED.clear()
    monkeypatch.delenv("AIMEAT_CONTRACT_ORGS", raising=False)
    monkeypatch.delenv(spawn_state.SPAWN_AGENT_ENV, raising=False)

    def make(*a, **kw) -> Node:
        n = Node(*a, **kw)
        monkeypatch.setattr(aimeat_crew, "_aimeat_call", n.call)
        monkeypatch.setattr(aimeat_crew, "_aimeat_request", n.request)
        return n

    yield make
    contract_workspaces.forget()
    contract_workspaces._SUBSCRIBED.clear()


def _many(n_orgs=10, per_org=14):
    return {f"org-{i}": [f"ws-{i}-{j}" for j in range(per_org)] for i in range(n_orgs)}


def test_only_workspaces_whose_manifest_declares_the_space_are_subscribed(node):
    n = node(
        _many(), {"ws-3-1": ["shared.image_requests", "shared.image_gallery"], "ws-7-0": ["shared.image_requests"]}
    )
    got = aimeat_crew.contract_record_spaces("image-maker", IMAGE)
    assert got == [
        {"organism_id": "org-3", "ws": "ws-3-1", "space": "shared.image_requests"},
        {"organism_id": "org-7", "ws": "ws-7-0", "space": "shared.image_requests"},
    ]
    reads = [p for p in n.paths if p.endswith("/workspace/index")]
    assert len(reads) == 140  # one light read per workspace, not three
    assert n.peak > 1  # read a few at a time
    assert n.peak <= contract_workspaces.READ_CONCURRENCY


def test_a_workspace_that_retired_the_agent_is_not_subscribed(node):
    retired = [{"agentName": "web-researcher", "contract": "research", "state": "retired"}]
    node(
        {"org-a": ["ws-a", "ws-b"]},
        {"ws-a": ["shared.research_requests"], "ws-b": ["shared.research_requests"]},
        engagements={"ws-a": retired},
    )
    got = aimeat_crew.contract_record_spaces("web-researcher", RESEARCH)
    assert got == [{"organism_id": "org-a", "ws": "ws-b", "space": "shared.research_requests"}]


def test_a_manifest_not_seen_is_kept_and_a_refused_one_is_not(node):
    node({"org-a": ["ws-down", "ws-closed", "ws-none"]}, {}, status={"ws-down": 502, "ws-closed": 403})
    got = aimeat_crew.contract_record_spaces("image-maker", IMAGE)
    # Not seen is not the same as not there: the workspace that did not answer keeps its subscription.
    assert got == [{"organism_id": "org-a", "ws": "ws-down", "space": "shared.image_requests"}]
    assert contract_workspaces.holdings("image-maker").complete is False


def test_one_scan_serves_the_subscription_and_the_discovery_pass(node):
    n = node({"org-a": ["ws-a", "ws-b"]}, {"ws-b": ["shared.image_requests"]})
    aimeat_crew.contract_record_spaces("image-maker", IMAGE)
    before = len(n.paths)
    assert contract_workspaces.contract_pairs("image-maker", IMAGE) == [("org-a", "ws-b")]
    assert len(n.paths) == before  # the kept scan, no second read
    contract_workspaces.forget("image-maker")
    contract_workspaces.contract_pairs("image-maker", IMAGE)
    assert len(n.paths) == before + 2


def test_the_discovery_pass_of_a_contract_module_scans_only_the_holding_workspaces(node, monkeypatch):
    from crewaimeat import image_request_contract as irc

    node({"org-a": ["ws-a", "ws-b", "ws-c"]}, {"ws-c": ["shared.image_requests"]})
    read = []
    monkeypatch.setattr(irc, "read_workspace_objects", lambda call, oid, wid, spaces: read.append(wid) or None)
    irc.process_image_requests()
    assert read == ["ws-c"]


def test_an_adoption_subscribes_the_new_workspace_with_the_whole_list(node, monkeypatch):
    node({"org-a": ["ws-a"]}, {"ws-a": ["shared.image_requests"]})
    aimeat_crew.contract_record_spaces("image-maker", IMAGE)
    sent = []

    class Session:
        def post(self, url, json, headers, timeout):
            sent.append((url, json, headers))
            return _Resp(200, {"data": {"subscribed": len(json["spaces"])}})

    monkeypatch.setattr(aimeat_crew, "_serve_api", lambda: ("http://127.0.0.1:1", Session()))
    line = contract_workspaces.subscribe_adopted("image-maker", IMAGE, "org-b", "ws-new")
    assert line == "subscribed 1 record space(s) now (2 in all)"
    url, body, headers = sent[0]
    assert url.endswith("/local/subscribe") and headers == {"X-Aimeat-Agent": "image-maker"}
    # The connector REPLACES the list, so the old space travels with the new one.
    assert body["spaces"] == [
        {"organism_id": "org-a", "ws": "ws-a", "space": "shared.image_requests"},
        {"organism_id": "org-b", "ws": "ws-new", "space": "shared.image_requests"},
    ]
    assert contract_workspaces.subscribe_adopted("image-maker", IMAGE, "org-b", "ws-new") == "already subscribed"


def test_an_adoption_sends_nothing_when_the_current_list_is_not_known(node, monkeypatch):
    sent = []
    monkeypatch.setattr(aimeat_crew, "_serve_api", lambda: sent.append(1))
    line = contract_workspaces.subscribe_adopted("image-maker", IMAGE, "org-b", "ws-new")
    assert "next worker start subscribes it" in line
    assert sent == []  # sending only the new space would drop every other one


def test_an_adoption_in_a_spawned_worker_takes_the_list_from_its_note(node, monkeypatch, tmp_path):
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path))
    monkeypatch.setenv(spawn_state.SPAWN_AGENT_ENV, "image-maker#o@n")
    old = [{"organism_id": "org-a", "ws": "ws-a", "space": "shared.image_requests"}]
    spawn_state.note_subscribed(old, listen=["tasks", "records"])

    class Session:
        def post(self, url, json, headers, timeout):
            return _Resp(200, {"data": {"subscribed": len(json["spaces"])}})

    monkeypatch.setattr(aimeat_crew, "_serve_api", lambda: ("http://127.0.0.1:1", Session()))
    assert contract_workspaces.subscribe_adopted("image-maker", IMAGE, "org-b", "ws-new").startswith("subscribed 1")
    note = spawn_state.read_json(spawn_state.subscribed_file("image-maker#o@n"))
    assert len(note["spaces"]) == 2 and note["listen"] == ["tasks", "records"]
