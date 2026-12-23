"""The computer's connection, watched: open it, keep it open, and always be able to say where it stands.

WHY. The owner opened 2.2.1 on a computer that was busy with other work (2026-12-23). The connection
program needed more than the minute it was given, the app gave up once and for good, and the reason went
to a window nobody reads. The page said "the connection service does not answer" from its first second,
with nothing to press, and claimed there were no agents. So one thread owns the connection from the app's
start to its end, and the page draws what this module says:

  off       nothing is connected yet, so there is nothing to open
  opening   the connection program is starting; `seconds` says how long this has gone on
  retry     it did not start; the next try is in `next_in` seconds, by itself, or now with `kick()`
  signin    it runs, and AIMEAT no longer accepts this computer's key: the person has to approve it again
  up        it answers
  job       a job of the person's own (connecting, an engine update) is changing it, and tells of itself

A slow start is not a failed one: while the program is alive it is waited for (`procs.SERVE_START_S`). A
connection that breaks later is opened again the same way.
"""

from __future__ import annotations

import threading
import time

from crewaimeat.aimeatagency import computer, jobs, problems, procs, store

RETRY_S = (10, 30, 60, 120, 300)
LOOK_S = 5.0
SPAWNER_LOOK_S = 60.0
_OWN_JOBS = ("computer", "connector")

_LOCK = threading.Lock()
_WAKE = threading.Event()
_STOP = threading.Event()
_NOW: dict = {"state": "off", "since": None, "attempt": 0, "next_at": None, "ref": None}


def _set(state: str, **kw) -> None:
    with _LOCK:
        if state != _NOW["state"] and "since" not in kw:
            kw["since"] = time.monotonic()
        _NOW.update(state=state, **kw)


def public() -> dict:
    with _LOCK:
        n = dict(_NOW)
    now = time.monotonic()
    return {
        "state": n["state"],
        "seconds": round(now - n["since"]) if n["since"] is not None else 0,
        "attempt": n["attempt"],
        "next_in": max(0, round(n["next_at"] - now)) if n["next_at"] is not None else None,
        "ref": n["ref"],
    }


def opening() -> bool:
    """Not open, and this module is on it: nobody asks AIMEAT anything now, and nobody calls it a fault."""
    return _NOW["state"] in ("opening", "retry")


def kick() -> dict:
    """Try now. A connection that answers is left as it is."""
    if _NOW["state"] == "retry":
        _set("opening", next_at=None)
    _WAKE.set()
    return public()


def stop() -> None:
    """The app is closing: open nothing any more."""
    _STOP.set()
    _WAKE.set()


def wanted() -> bool:
    return any(computer.holder(i["url"]) for i in store.instances()) or any(a.get("connected") for a in store.agents())


def _refused(held: dict[str, str]) -> bool:
    from crewaimeat import spawner
    from crewaimeat.agent_manifest import agent_local_name

    mine = computer.holder_names()
    return any(agent_local_name(i) in mine and t == spawner.REFUSED for i, t in held.items())


def _held() -> dict[str, str] | None:
    from crewaimeat import spawner

    return spawner.daemon_identities()


def _opened() -> None:
    """What waits for the connection: the service that starts agents, and whether AIMEAT pays for the model."""
    from crewaimeat.aimeatagency import modelkey

    procs.ensure_spawner()
    for i in store.instances():
        modelkey.status(i["url"], fresh=True)


def _open() -> bool:
    """One try. The first takes what is there or starts it; a later one starts it afresh, because a program
    that did not get ready may still hang around."""
    n = _NOW["attempt"] + 1
    _set("opening", attempt=n, next_at=None)
    t0 = time.monotonic()
    try:
        (procs.ensure_serve if n == 1 else procs.restart_serve)()
    except Exception as exc:  # noqa: BLE001 — the cause is one press away on the page, and it is tried again
        if _STOP.is_set():
            return False
        wait = RETRY_S[min(n, len(RETRY_S)) - 1]
        _set("retry", next_at=time.monotonic() + wait, ref=problems.note(exc, "link.open"))
        print(f"[aimeatagency] connection: not open after {time.monotonic() - t0:.0f}s, again in {wait}s", flush=True)
        return False
    print(f"[aimeatagency] connection: open in {time.monotonic() - t0:.0f}s", flush=True)
    return True


def _turn(looked: float) -> tuple[float, float]:
    """One look at the connection. Returns (seconds until the next look, when the spawner was last looked at)."""
    if any(j["kind"] in _OWN_JOBS for j in jobs.running()):
        _set("job", attempt=0, next_at=None, ref=None)
        return 1.0, looked
    if not wanted():
        _set("off", attempt=0, next_at=None, ref=None)
        return LOOK_S, looked
    held = _held()
    if held is None:
        if _NOW["state"] in ("up", "signin", "job"):  # it was open a moment ago: a restart answers again soon
            _WAKE.wait(3)
            held = _held()
        if held is None:
            left = (_NOW["next_at"] or 0) - time.monotonic()
            if _NOW["state"] == "retry" and left > 0:
                return left, looked
            if not _open():
                return 0.0, looked
            held = _held() or {}
    if _NOW["state"] not in ("up", "signin") or time.monotonic() - looked > SPAWNER_LOOK_S:
        _set_open(held)
        _opened()
        looked = time.monotonic()
    else:
        _set_open(held)
    return LOOK_S, looked


def _set_open(held: dict[str, str]) -> None:
    _set("signin" if _refused(held) else "up", attempt=0, next_at=None, ref=None)


def loop() -> None:
    looked = -1e9
    while not _STOP.is_set():
        try:
            wait, looked = _turn(looked)
        except Exception as exc:  # noqa: BLE001 — this thread is the connection's only keeper, so it goes on
            problems.note(exc, "link.loop")
            wait = LOOK_S
        _WAKE.wait(max(wait, 0.05))
        if _WAKE.is_set() and not _STOP.is_set():
            _WAKE.clear()


def start() -> None:
    if wanted():
        _set("opening")  # before the first page is drawn, so that it never shows a fault that is none
    threading.Thread(target=loop, name="connection", daemon=True).start()
