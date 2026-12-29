"""What the app says about itself, in a file the person can open from the Health page.

Until 2.3.x these lines went to a console window that was kept open for them. The app has no such window
now, so its output goes here: `.agency2/logs/app.log`, at most LIMIT bytes plus one older file. It is written
for the person and for whoever helps them, so the text may be copied and sent on, and no secret is in it:
the per-launch token, the model key and anything shaped like one is replaced before the line is written.

`start.log` beside it is the shell's: the raw output of the process from before this module takes over, which
is where an import that fails or a crash inside a library leaves its last words.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import sys
import threading
import time
from pathlib import Path

from crewaimeat.aimeatagency import paths

LIMIT = 512 * 1024
_SECRET_ENV = ("AIMEAT_AGENCY_TOKEN", paths.ENV_KEY)
_SHAPES = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"), "[secret]"),
    (re.compile(r"\beyJ[\w-]{8,}(?:\.[\w-]+){1,2}"), "[secret]"),
    (re.compile(r"(?i)\b(bearer)\s+[^\s'\"]+"), r"\1 [secret]"),
    (re.compile(r"(?i)([?&](?:boot|token|key|code|state|api_key)=)[^&\s'\"]+"), r"\1[secret]"),
)


def redact(text: str) -> str:
    for var in _SECRET_ENV:
        value = os.environ.get(var, "").strip()
        if len(value) >= 8:
            text = text.replace(value, "[secret]")
    for shape, instead in _SHAPES:
        text = shape.sub(instead, text)
    return text


def path() -> Path:
    return paths.contained(paths.logs_dir() / "app.log")


class Log(io.TextIOBase):
    """A text stream that keeps whole lines, without secrets, in a file of bounded size."""

    encoding = "utf-8"

    def __init__(self, file: Path, limit: int = LIMIT) -> None:
        self._file, self._limit = file, limit
        self._lock = threading.RLock()
        self._part = ""

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        with self._lock:
            # A secret can arrive in two writes, so a line is looked at when it is whole.
            *lines, self._part = (self._part + text).split("\n")
            if len(self._part) > 8192:
                lines, self._part = [*lines, self._part], ""
            for line in lines:
                self._keep(line)
        return len(text)

    def _keep(self, line: str) -> None:
        if not line.strip():
            return
        data = (time.strftime("%Y-%m-%d %H:%M:%S ") + redact(line.rstrip("\r")) + "\n").encode("utf-8", "replace")
        try:
            if self._file.exists() and self._file.stat().st_size + len(data) > self._limit:
                os.replace(self._file, self._file.with_name(self._file.name + ".1"))
            with open(self._file, "ab") as f:
                f.write(data)
        except OSError as e:
            # A locked file must not stop the app for a line about itself. The shell's file gets the line instead:
            # the process still holds it as its first stderr, and the Health page shows both.
            if sys.__stderr__ is not None:
                with contextlib.suppress(OSError):  # a full disk takes neither file
                    print(f"app.log could not be written ({e}): {redact(line)}", file=sys.__stderr__)


def take_over() -> None:
    """From here on what this process prints goes to the log. The standard library and uvicorn ask for
    `sys.stderr` when they write or are set up, so this comes before the server starts."""
    sys.stdout = sys.stderr = Log(path())


def _last(file: Path, size: int) -> str:
    try:
        with open(file, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - size))
            return f.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def tail(size: int = 24_000) -> str:
    """The end of the log. The shell's file comes first when it holds something: it is about the start."""
    parts = [redact(_last(paths.logs_dir() / "start.log", 6_000)), _last(path(), size)]
    return "\n\n".join(p for p in parts if p)
