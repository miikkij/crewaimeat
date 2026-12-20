"""A definition's cap on one run: `run_budget: {"tokens": N, "model_calls": M}`.

WHY. A definition can run away with nobody seeing it. Measured 12.-20.12.2026: cve-vahti used 0.7-2.06 M
tokens per run and kiikari-aamuvuoro 0.1-1.2 M, because tool answers of 600 000 and 900 000 characters
stayed in the conversation and were sent again on every model call. The owner learned it when somebody
counted. A cap does not repair a definition; it stops a runaway run and says why (spec doc-mxjmoayizfx0,
section 11, approved by Jouni 2026-12-20).

WHAT IS COUNTED. Exactly what the run's statistics line counts (`run_stats.usage_of` over the crew,
each LLM object once, as the difference since the kickoff began): `tokens` is `tokens_total` (input
and output, cached input included) and `model_calls` is `llm_requests`. So the number on the stats line,
the number on the node's page and the number the cap is held to are one number.

WHAT HAPPENS AT THE CAP. Before each model call of the crew the count is read; when it is at the cap or
past it, that call is not made and `RunBudgetReached` is raised instead. A call already in flight is
never cut: it is paid for, and its answer may be exactly what gets written. A run can therefore end
one call past its cap, and the reason says by how much. The run then ends with what it has written
(`aimeat_crew._ClosingCrew`): writes the tools already made stay, the answers of the tasks that
finished are the deliverable, and the task FAILS with `RUN_BUDGET_REACHED` and the numbers (Jouni,
2026-12-20: a run that did not do its whole work is not done). It is not run again: the same
definition would reach the same cap.

NO DEFAULT. A definition without the field runs as before. This repository invents no limits (CLAUDE.md,
"NO OUTPUT LIMITS"); the cap is the owner's number. Money (`usd`) is not a key: a price is known only
when the provider reports one, and a cap that cannot be checked is not a cap (Jouni, 2026-12-20).
"""

from __future__ import annotations

import sys
import threading
from typing import Any

KEYS = ("tokens", "model_calls")
REASON_CODE = "RUN_BUDGET_REACHED"
# The run_stats field each key is held against.
_COUNTED = {"tokens": "tokens_total", "model_calls": "llm_requests"}


def validation_errors(value: object) -> list[str]:
    """What is wrong with a definition's `run_budget`; [] when it is absent or fine."""
    if value is None:
        return []
    shape = f"run_budget: must be an object with {' and/or '.join(KEYS)}, each a whole number above 0"
    if not isinstance(value, dict) or not value:
        return [shape]
    errors: list[str] = []
    unknown = sorted(set(value) - set(KEYS))
    if unknown:
        errors.append(f"run_budget: unknown field(s) {', '.join(map(str, unknown))}; it takes {', '.join(KEYS)}")
    for key in KEYS:
        v = value.get(key)
        if key in value and (not isinstance(v, int) or isinstance(v, bool) or v <= 0):
            errors.append(f"run_budget.{key}: must be a whole number above 0, got {v!r}")
    if not any(k in value for k in KEYS):
        errors.append(shape)
    return errors


def _base_exception() -> type[Exception]:
    """crewai's own "deliberate stop": its agent re-raises it instead of retrying the task
    (`crewai.agent.core._passthrough_exceptions`), and its task and crew let it through. A plain
    Exception would be retried `max_retry_limit` times by the agent before it surfaced."""
    try:
        from crewai.hooks.dispatch import HookAborted

        return HookAborted
    except Exception:  # noqa: BLE001 — an older crewai: still a stop, only retried first
        return Exception


class RunBudgetReached(_base_exception()):  # type: ignore[misc]
    """The run reached its definition's cap; the model call that raised it was not made."""

    def __init__(self, reason: str, used: dict[str, int]) -> None:
        super().__init__(reason)
        self.reason = reason
        self.used = dict(used)


def _over(budget: dict, used: dict[str, int]) -> list[str]:
    """The keys of `budget` that `used` has reached."""
    return [k for k in KEYS if k in budget and int(used.get(_COUNTED[k], 0) or 0) >= int(budget[k])]


