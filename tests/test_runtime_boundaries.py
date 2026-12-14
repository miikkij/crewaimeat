"""Failure and recovery contracts at transport, lifecycle, storage and test isolation boundaries."""

import socket
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from crewaimeat.lifecycle import LifecycleCallbacks
from crewaimeat.transport import NodeTransport


def transport(session=None):
    return NodeTransport(
        serve_api=Mock(return_value=("http://127.0.0.1:40390", session) if session else None),
        reset=Mock(),
        identity_guard=Mock(return_value=True),
        read_token=Mock(return_value=("test-token", "https://node.invalid")),
        subprocess_call=Mock(),
        transient_error=Mock(return_value=False),
        warn_provenance=Mock(),
    )


def test_raw_read_recovers_after_disconnect_and_server_error():
    broken = Mock(status_code=503)
    good = Mock(status_code=200)
    session = Mock()
    session.request.side_effect = [requests.ConnectionError("disconnected"), broken, good]
    tx = transport(session)
    assert tx.request("agent", "GET", "/v1/memory/key", backoff=0) is good
    assert tx.reset.call_count == 2
    broken.close.assert_called_once()
    assert session.request.call_args.kwargs["headers"]["X-Aimeat-Agent"] == "agent"


def test_raw_mutation_is_not_repeated_after_ambiguous_disconnect():
    session = Mock()
    session.request.side_effect = requests.ConnectionError("reply lost")
    tx = transport(session)
    with pytest.raises(requests.ConnectionError):
        tx.request("agent", "POST", "/v1/storage", json={"filename": "test.png"})
    assert session.request.call_count == 1


def test_raw_write_refuses_identity_mismatch_before_sending():
    session = Mock()
    tx = transport(session)
    tx.identity_guard.return_value = False
    with pytest.raises(PermissionError):
        tx.request("agent", "POST", "/v1/storage")
    session.request.assert_not_called()


@pytest.mark.parametrize("header", ["Authorization", "X-Aimeat-Agent", "Host"])
def test_raw_caller_cannot_override_identity(header):
    tx = transport(Mock())
    with pytest.raises(ValueError, match="owns authentication"):
        tx.request("agent", "GET", "/v1/storage/key", headers={header: "other"})


def test_binary_direct_read_keeps_owner_and_never_uses_text_tunnel(monkeypatch):
    tx = transport(Mock())
    response = requests.Response()
    response.status_code = 200
    response._content = b"\x00\xff\x80PNG"
    call = Mock(return_value=response)
    monkeypatch.setattr(requests, "request", call)
    assert tx.request("agent", "GET", "/v1/storage/key", owner="owner", direct=True).content == b"\x00\xff\x80PNG"
    tx.serve_api.assert_not_called()
    tx.read_token.assert_called_once_with("agent", owner="owner")
    assert call.call_args.kwargs["headers"]["Authorization"] == "Bearer test-token"


def test_signing_identity_without_daemon_never_sends_empty_bearer(monkeypatch):
    tx = transport()
    tx.read_token.return_value = ("", "https://node.invalid")
    call = Mock()
    monkeypatch.setattr(requests, "request", call)
    with pytest.raises(PermissionError, match="serve daemon"):
        tx.request("agent", "GET", "/v1/storage/key")
    call.assert_not_called()


def test_public_discovery_document_uses_node_origin_without_credentials(monkeypatch):
    tx = transport(Mock())
    tx.read_token.return_value = ("", "https://node.invalid")
    call = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(requests, "request", call)
    tx.request("agent", "GET", "/llms.txt")
    tx.serve_api.assert_not_called()
    assert call.call_args.args[1] == "https://node.invalid/llms.txt"
    assert call.call_args.kwargs["headers"] == {}


def test_node_inspection_rejects_foreign_urls_before_transport(monkeypatch):
    from crewaimeat import author_tool

    monkeypatch.setattr(author_tool, "_node_base", lambda *a: "https://node.invalid")
    request = Mock(
        return_value=SimpleNamespace(status_code=200, content=b"node data", encoding="utf-8", text="node data")
    )
    monkeypatch.setattr(author_tool, "_aimeat_request", request)
    tools, _ = author_tool.make_author_tools("agent", owner="owner")
    read = next(t for t in tools if t.name == "read_node_api").func
    for url in ("https://foreign.invalid/v1/agents", "//foreign.invalid/v1/agents"):
        assert read(url).startswith("ERROR:")
    request.assert_not_called()
    assert "node data" in read("https://node.invalid/v1/agents")
    assert request.call_args.args == ("agent", "GET", "/v1/agents")


@pytest.mark.parametrize("failed_write", [1, 2])
def test_publication_failure_does_not_report_success(failed_write):
    call = Mock(side_effect=[None] if failed_write == 1 else [{"key": "own"}, None])
    lc = LifecycleCallbacks(call, lambda _: None, Mock(), {})
    with pytest.raises(RuntimeError, match="publication failed"):
        lc.publish_callback("agent", "own", shared_key="shared")(SimpleNamespace(raw="deliverable"))
    assert call.call_count == failed_write


