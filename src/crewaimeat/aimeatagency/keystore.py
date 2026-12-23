"""Text sealed so that only this Windows user on this computer can open it (DPAPI).

WHY. Until 2.2.2 the app wrote the person's OpenRouter key into `<data>/.env` as plain text (CodeQL #55,
py/clear-text-storage-sensitive-data): a backup, a synced folder or a copied disk carried a key that
spends the person's money. Windows encrypts it here with a secret tied to the person's own sign-in, so
the file is worth nothing anywhere else. WHAT IT DOES NOT DO: a program that already runs as this person
can ask Windows for the same answer. No scheme without a password typed at every start prevents that.

The app ships for Windows only. Elsewhere (a dev run) nothing is sealed and nothing is written: `seal`
raises, and the key comes from the environment or from a `.env` the developer keeps.

ctypes and not pywin32: this is read at the start of every Python process the app starts.
"""

from __future__ import annotations

import ctypes
import os

_UI_FORBIDDEN = 0x1  # never a dialog: most callers have no window


class CannotSeal(RuntimeError):
    """The text could not be sealed or opened. The message never carries the text."""


class _Blob(ctypes.Structure):
    _fields_ = (("size", ctypes.c_uint32), ("data", ctypes.POINTER(ctypes.c_char)))


def available() -> bool:
    return os.name == "nt"


def _dpapi(function: str, raw: bytes) -> bytes:
    if not available():
        raise CannotSeal("this computer is not Windows: set OPENROUTER_API_KEY in the environment or in .env")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    buf = ctypes.create_string_buffer(raw, len(raw))
    given = _Blob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    # Both functions take (in, description, entropy, reserved, prompt, flags, out).
    if not getattr(crypt32, function)(
        ctypes.byref(given), None, None, None, None, ctypes.c_uint32(_UI_FORBIDDEN), ctypes.byref(out)
    ):
        raise CannotSeal(f"{function} failed: Windows error {ctypes.get_last_error()}")
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        kernel32.LocalFree(ctypes.cast(out.data, ctypes.c_void_p))


def seal(text: str) -> bytes:
    sealed = _dpapi("CryptProtectData", text.encode("utf-8"))
    if unseal(sealed) != text:  # proven to open again before anyone lets go of the original
        raise CannotSeal("what was sealed did not open to the same text")
    return sealed


def unseal(sealed: bytes) -> str:
    return _dpapi("CryptUnprotectData", sealed).decode("utf-8")