class Guard:
    """Holds one run's crew to its cap: wraps `call` on each of the crew's LLM objects for the length
    of the kickoff, and takes the wrappers off again (an LLM can outlive the run: a resident thread's
    liaison serves the next task)."""

    def __init__(self, budget: dict, crew: Any) -> None:
        from crewaimeat.run_stats import snapshot

        self.budget = dict(budget)
        self._crew = crew
        self._baseline = snapshot(crew)
        self._wrapped: list[tuple[Any, bool, Any]] = []  # (llm, had its own `call`, that `call`)
        self._lock = threading.Lock()
        self.stopped: dict[str, int] | None = None

    def used(self) -> dict[str, int]:
        from crewaimeat.run_stats import usage_of

        return usage_of(self._crew, self._baseline)

    def check(self) -> None:
        """Raise RunBudgetReached when the run is at its cap; called before each model call."""
        used = self.used()
        over = _over(self.budget, used)
        if over:
            with self._lock:
                if self.stopped is None:
                    self.stopped = used
            raise RunBudgetReached(f"{REASON_CODE}: {numbers(self.budget, used)}", used)

    def _llms(self) -> list[Any]:
        agents = list(getattr(self._crew, "agents", None) or [])
        manager = getattr(self._crew, "manager_agent", None)
        if manager is not None:
            agents.append(manager)
        seen: set[int] = set()
        out = []
        for agent in agents:
            llm = getattr(agent, "llm", None)
            if llm is None or id(llm) in seen or not callable(getattr(llm, "call", None)):
                continue
            seen.add(id(llm))
            out.append(llm)
        return out

    def install(self) -> None:
        for llm in self._llms():
            # An LLM may already carry an instance-level `call` (run_stats.CodeCalls wraps that way);
            # it stays inside this wrapper and is put back afterwards.
            own = "call" in getattr(llm, "__dict__", {})
            previous = llm.__dict__.get("call") if own else None
            inner = llm.call

            def call(*args: Any, _inner: Any = inner, **kwargs: Any) -> Any:
                self.check()
                return _inner(*args, **kwargs)

            try:
                object.__setattr__(llm, "call", call)
            except Exception as exc:  # noqa: BLE001 — an LLM that cannot be wrapped is named, not hidden
                print(
                    f"[run_budget] could not hold {type(llm).__name__} to the cap ({type(exc).__name__}); "
                    "its calls are counted but not stopped",
                    file=sys.stderr,
                )
                continue
            self._wrapped.append((llm, own, previous))

    def uninstall(self) -> None:
        for llm, own, previous in reversed(self._wrapped):
            try:
                if own:
                    object.__setattr__(llm, "call", previous)
                else:
                    llm.__dict__.pop("call", None)
            except Exception as exc:  # noqa: BLE001
                print(f"[run_budget] could not unwrap {type(llm).__name__} ({type(exc).__name__})", file=sys.stderr)
        self._wrapped.clear()


def numbers(budget: dict, used: dict[str, int]) -> str:
    """`tokens 312 400 / 300 000 after 14 model calls`, the numbers the owner set and the run used."""

    def n(v: Any) -> str:
        return f"{int(v or 0):,}".replace(",", " ")

    parts = []
    if "tokens" in budget:
        parts.append(f"tokens {n(used.get('tokens_total'))} / {n(budget['tokens'])}")
    if "model_calls" in budget:
        parts.append(f"model calls {n(used.get('llm_requests'))} / {n(budget['model_calls'])}")
    text = ", ".join(parts)
    if "model_calls" not in budget:
        text += f" after {n(used.get('llm_requests'))} model calls"
    return text


def task_label(task: Any, index: int) -> str:
    """A task's name as the definition gave it (its id), else its place in the crew."""
    name = getattr(task, "name", None)
    return str(name).strip() if isinstance(name, str) and name.strip() else f"task {index + 1}"


def finished(tasks: list[Any]) -> tuple[list[tuple[str, str]], list[str]]:
    """([(label, answer)] of the tasks that finished, [label] of those that did not)."""
    done: list[tuple[str, str]] = []
    not_done: list[str] = []
    for i, task in enumerate(tasks):
        output = getattr(task, "output", None)
        raw = getattr(output, "raw", None) if output is not None else None
        if isinstance(raw, str) and raw.strip():
            done.append((task_label(task, i), raw.strip()))
        else:
            not_done.append(task_label(task, i))
    return done, not_done


def stopped_message(budget: dict, used: dict[str, int], done: list[str], not_done: list[str]) -> str:
    """The task's failure message: the code, the numbers, and which tasks finished."""
    return (
        f"{REASON_CODE}: {numbers(budget, used)}. "
        f"Done: {', '.join(done) or 'none'}. Not done: {', '.join(not_done) or 'none'}. "
        "The answers of the tasks that finished are the deliverable; the definition's run_budget is the owner's number."
    )


def partial_deliverable(done: list[tuple[str, str]]) -> str:
    """What the run wrote, as the deliverable: each finished task's answer under its name."""
    if len(done) == 1:
        return done[0][1]
    return "\n\n".join(f"## {label}\n\n{answer}" for label, answer in done)
