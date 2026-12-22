"""The release check's offline half: it finds what it looks for in this repository's own files."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_FILE = Path(__file__).resolve().parents[1] / "skills/crewaimeat-release/scripts/release_check.py"
_spec = importlib.util.spec_from_file_location("release_check", _FILE)
rc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rc)


@pytest.mark.parametrize(
    ("now", "newest", "word"),
    [
        ("4.9.0", "4.9.0", "ok"),
        ("4.7.0", "4.9.0", "BEHIND"),
        ("4.10.0", "4.9.0", "ok"),
        ("2.12.1", "3.6.0", "MAJOR"),
        ("0.3.4", "0.4.4", "MAJOR"),
        ("7", "7", "ok"),
        ("7.0.0", "v7.2.0", "BEHIND"),
    ],
)
def test_what_is_older_is_said(now, newest, word):
    assert rc.compare("x", now, newest)[0] == word


def test_the_agency_version_is_one_and_the_same_everywhere_it_is_written():
    """The five places, the changelog and the README: a release that forgets one stops here."""
    assert [r[0] for r in rc.agency_version()] == ["ok"], rc.agency_version()


def test_every_part_is_found_in_the_files(monkeypatch):
    """A pattern that stops matching would make the check quiet about that part."""

    def newest(url):
        if "crates.io" in url:
            return {"crate": {"max_stable_version": "999.0.0"}}
        return [{"version": "v24.999.0"}] if "nodejs.org" in url else {"version": "999.0.0"}

    monkeypatch.setattr(rc, "get", newest)
    rows = [r for f in (rc.connector, rc.rust_crates, rc.tauri_cli, rc.bundled_node) for r in f()]
    assert all(r[0] != "ok" for r in rows) and len(rows) >= 7, rows
