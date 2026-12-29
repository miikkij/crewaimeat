"""Whether the app starts with the computer: one entry of the person's own in Windows, and their choice.

The entry is a value under HKEY_CURRENT_USER's Run key, so it needs no administrator and concerns this
Windows user only. It starts the app into the tray (`--tray`), with no window. The value's name is the
product's name, which is also the name Tauri's uninstaller removes.

WHO DECIDES. A new installation is switched on, and the splash says so before anything runs. An installation
that updates from a version without this is asked once in the app, and nothing changes before an answer. The
answer is kept in `.agency2/startup.json`. Windows has a switch of its own for the same thing (Task Manager,
Settings): it leaves the entry in place and marks it, and that mark is respected here.

ONLY THE INSTALLED APP. The shell names its own program in AIMEAT_AGENCY_EXE when it is a release build on the
app's own port. A dev run, a test copy on another port and the installer's smoke test have no such name, and
then this module does not open the registry at all.
"""

from __future__ import annotations

import os

from crewaimeat.aimeatagency import paths

EXE_ENV = "AIMEAT_AGENCY_EXE"
NAME = "aimeat-agency"
TRAY_ARG = "--tray"
#: Written by the shell into the data folder when it lays the app out for the first time on this computer.
NEW = ".agency_new_installation"
RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"


class _WindowsRegistry:
    """The two calls this module needs, on HKEY_CURRENT_USER."""

    def get(self, key: str, name: str):
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                return winreg.QueryValueEx(k, name)[0]
        except FileNotFoundError:
            return None

    def put(self, key: str, name: str, value: str) -> None:
        import winreg

        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)

    def drop(self, key: str, name: str) -> None:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, name)
        except FileNotFoundError:
            pass


def _registry():
    return _WindowsRegistry()


def _windows() -> bool:
    return os.name == "nt"


def _exe() -> str:
    return os.environ.get(EXE_ENV, "").strip() if _windows() else ""


def available() -> bool:
    return bool(_exe())


def _command() -> str:
    return f'"{_exe()}" {TRAY_ARG}'


def _choice_file():
    return paths.state_dir() / "startup.json"


def _choice() -> dict:
    return paths.read_json(_choice_file(), {})


def _off_in_windows(reg) -> bool:
    mark = reg.get(APPROVED, NAME)
    return bool(isinstance(mark, bytes) and mark and mark[0] & 1)


def status() -> dict:
    if not available():
        return {"available": False, "on": False, "offer": False}
    reg = _registry()
    on = bool(reg.get(RUN, NAME)) and not _off_in_windows(reg)
    return {"available": True, "on": on, "offer": not on and "on" not in _choice()}


def choose(on: bool, version: str) -> dict:
    """The person's answer, or the switch. Written to Windows first: a choice that did not take is not kept."""
    reg = _registry()
    if on:
        reg.put(RUN, NAME, _command())
        reg.drop(APPROVED, NAME)  # the person says yes here, so an older "no" in Windows is over
    else:
        reg.drop(RUN, NAME)
        reg.drop(APPROVED, NAME)
    paths.write_json(_choice_file(), {"on": on, "version": version})
    return status()


def at_start(version: str) -> None:
    """Keep the entry true: made for a new installation, put back after an update took it, and moved when the
    app has moved. Never made for an installation that has not been asked."""
    if not available():
        return
    choice = _choice()
    if "on" not in choice:
        if (paths.data_dir() / NEW).is_file():
            choose(True, version)
        return
    if not choice["on"]:
        return
    reg = _registry()
    now = reg.get(RUN, NAME)
    if now is None and choice.get("version") == version:
        return  # nobody updated anything, so the person removed it: their choice, made elsewhere
    if now != _command():
        reg.put(RUN, NAME, _command())
    if choice.get("version") != version:
        paths.write_json(_choice_file(), {"on": True, "version": version})