def test_completion_retry_keeps_contract_deliverable_until_acknowledged():
    call = Mock(side_effect=[None, {"state": "done"}])
    keys = {"task": "contract.key"}
    lc = LifecycleCallbacks(call, lambda _: None, Mock(), keys)
    complete = lc.complete_callback("agent", "task", "wrapper.key")
    with pytest.raises(RuntimeError, match="completion failed"):
        complete(None)
    assert keys == {"task": "contract.key"}
    complete(None)
    assert keys == {}
    assert all(c.args[2]["deliverable_key"] == "contract.key" for c in call.call_args_list)


def test_verify_lookup_error_fails_task_without_completing(monkeypatch):
    from crewaimeat import author_tool

    monkeypatch.setattr(author_tool, "get_verify_verdicts", Mock(side_effect=OSError("unreadable verdict")))
    call = Mock(return_value={"state": "failed"})
    lc = LifecycleCallbacks(call, lambda _: None, Mock(), {})
    lc.complete_callback("agent", "task", require_verify=True)(None)
    assert [c.args[1] for c in call.call_args_list] == ["aimeat_task_fail"]
    lc.mark_todos_done.assert_not_called()


def test_offline_guard_blocks_network_and_unmarked_processes():
    with pytest.raises(pytest.fail.Exception, match="Offline test attempted network"):
        socket.getaddrinfo("node.invalid", 443)
    with socket.socket() as sock, pytest.raises(pytest.fail.Exception, match="Offline test attempted network"):
        sock.connect(("127.0.0.1", 9))
    with pytest.raises(pytest.fail.Exception, match="attempted a subprocess"):
        subprocess.run([sys.executable, "-c", "pass"], check=True)


