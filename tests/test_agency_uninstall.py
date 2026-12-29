"""What the desktop app's uninstaller deletes when the person ticks the box (windows/remove-data.ps1), and that
it deletes nothing else. Every folder here is made under tmp_path; conftest refuses the script on any other.

The uninstaller itself is run only by the installer smoke in CI (scripts/smoke_agency_installer.ps1): it works
on the real folder of the Windows user, so it is never run on a developer's computer.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
WINDOWS = ROOT / "aimeat-agency" / "src-tauri" / "windows"
SCRIPT = WINDOWS / "remove-data.ps1"

on_windows = pytest.mark.skipif(sys.platform != "win32", reason="the uninstaller's script runs on Windows only")


def _run(step: str, local, install="") -> subprocess.CompletedProcess:
    exe = Path(os.environ["SYSTEMROOT"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    argv = [str(exe), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT)]
    argv += ["-Step", step, "-Local", str(local), "-Install", str(install)]
    return subprocess.run(argv, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)


def _install(tmp_path: Path) -> Path:
    """An installation as it is on a person's computer: the program and its data share one folder."""
    local = tmp_path / "Alice & Bob 100%" / "Local"
    home = local / "aimeat-agency" / "runtime" / "crewaimeat"
    (home / ".agency2").mkdir(parents=True)
    (home / ".agency2" / "instances.json").write_text(
        json.dumps(
            [
                {"url": "https://aimeat.example", "owner": "alice", "computer": {"name": "agency-kone-ab12"}},
                {"url": "https://never-connected.example", "owner": "alice"},
                {"url": "https://x.example/$(calc)", "owner": "alice", "computer": {"name": "y"}},
            ]
        ),
        encoding="utf-8",
    )
    (home / ".aimeat").mkdir()
    (home / ".aimeat" / "agent-key").write_text("secret")
    (local / "aimeat-agency" / "engine" / "4.9.0").mkdir(parents=True)
    (local / "aimeat-agency" / "resources").mkdir()
    (local / "aimeat-agency" / "uninstall.exe").write_text("x")
    for other in ("uv", "aimeat-agency-other"):
        (local / other).mkdir()
        (local / other / "kept.txt").write_text("kept")
    return local


@on_windows
@pytest.mark.uninstall
def test_the_apps_data_goes_and_nothing_else(tmp_path):
    import _winapi

    local = _install(tmp_path)
    home = local / "aimeat-agency" / "runtime" / "crewaimeat"
    outside = tmp_path / "the person's photos"
    outside.mkdir()
    (outside / "photo.jpg").write_text("kept")
    _winapi.CreateJunction(str(outside), str(home / "link"))
    deep = "\\\\?\\" + str(home / "node_modules")
    for _ in range(12):
        deep += "\\" + "d" * 30
    os.makedirs(deep)  # deeper than the 260 characters most programs stop at
    with open(deep + "\\file.js", "w") as f:
        f.write("x")
    readonly = home / "read-only.txt"
    readonly.write_text("x")
    readonly.chmod(stat.S_IREAD)

    r = _run("remove", local)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sorted(p.name for p in (local / "aimeat-agency").iterdir()) == ["resources", "uninstall.exe"]
    assert (outside / "photo.jpg").read_text() == "kept"
    assert (local / "uv" / "kept.txt").exists() and (local / "aimeat-agency-other" / "kept.txt").exists()
    # Only a computer that was connected, and only a plain address: it goes to the screen and the browser.
    assert r.stdout.split() == ["https://aimeat.example/v1/home?agents=1&view=computers"]


@on_windows
@pytest.mark.uninstall
def test_a_path_that_is_not_the_persons_own_folder_is_refused(tmp_path):
    _install(tmp_path)
    for wrong in ("", "C:\\", "\\", "Local", str(tmp_path / "is not there")):
        assert _run("remove", wrong).returncode == 3, wrong
    assert (tmp_path / "Alice & Bob 100%" / "Local" / "aimeat-agency" / "runtime").is_dir()


@on_windows
@pytest.mark.uninstall
def test_a_data_folder_that_is_a_link_is_left_and_said(tmp_path):
    import _winapi

    local = _install(tmp_path)
    moved = tmp_path / "moved"
    shutil.move(local / "aimeat-agency" / "engine", moved)
    _winapi.CreateJunction(str(moved), str(local / "aimeat-agency" / "engine"))
    assert _run("remove", local).returncode == 2
    assert (moved / "4.9.0").is_dir() and not (local / "aimeat-agency" / "runtime").exists()

    whole = tmp_path / "whole"
    shutil.move(local / "aimeat-agency", whole)
    (whole / "runtime").mkdir()
    _winapi.CreateJunction(str(whole), str(local / "aimeat-agency"))
    assert _run("remove", local).returncode == 3
    assert (whole / "runtime").is_dir()


@on_windows
@pytest.mark.uninstall
@pytest.mark.local_process
def test_the_apps_programs_end_and_others_go_on(tmp_path):
    """The virtual environment's python.exe starts the real one, which lies outside the app's folders."""
    local = _install(tmp_path)
    own = local / "aimeat-agency" / "runtime" / "crewaimeat" / ".venv" / "Scripts" / "python.exe"
    own.parent.mkdir(parents=True)
    shutil.copy(sys.executable, own)
    shutil.copy(Path(sys.executable).parent.parent / "pyvenv.cfg", own.parent.parent)
    alive = tmp_path / "alive"
    code = f"import time\nwhile True:\n open({str(alive)!r}, 'a').write('x'); time.sleep(0.1)"
    ours = subprocess.Popen([str(own), "-c", code])
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        for _ in range(100):
            if alive.exists():
                break
            time.sleep(0.1)
        assert alive.exists() and ours.poll() is None
        assert _run("stop", local, local / "aimeat-agency").returncode == 0
        assert ours.wait(10) is not None
        size = alive.stat().st_size
        time.sleep(0.6)
        assert alive.stat().st_size == size, "the program it had started still runs"
        assert other.poll() is None
        assert (local / "aimeat-agency" / "runtime").is_dir(), "stopping deletes nothing"
    finally:
        for p in (ours, other):
            p.kill()
            p.wait()


def test_the_uninstaller_deletes_only_with_the_box_and_never_on_an_update():
    text = (WINDOWS / "hooks.nsh").read_text(encoding="utf-8-sig")
    code = "\n".join(re.sub(r"^\s*;.*", "", line) for line in text.splitlines())
    after = code[code.index("!macro NSIS_HOOK_POSTUNINSTALL") :]
    update, box = after.index("${If} $UpdateMode <> 1"), after.index("${If} $DeleteAppDataCheckboxState = 1")
    remove, otherwise = after.index("AGENCY_REMOVE_DATA remove"), after.index("${ElseIf} ${FileExists}")
    assert update < box < remove < otherwise
    assert code.count("AGENCY_REMOVE_DATA remove") == 1
    assert "RMDir /r" not in code, "Windows paths longer than 260 and links are the script's to handle"
    assert r"${TAURIDIR}\windows\remove-data.ps1" in code


def test_the_script_is_one_windows_powershell_can_read():
    """5.1 reads a file without a byte order mark in the computer's own code page."""
    SCRIPT.read_bytes().decode("ascii")
    names = set(re.findall(r'"\$app\\(\w+)"', SCRIPT.read_text(encoding="ascii")))
    assert names == {"runtime", "engine"}
