"""A new version of the app itself, told while the app is open.

The shell asks once, on its own first screen, and the window's X only hides the app: a computer that stays
on never heard of a new version (the owner's, 2026-12-23: 2.2.2 went on running after 2.3.0 was out). So the
open app asks the same address and shows one line under the header.

THE APP IS NEVER REPLACED WHILE IT RUNS. The line's button closes everything here and leaves with
`EXIT_UPDATE`; the shell then opens itself again and updates from its first screen, before anything runs that
would hold a file. That is the one way an update has ever been installed. This module only reads a version
number: the signature is the shell's to check, on the file itself.
"""

from __future__ import annotations

import os
import threading
import time

from crewaimeat.connector_version import older, parse

FEED_ENV = "AIMEAT_AGENCY_UPDATES"  # the shell's own update address; without a shell there is none
EXIT_UPDATE = 75  # main.rs has the same number
EVERY_S = 3 * 3600
AGAIN_S = 15 * 60  # the computer was offline, or had just woken up

_LATEST: str | None = None
_WHY = ""  # why the last look read nothing


def look() -> str | None:
    """The newest version there is, or None when it could not be read. An earlier answer is kept."""
    global _LATEST, _WHY
    try:
        import requests

        r = requests.get(os.environ[FEED_ENV], timeout=20)
        r.raise_for_status()
        v = str(r.json()["version"])
    except Exception as exc:  # noqa: BLE001 — every one of these means "not checked", and it is tried again
        why = f"{type(exc).__name__}: {exc}"
        v = None
    else:
        why = "" if parse(v) else f"the answer names no version ({v!r})"
    if why:
        if why != _WHY:
            print(f"[aimeatagency] new version: not checked, {why[:300]}", flush=True)
        _WHY = why
        return None
    _LATEST, _WHY = v, ""
    return v


def newer(than: str) -> str | None:
    """The version to offer: one that is provably newer than the one running."""
    return _LATEST if older(than, _LATEST) else None


def loop() -> None:
    while True:
        time.sleep(EVERY_S if look() else AGAIN_S)


def run_in_background() -> None:
    if os.environ.get(FEED_ENV):
        threading.Thread(target=loop, name="app-updates", daemon=True).start()
