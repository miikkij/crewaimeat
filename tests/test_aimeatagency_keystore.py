"""The OpenRouter key on disk: sealed, never readable, and an older app's key moved (CodeQL #55)."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from crewaimeat.aimeatagency import app, engine, keystore, modelkey, paths

KEY = "sk-or-v1-the-persons-own"
windows = pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_AGENCY_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("AIMEAT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "")  # monkeypatch then restores what save_key sets
    monkeypatch.delenv("AIMEAT_AGENCY", raising=False)


@pytest.fixture
def sealing(monkeypatch):
    """A stand-in for Windows' own encryption, so that the file logic is tested on every system."""
    monkeypatch.setattr(keystore, "available", lambda: True)
    monkeypatch.setattr(keystore, "seal", lambda text: b"sealed:" + text.encode()[::-1])
    monkeypatch.setattr(keystore, "unseal", lambda raw: raw.removeprefix(b"sealed:")[::-1].decode())


def _on_disk() -> bytes:
    return b"\n".join(f.read_bytes() for f in paths.data_dir().rglob("*") if f.is_file())


def _new_process(monkeypatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "")


def _old_env(text: str) -> None:
    (paths.data_dir() / ".env").write_text(text, encoding="utf-8")


@windows
def test_windows_seals_and_opens():
    sealed = keystore.seal(KEY)
    assert KEY.encode() not in sealed and keystore.unseal(sealed) == KEY
    with pytest.raises(keystore.CannotSeal):
        keystore.unseal(sealed[:-1] + bytes([sealed[-1] ^ 1]))


@windows
def test_a_saved_key_is_nowhere_on_disk_as_text(monkeypatch):
    modelkey.save_key(KEY)
    modelkey.apply("computer")  # writes .env and llm_providers.json beside it
    assert KEY.encode() not in _on_disk()
    _new_process(monkeypatch)
    assert paths.get_env_key() == KEY


@windows
@pytest.mark.local_process
def test_a_child_started_without_the_key_gets_it_from_the_hook(tmp_path, monkeypatch):
    """A worker of a spawner that is older than the key: it used to read `.env`."""
    paths.save_key(KEY)
    env = engine.child_env()
    env.pop("OPENROUTER_API_KEY")
    code = "import os; print(os.environ.get('OPENROUTER_API_KEY'))"
    r = subprocess.run([sys.executable, "-c", code], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == KEY, r.stderr


def test_forgetting_the_key_removes_the_file(sealing, monkeypatch):
    paths.save_key(KEY)
    paths.save_key("")
    assert paths.get_env_key() == "" and b"sealed:" not in _on_disk()


def test_the_installed_app_moves_an_older_versions_key(sealing, monkeypatch):
    monkeypatch.setenv("AIMEAT_AGENCY", "1")
    _old_env(f"OPENROUTER_API_KEY={KEY}\nOPENROUTER_MODEL=openrouter/a/b\n")
    assert paths.seal_plain_key() is True
    assert (paths.data_dir() / ".env").read_text(encoding="utf-8") == "OPENROUTER_MODEL=openrouter/a/b\n"
    assert KEY.encode() not in _on_disk() and paths.get_env_key() == KEY
    assert paths.seal_plain_key() is False  # nothing left to move


def test_a_dev_run_leaves_the_checkouts_env_alone(sealing):
    """The data dir of a dev run is the checkout: its .env is what the whole fleet runs on."""
    text = f"OPENROUTER_API_KEY={KEY}\n"
    _old_env(text)
    assert paths.seal_plain_key() is False
    assert (paths.data_dir() / ".env").read_text(encoding="utf-8") == text and paths.get_env_key() == KEY


def test_a_key_that_cannot_be_moved_stays_and_the_app_starts(sealing, monkeypatch):
    monkeypatch.setenv("AIMEAT_AGENCY", "1")
    text = f"OPENROUTER_API_KEY={KEY}\n"
    _old_env(text)

    def refuse(_text):
        raise keystore.CannotSeal("no")

    monkeypatch.setattr(keystore, "seal", refuse)
    app._seal_old_key()
    assert (paths.data_dir() / ".env").read_text(encoding="utf-8") == text and paths.get_env_key() == KEY


def test_a_key_that_cannot_be_sealed_is_not_saved_as_text(monkeypatch):
    monkeypatch.setattr(keystore, "available", lambda: False)
    with pytest.raises(keystore.CannotSeal):
        modelkey.save_key(KEY)
    assert KEY.encode() not in _on_disk() and paths.get_env_key() == ""


def test_a_sealed_file_of_another_computer_reads_as_no_key_and_says_so(monkeypatch, capsys):
    paths._sealed_file().write_bytes(b"not ours")
    assert paths.get_env_key() == ""
    assert "does not open here" in capsys.readouterr().err
