"""A run that turned the request down ends as DECLINED, not as done.

Measured 2026-10-02 on a hosted place: "add a contact to the CRM" to a concierge with no CRM tool. It
answered "I have no access to any CRM system", which was true, and the task was marked DONE, which was
not: the person's list said the contact was handled. The scaffold completes every run whose kickoff
returns, and a polite refusal is a kickoff that returns.

Whether a request can be done is the MODEL's judgement, and only the model can make it. What happens
next is code. So the model is given one tool, `decline_request(reason)`, and calling it is the whole of
its part: the reason is recorded against the task here, and `lifecycle.complete_callback` reads it and
ends the task with `end_declined` instead of completing it. The person sees, on the task itself, that
it was not done and why. Nothing parses the reply for "I cannot": a sentence is not a signal.

The node's own end for it is `aimeat_task_decline` (node and connector since 2026-10-04): the task goes
to 'declined' with the reason as its outcome, the owner's account records `agent_task_declined` and not
a failure, and no failure counter of the agent moves. Measured side by side on a local node
(2026-12-21, tests/test_task_decline_live.py): the old end, `aimeat_task_fail` "Declined: ...", left the
task 'failed', recorded `agent_task_failed` and took the agent's tasksFailed from 0 to 1. A workflow
step treats the two alike (it ends red after its retries, nothing waits), with the code TASK_DECLINED
instead of TASK_FAILED. A node or a connector that does not know the tool answers NOT_FOUND or
UNKNOWN_TOOL, and only then is the task failed the old way, with a message that starts with
DECLINED_PREFIX -- distinct from a crash, a refusal by the node (lifecycle.refusal_summary) or a failed
verify gate, each of which says its own thing.

A crew opts in by giving its agents the tool: a Python crew with `make_decline_tool(agent, task_id)`,
a crew definition with the tool id `decline`. A crew that does not is unchanged.
"""

from __future__ import annotations

import sys
import threading

DECLINED_PREFIX = "Declined:"
# The node's own limit on a decline's reason (DECLINE_REASON_MAX, services/agent/task-fanout.ts).
DECLINE_REASON_MAX = 2000
# What a node without POST .../decline (NOT_FOUND) or a connector without the tool (UNKNOWN_TOOL)
# answers. Only these hand the task to the old end; any other refusal is the node's word on THIS task.
_UNKNOWN_TO_THE_NODE = frozenset({"NOT_FOUND", "UNKNOWN_TOOL"})

_LOCK = threading.Lock()
# task id -> the reason the model gave. Taken (and so cleared) by the completion of that task.
_DECLINED: dict[str, str] = {}


def note_declined(task_id: str, reason: str) -> None:
    """Record that this task's request was turned down. The first reason given stands."""
    reason = " ".join(str(reason or "").split()) or "no reason was given"
    with _LOCK:
        _DECLINED.setdefault(task_id, reason)


def take_declined(task_id: str) -> str | None:
    """The reason this task was declined, or None; clears it, so a daemon does not keep old tasks."""
    with _LOCK:
        return _DECLINED.pop(task_id, None)


def declined_message(reason: str, deliverable_key: str | None = None) -> str:
    """What the task failure says: that it was not done, why, and where the full reply is."""
    msg = f"{DECLINED_PREFIX} the request was not carried out. {reason.rstrip('.')}."
    if deliverable_key:
        msg += f" The full reply is in memory at {deliverable_key}."
    return msg


def decline_reason(reason: str, deliverable_key: str | None = None, suffix: str = "") -> str:
    """The reason the node keeps on a declined task: why, and where the full reply is.

    Held to the node's own limit. When the model's reason is longer, it is the reason that is cut and
    the pointer to the full reply that stays, because the full reply holds all of it."""
    tail = (f" The full reply is in memory at {deliverable_key}." if deliverable_key else "") + suffix
    head = f"The request was not carried out. {reason.rstrip('.')}."
    room = DECLINE_REASON_MAX - len(tail)
    if len(head) > room:
        head = head[: max(room - 1, 0)].rstrip() + "\u2026"
    return (head + tail)[:DECLINE_REASON_MAX]


class DeclineNotRecorded(RuntimeError):
    """Neither the node's decline nor the old fail took the task: it is still open."""


def end_declined(
    call, agent_name: str, task_id: str, reason: str, deliverable_key: str | None = None, suffix: str = ""
) -> str:
    """End a task the agent declined. Answers which end the node took: "declined" or "failed".

    `aimeat_task_decline` first. A node or connector that does not know it (NOT_FOUND, UNKNOWN_TOOL)
    or an answer that never arrived gets the old end, `aimeat_task_fail` with "Declined: ...". Any
    other refusal of the decline is raised with the node's words: it is about this task (the owner
    already ended it, say), and failing it instead would only be refused the same way. A task left
    open would be run again and turned down again, for nothing, so nothing here ends quietly."""
    answer = call(
        agent_name,
        "aimeat_task_decline",
        {"task_id": task_id, "reason": decline_reason(reason, deliverable_key, suffix)},
        return_error=True,
    )
    if isinstance(answer, dict) and answer.get("ok") is False:
        err = answer.get("error") or {}
        code = err.get("code") if isinstance(err, dict) else None
        if code not in _UNKNOWN_TO_THE_NODE:
            msg = err.get("message") if isinstance(err, dict) else err
            raise DeclineNotRecorded(f"Declining task {task_id} failed: {code or 'refused'}: {msg}")
    elif answer is not None:
        return "declined"
    message = declined_message(reason, deliverable_key) + suffix
    if call(agent_name, "aimeat_task_fail", {"task_id": task_id, "message": message}) is None:
        raise DeclineNotRecorded(f"Declining task {task_id} failed")
    return "failed"


def make_decline_tool(agent_name: str, task_id: str | None):
    """The `decline_request` tool for one task's run."""
    from crewai.tools import tool

    @tool("decline_request")
    def decline_request(reason: str) -> str:
        """Call this when you will NOT carry out the request: you lack the tool or the access, it is
        outside what you do, or it should not be done. `reason` is one or two plain sentences for the
        person: what you could not do, why, and who or what can do it instead. The task is then recorded
        as declined rather than done. Still write your reply to the person as your final answer. Do not
        call this when you did the work, or did part of it -- say in your answer what is missing instead."""
        if not task_id:
            # A run with no task (a message) has nothing to mark; the reply itself is the answer.
            return "Noted. This request did not come as a task, so your reply is the whole answer."
        note_declined(task_id, reason)
        print(f"[{agent_name}] task {task_id} DECLINED by the agent: {reason}", file=sys.stderr)
        return "Recorded: this task will be marked as declined, with your reason. Now write your reply to the person."

    return decline_request
