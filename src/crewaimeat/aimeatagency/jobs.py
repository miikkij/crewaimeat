"""What the app is doing right now, step by step, for the page to show while it happens.

Anything that takes more than a moment (connecting the computer, writing a definition, making an agent,
updating the connector) runs as a JOB: a thread with named steps. The page polls `/api/jobs/<id>` once a
second and draws each step with its state and its running time, so the person never looks at a button
that does nothing (the owner's words on 2.1.0, 2026-12-22: "no spinner and no status of what the system
is doing"; writing a definition was one 50 s request with nothing on the page).

A step's `key` is a text key the page translates; `detail` is what is known at this moment (who the model
has written so far, how many seconds, which version). A failure carries the person's sentence, with the
whole cause behind its reference (problems.py).
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

KEEP = 40  # finished jobs kept for a page that asks late


class StepFailed(Exception):
    """The job ends here, and the message is already written for the person."""


class Cancelled(Exception):
    """The person asked for it to end."""


class Job:
    def __init__(self, kind: str, subject: str, steps: list[str]):
        self.id = uuid.uuid4().hex[:12]
        self.kind, self.subject = kind, subject
        self.status = "running"
        self.started, self.ended = time.time(), None
        self.error: str | None = None
        self.result: Any = None
        self.data: dict = {}  # what the page needs mid-way: a code, an address to open
        self.steps = [{"key": k, "state": "todo", "started": None, "ended": None, "detail": {}} for k in steps]
        self._lock = threading.Lock()
        self._cancel = threading.Event()

    # ── written by the job's own thread ──

    @contextmanager
    def step(self, key: str):
        s = next((x for x in self.steps if x["key"] == key), None)
        if s is None:
            s = {"key": key, "state": "todo", "started": None, "ended": None, "detail": {}}
            with self._lock:
                self.steps.append(s)
        self.check()
        s.update(state="active", started=time.time())
        try:
            yield s
        except BaseException:
            s.update(state="failed", ended=time.time())
            raise
        s.update(state="done" if s["state"] == "active" else s["state"], ended=time.time())

    def skip(self, key: str) -> None:
        for s in self.steps:
            if s["key"] == key:
                s["state"] = "skipped"

    def note(self, **detail) -> None:
        """What is known now about the step in progress."""
        for s in self.steps:
            if s["state"] == "active":
                s["detail"] = {**s["detail"], **detail}

    def check(self) -> None:
        if self._cancel.is_set():
            raise Cancelled()

    def wait(self, seconds: float) -> None:
        """Sleep that ends at once when the person cancels."""
        if self._cancel.wait(seconds):
            raise Cancelled()

    def until(self, probe: Callable[[], Any], *, timeout: float, every: float = 1.0) -> Any:
        """The first truthy answer of `probe`, or None when `timeout` seconds have passed."""
        end = time.monotonic() + timeout
        while True:
            got = probe()
            if got:
                return got
            if time.monotonic() >= end:
                return None
            self.wait(every)

    # ── read by the page ──

    def public(self) -> dict:
        now = time.time()
        with self._lock:
            steps = [dict(s) for s in self.steps]
        for s in steps:
            s["seconds"] = round((s["ended"] or now) - s["started"], 1) if s["started"] else None
        return {
            "id": self.id,
            "kind": self.kind,
            "subject": self.subject,
            "status": self.status,
            "seconds": round((self.ended or now) - self.started, 1),
            "steps": steps,
            "data": self.data,
            "error": self.error,
            "result": self.result,
        }


_JOBS: dict[str, Job] = {}
_LOCK = threading.Lock()


def start(kind: str, subject: str, steps: list[str], work: Callable[[Job], Any], *, lang: str = "fi") -> Job:
    """Run `work(job)` in a thread. One job per (kind, subject) at a time: a second press gets the first."""
    with _LOCK:
        for j in _JOBS.values():
            if j.kind == kind and j.subject == subject and j.status == "running":
                return j
        job = Job(kind, subject, steps)
        _JOBS[job.id] = job
        done = [j for j in _JOBS.values() if j.status != "running"]
        for old in sorted(done, key=lambda j: j.started)[: max(0, len(done) - KEEP)]:
            _JOBS.pop(old.id, None)

    def _run() -> None:
        from crewaimeat.aimeatagency import problems

        try:
            job.result = work(job)
            job.status = "done"
        except Cancelled:
            job.status = "cancelled"
        except StepFailed as exc:
            job.error, job.status = str(exc), "failed"
        except Exception as exc:  # noqa: BLE001 — the whole cause goes to the problems log, a sentence here
            said = problems.say(exc, f"job.{kind}", lang)
            job.error, job.status = said[:1].upper() + said[1:], "failed"  # it stands alone on the page
        finally:
            job.ended = time.time()
            print(f"[aimeatagency] {kind} {subject}: {job.status} in {job.ended - job.started:.0f}s", flush=True)

    threading.Thread(target=_run, name=f"job-{kind}-{subject}", daemon=True).start()
    return job


def get(job_id: str) -> Job | None:
    return _JOBS.get(job_id)


def cancel(job_id: str) -> bool:
    j = _JOBS.get(job_id)
    if j is None or j.status != "running":
        return False
    j._cancel.set()
    return True


def running() -> list[dict]:
    with _LOCK:
        live = [j for j in _JOBS.values() if j.status == "running"]
    return [j.public() for j in live]
