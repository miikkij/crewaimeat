"""brain_templates: the key a brain publishes under is the key the write path uses."""

from __future__ import annotations


def test_publish_key_base_matches_write_path(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path))
    from crewaimeat import brain_templates as bt

    for tid, prefix in bt.DEFAULT_PUBLISH_BASE.items():
        b = {"agent_name": "x", "template_id": tid, "policy": {}}
        assert bt.publish_key_base("x", b) == f"{prefix}.x"
    # an explicit publish_key wins, and a trailing `.latest` is stripped to the base
    b = {"agent_name": "x", "template_id": "topic-watcher", "policy": {"publish_key": "my.key.latest"}}
    assert bt.publish_key_base("x", b) == "my.key"
    # the base is exactly what the write path (_resolve_publish_key) uses, minus the key_mode suffix
    key = bt._resolve_publish_key("x", {"key_mode": "latest"}, "watch.x")
    assert key == "watch.x.latest"