@pytest.mark.local_process
def test_child_inherits_offline_guard():
    result = subprocess.run(
        [sys.executable, "-c", "import socket; socket.getaddrinfo('node.invalid', 443)"], capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "Offline child blocked socket.getaddrinfo" in result.stderr


@pytest.mark.parametrize("module", ["session_store", "local_memory", "brains"])
def test_each_store_closes_its_database_handle(module):
    import importlib
    import sqlite3

    store = importlib.import_module(f"crewaimeat.{module}")
    with store._conn() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


def test_schema_failure_also_closes_connection(tmp_path):
    import sqlite3

    from crewaimeat._sqlite import database

    seen = []

    def invalid_schema(conn):
        seen.append(conn)
        conn.execute("THIS IS NOT SQL")

    with pytest.raises(sqlite3.OperationalError), database(str(tmp_path / "db"), invalid_schema):
        pytest.fail("bad schema must not yield")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        seen[0].execute("SELECT 1")


def _published_run(lc, task_id="task", *, crew_ran=True, ectx=None):
    """Run lc's publish callback for a run whose eval-context is `ectx`; crew_ran says a Crew was kicked off."""
    lc.eval_ctx = lambda _info: ectx if ectx is not None else {"model": "openrouter/deepseek/deepseek-v4-pro"}
    info = {"crew_holder": {"crew": object()} if crew_ran else {}}
    lc.publish_callback("agent", "own", eval_info=info, task_id=task_id)(SimpleNamespace(raw="deliverable"))


def _complete_payload(call):
    return next(c.args[2] for c in call.call_args_list if c.args[1] == "aimeat_task_complete")


def test_completion_names_the_model_that_served_the_run():
    call = Mock(return_value={"ok": True})
    models: dict = {}
    lc = LifecycleCallbacks(call, lambda _: None, Mock(), {}, run_models=models)
    _published_run(
        lc,
        ectx={
            "model": "openrouter/x/pool",
            "served_model": "deepseek/deepseek-v4-pro",
            "served_provider": "openrouter",
        },
    )
    lc.complete_callback("agent", "task", "own")(None)
    payload = _complete_payload(call)
    assert payload["model"] == "deepseek/deepseek-v4-pro"
    assert payload["provider"] == "openrouter"
    assert models == {}


def test_completion_names_the_configured_model_when_the_served_one_was_not_observed():
    call = Mock(return_value={"ok": True})
    lc = LifecycleCallbacks(call, lambda _: None, Mock(), {}, run_models={})
    _published_run(lc)
    lc.complete_callback("agent", "task", "own")(None)
    payload = _complete_payload(call)
    assert payload["model"] == "openrouter/deepseek/deepseek-v4-pro"
    assert "provider" not in payload


def test_deterministic_run_names_no_model():
    # The on_task path publishes and closes without a kickoff: no model did that work.
    call = Mock(return_value={"ok": True})
    lc = LifecycleCallbacks(call, lambda _: None, Mock(), {}, run_models={})
    _published_run(lc, crew_ran=False)
    lc.complete_callback("agent", "task", "own")(None)
    assert "model" not in _complete_payload(call)


def test_completion_retry_keeps_the_model():
    call = Mock(side_effect=[{"key": "own"}, None, {"state": "done"}])
    models: dict = {}
    lc = LifecycleCallbacks(call, lambda _: None, Mock(), {}, run_models=models)
    _published_run(lc)
    complete = lc.complete_callback("agent", "task", "own")
    with pytest.raises(RuntimeError, match="completion failed"):
        complete(None)
    complete(None)
    completes = [c.args[2] for c in call.call_args_list if c.args[1] == "aimeat_task_complete"]
    assert [p.get("model") for p in completes] == ["openrouter/deepseek/deepseek-v4-pro"] * 2
    assert models == {}


def _connector_refuses(*unknown):
    """The envelope connector 4.4.0's /local/call answered (2026-12-09 to 12-13, 133 times in the fleet)."""
    return {
        "ok": False,
        "error": {
            "code": "UNKNOWN_PARAMETER",
            "message": f'aimeat_task_complete does not take "{unknown[0]}".',
            "unknown_parameters": list(unknown),
            "accepted_parameters": ["agent_name", "deliverable_key", "message", "summary", "task_id"],
        },
        "http_status": 400,
    }


def _completing(*complete_answers):
    """A call stand-in: the listed answers for aimeat_task_complete in turn, {"ok": True} for the rest."""
    answers = list(complete_answers)

    def _answer(agent, tool, payload, **_kw):
        if tool == "aimeat_task_complete":
            return answers.pop(0) if len(answers) > 1 else answers[0]
        return {"ok": True}

    return Mock(side_effect=_answer)


@pytest.fixture
def _fresh_connector_memory():
    from crewaimeat import lifecycle

    lifecycle._FIELDS_THE_CONNECTOR_REFUSED.clear()
    yield
    lifecycle._FIELDS_THE_CONNECTOR_REFUSED.clear()


def test_a_connector_that_does_not_take_the_model_still_completes_the_task(_fresh_connector_memory):
    """Connector 4.4.0 REFUSES a field it does not know; it does not drop it. From 2026-12-09 16:00 to
    12-13 every model run of the fleet did its work and then failed at the close on `model`: 84 tasks."""
    call = _completing(_connector_refuses("model"), {"ok": True})
    lc = LifecycleCallbacks(call, lambda _: None, Mock(), {}, run_models={})
    _published_run(lc)
    lc.complete_callback("agent", "task", "own")(None)
    completes = [c.args[2] for c in call.call_args_list if c.args[1] == "aimeat_task_complete"]
    assert len(completes) == 2
    assert completes[0]["model"] == "openrouter/deepseek/deepseek-v4-pro"
    assert "model" not in completes[1] and "provider" not in completes[1]
    assert completes[1]["task_id"] == "task"


def test_the_same_process_leaves_the_refused_field_out_from_then_on(_fresh_connector_memory):
    call = _completing(_connector_refuses("model", "provider"), {"ok": True})
    lc = LifecycleCallbacks(call, lambda _: None, Mock(), {}, run_models={})
    _published_run(lc, "t1", ectx={"model": "m", "served_model": "m", "served_provider": "p"})
    lc.complete_callback("agent", "t1", "own")(None)
    _published_run(lc, "t2", ectx={"model": "m", "served_model": "m", "served_provider": "p"})
    lc.complete_callback("agent", "t2", "own")(None)
    completes = [c.args[2] for c in call.call_args_list if c.args[1] == "aimeat_task_complete"]
    assert len(completes) == 3  # t1 refused, t1 again, t2 once
    assert "model" not in completes[2] and "provider" not in completes[2]


def test_a_refusal_of_another_field_still_fails_the_close(_fresh_connector_memory):
    call = _completing(_connector_refuses("deliverable_key"))
    lc = LifecycleCallbacks(call, lambda _: None, Mock(), {}, run_models={})
    _published_run(lc)
    with pytest.raises(RuntimeError, match="completion failed"):
        lc.complete_callback("agent", "task", "own")(None)
    assert [c.args[1] for c in call.call_args_list].count("aimeat_task_complete") == 1


def test_another_verdict_still_fails_the_close(_fresh_connector_memory):
    call = _completing({"ok": False, "error": {"code": "INVALID_STATE", "message": "Only active tasks"}})
    lc = LifecycleCallbacks(call, lambda _: None, Mock(), {}, run_models={})
    _published_run(lc)
    with pytest.raises(RuntimeError, match="completion failed"):
        lc.complete_callback("agent", "task", "own")(None)
    assert [c.args[1] for c in call.call_args_list].count("aimeat_task_complete") == 1


def test_failed_run_forgets_the_model():
    from crewaimeat.lifecycle import note_outcome

    call = Mock(return_value={"ok": True})
    models: dict = {}
    lc = LifecycleCallbacks(call, lambda _: None, Mock(), {}, run_models=models)
    _published_run(lc)
    note_outcome("task", "could not do it", failed=True)
    lc.complete_callback("agent", "task", "own")(None)
    assert [c.args[1] for c in call.call_args_list if c.args[1].startswith("aimeat_task_")] == ["aimeat_task_fail"]
    assert models == {}
