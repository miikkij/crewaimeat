"""The app's two programs end together: the one with the window (Tauri, `aimeat-agency.exe`) and this server.

There used to be a console window between them, and closing it closed the app. Without it nothing on the
screen shows that this process runs, so neither may outlive the other:

  * The window's program is gone (it crashed, or an installer ended it): `watch` notices and the server closes
    the connection, the agents and itself, the way Shut down does.
  * This server is gone without having closed anything (it crashed): the window's program runs
    `python -m crewaimeat.aimeatagency --stop`, which is `stop_left` here, and says on the screen that the app
    stopped.

A Windows job object would do both with less code, and would take with it a browser window the app opened for
the person, which is a child of this process too.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable

PID_ENV = "AIMEAT_AGENCY_SHELL_PID"


def _wait(pid: int) -> None:
    """Return when the process is gone."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = k.OpenProcess(0x0010_0000, False, pid)  # SYNCHRONIZE: may be waited for, and nothing more
        if handle:
            k.WaitForSingleObject(handle, 0xFFFF_FFFF)
            k.CloseHandle(handle)
        return
    while True:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(1)


def watch(pid: int, on_gone: Callable[[], object]) -> None:
    def _loop() -> None:
        _wait(pid)
        on_gone()

    threading.Thread(target=_loop, name="shell-watch", daemon=True).start()


def stop_left() -> int:
    """Close what a server that fell left running: the agents' service and the connection."""
    from crewaimeat.aimeatagency import procs

    procs.stop_spawner()
    procs.stop_serve()
    return 0
