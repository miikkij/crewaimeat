"""One line per crew run: which path it took, how many model calls and tokens it cost, how long it took.

Until this, nothing on this machine could say how many runs needed a model at all. The ledger knows the
money per model call (`crewaimeat costs`), and the eval context knows the tokens of a run that
published a deliverable, but a deterministic run left no trace, and neither could tell a ceremony call
(the liaison's "done") from the work.

Each run appends one JSON line to `<AIMEAT_HOME>/stats/runs-YYYY-MM.jsonl`:

    {"at", "agent", "task", "source", "path", "duration_s", "llm_requests",
     "tokens_in", "tokens_out", "tokens_total", "tokens_cached", "function_calls", "function_ms",
     "model", "outcome", "error"}

`path` is `model` (a crewai kickoff ran) or `deterministic` (`on_task` answered in code, or a ceremony
the scaffold settles itself). A deterministic run can still have used a model: a tool that calls
`get_llm()` itself, as the newspaper's writers do. Those calls are counted on the run's line (`CodeCalls`),
so `deterministic` with `llm_requests` above zero reads "the loop is code, the writing is a model's".
`function_calls` / `function_ms` count the node's AI functions the run
called (crewaimeat.function_tools): a crew that hands its model work to a function shows the move as
model -> deterministic with function_calls above zero. The scaffold then writes the agent's own 30-day rollup to its node key
`agents.<agent>.statistics.custom.runs` (owner visibility), beside `eval_context`, which is where an
AIMEAT view can read it today. Where the node's own telemetry should hold these numbers is an open
question with aimeat-protocol (spec doc-mxjmoayizfx0, Q2).

Recording never raises: a run's statistics must not be what fails the run.

`crewaimeat stats [--days N] [--agent NAME] [--json]` prints the fleet's split.
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import json
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PATHS = ("model", "deterministic")
ROLLUP_DAYS = 30
RECENT = 10


def stats_dir() -> Path:
    from crewaimeat._home import aimeat_home

    return Path(aimeat_home()) / "stats"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def snapshot(crew: Any) -> Any:
    """The crew's usage counters now (`Crew.calculate_usage_metrics`), None when it has none.

    crewai's counters live in each LLM object and grow for its whole life, and a liaison's LLM lives
    from one task to the next in a resident thread, so a run's usage is the DIFFERENCE between a
    snapshot before its kickoff and one after.

    Each LLM object is counted ONCE. `Crew.calculate_usage_metrics` sums per agent, and the agents of a
    crew usually share one LLM (`llm=ctx.llm`), so five agents counted that one LLM's calls five times."""
    agents = list(getattr(crew, "agents", None) or [])
    manager = getattr(crew, "manager_agent", None)
    if manager is not None:
        agents.append(manager)
    seen: set[int] = set()
    total = None
    for agent in agents:
        llm = getattr(agent, "llm", None)
        if llm is None or id(llm) in seen or not hasattr(llm, "get_token_usage_summary"):
            continue
        seen.add(id(llm))
        try:
            um = llm.get_token_usage_summary()
        except Exception:  # noqa: BLE001 — an LLM without a counter adds nothing
            continue
        if total is None:
            total = um.model_copy() if hasattr(um, "model_copy") else um
        else:
            total.add_usage_metrics(um)
    if total is not None:
        return total
    return getattr(crew, "usage_metrics", None)


def usage_of(crew: Any, baseline: Any = None) -> dict[str, int]:
    """Token and request counts a kickoff added since `baseline` (all of them without one), {} when
    unknown."""
    um = snapshot(crew)
    if um is None:
        return {}
    if baseline is not None:
        try:
            um = um.delta_since(baseline)
        except Exception:  # noqa: BLE001 — an older crewai without delta_since: report the totals
            pass
    return _counts(um)


def _counts(um: Any) -> dict[str, int]:
    """A crewai UsageMetrics as the fields of a run's line."""
    out: dict[str, int] = {}
    for src, dst in (
        ("successful_requests", "llm_requests"),
        ("prompt_tokens", "tokens_in"),
        ("completion_tokens", "tokens_out"),
        ("total_tokens", "tokens_total"),
        ("cached_prompt_tokens", "tokens_cached"),
    ):
        v = getattr(um, src, None)
        if isinstance(v, int) and not isinstance(v, bool):
            out[dst] = v
    return out


class CodeCalls:
    """The model calls one run made IN CODE: by a tool that calls `get_llm()` itself, outside any crew.

    WHY. The newspaper's five writers run on the `on_task` path and write with a model inside their
    tool. Nothing counted those calls: no crew is kicked off, so `usage_of` has nothing to read, and the
    completion named no model. Measured 2026-12-16 on the evening edition: six runs with `llm_requests`
    0 and `model` None, and a workflow log whose every step said the model was not reported.

    HOW. While a run's ledger is open (`code_calls`), `get_llm` hands it each LLM it builds. The ledger
    keeps that LLM's usage counter as it was and wraps its `call`, so after each answer it knows who
    answered (`llm.resolved_model`, read straight after the call, in the calling thread). The usage is
    the difference at the end, each LLM object once. The wrapper is on the object, so a call from another
    thread is counted too; an LLM BUILT in another thread is not, because the ledger is found through a
    ContextVar (none of the pipelines does that today)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._watched: list[tuple[Any, Any]] = []  # (llm, its usage counter when the run took it)
        self.calls = 0
        self.model: str | None = None
        self.provider: str | None = None

    def watch(self, llm: Any) -> None:
        inner = getattr(llm, "call", None)
        if llm is None or not callable(inner) or any(w is llm for w, _ in self._watched):
            return
        try:
            base = llm.get_token_usage_summary()
            base = base.model_copy() if hasattr(base, "model_copy") else base
        except Exception:  # noqa: BLE001 — an LLM without a counter is still watched for who answered
            base = None

        def call(*args: Any, **kwargs: Any) -> Any:
            out = inner(*args, **kwargs)
            self._answered(llm)
            return out

        try:
            object.__setattr__(llm, "call", call)
        except Exception as exc:  # noqa: BLE001 — statistics never break a model call
            print(f"[stats] could not watch {type(llm).__name__} ({type(exc).__name__})", file=sys.stderr)
            return
        self._watched.append((llm, base))

    def _answered(self, llm: Any) -> None:
        try:
            from crewaimeat.llm import resolved_model, resolved_provider

            model, provider = resolved_model(llm), resolved_provider()
        except Exception:  # noqa: BLE001
            model, provider = getattr(llm, "model", None), None
        with self._lock:
            self.calls += 1
            if isinstance(model, str) and model.strip():
                self.model = model.strip()
                self.provider = provider.strip() if isinstance(provider, str) and provider.strip() else None

    def served(self) -> dict[str, str] | None:
        """`{"model", "provider"?}` of the last call answered, None when the run made no model call."""
        if not self.calls or not self.model:
            return None
        return {"model": self.model, **({"provider": self.provider} if self.provider else {})}

    def usage(self) -> dict[str, int]:
        """What the watched LLMs counted since the run took them, {} when no call was made."""
        total = None
        for llm, base in self._watched:
            try:
                um = llm.get_token_usage_summary()
                if base is not None:
                    um = um.delta_since(base)
            except Exception:  # noqa: BLE001 — an LLM without a counter adds nothing
                continue
            if total is None:
                total = um.model_copy() if hasattr(um, "model_copy") else um
            else:
                total.add_usage_metrics(um)
        return _counts(total) if total is not None else {}


_CODE_CALLS: contextvars.ContextVar[CodeCalls | None] = contextvars.ContextVar(
    "crewaimeat_run_code_calls", default=None
)


@contextlib.contextmanager
def code_calls() -> Iterator[CodeCalls]:
    """Open the ledger of the model calls made in code, for the run step inside the `with`."""
    ledger = CodeCalls()
    token = _CODE_CALLS.set(ledger)
    try:
        yield ledger
    finally:
        _CODE_CALLS.reset(token)


def watch_llm(llm: Any) -> None:
    """`get_llm` calls this with each LLM it builds; a no-op outside `code_calls`. Never raises."""
    ledger = _CODE_CALLS.get()
    if ledger is not None:
        try:
            ledger.watch(llm)
        except Exception as exc:  # noqa: BLE001
            print(f"[stats] LLM not watched ({type(exc).__name__}: {exc})", file=sys.stderr)


# The AI-function calls of the run in progress: [count, milliseconds]. A ContextVar, so the threads of a
# fleet host each count their own run; a Timer starts a fresh count.
_FUNCTIONS: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar("crewaimeat_run_functions", default=None)


def note_function_call(ms: int) -> None:
    """Count one AI-function call of the run in progress (crewaimeat.function_tools)."""
    acc = _FUNCTIONS.get()
    if acc is None:
        acc = [0, 0]
        _FUNCTIONS.set(acc)
    acc[0] += 1
    acc[1] += max(0, int(ms))


class Timer:
    """Wall-clock of one run, started when the run's build starts. Starting one starts the run's
    AI-function count from zero."""

    def __init__(self) -> None:
        self.at = _now().isoformat(timespec="seconds")
        self._t0 = time.monotonic()
        self._functions = [0, 0]
        _FUNCTIONS.set(self._functions)

    def functions(self) -> tuple[int, int]:
        return self._functions[0], self._functions[1]

    def seconds(self) -> float:
        return round(time.monotonic() - self._t0, 3)


def record(
    agent: str,
    task_id: str | None,
    *,
    path: str,
    timer: Timer,
    usage: dict[str, int] | None = None,
    model: str | None = None,
    source: str | None = None,
    outcome: str = "ok",
    error: str | None = None,
    budget: dict | None = None,
    tool_limits: dict | None = None,
    tool_limits_notice: dict | None = None,
) -> dict:
    """Append one run's line and return it. Never raises. A run stopped at its definition's cap has
    `outcome` "budget" and carries the cap it was held to as `budget` (crewaimeat.run_budget). A run that
    was refused a tool call carries `tool_limits`, per tool id the limit, the calls made and the calls
    refused (crewaimeat.tool_limits); its outcome is its own. `tool_limits_notice` beside it says that the
    node sends the owner's notification about it, and for which revision of the definition."""
    rec: dict[str, Any] = {
        "at": timer.at,
        "agent": agent,
        "task": task_id,
        "source": source or "task",
        "path": path if path in PATHS else "model",
        "duration_s": timer.seconds(),
        "llm_requests": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "tokens_total": 0,
        "tokens_cached": 0,
        "function_calls": timer.functions()[0] if hasattr(timer, "functions") else 0,
        "function_ms": timer.functions()[1] if hasattr(timer, "functions") else 0,
        **(usage or {}),
        "model": model,
        "outcome": outcome,
    }
    if error:
        rec["error"] = error[:500]
    if budget:
        rec["budget"] = dict(budget)
    if tool_limits:
        rec["tool_limits"] = dict(tool_limits)
    if tool_limits_notice:
        rec["tool_limits_notice"] = dict(tool_limits_notice)
    try:
        d = stats_dir()
        d.mkdir(parents=True, exist_ok=True)
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with open(d / f"runs-{timer.at[:7]}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception as exc:  # noqa: BLE001 — statistics never fail a run
        print(f"[{agent}] run statistics not written: {exc!r}", file=sys.stderr)
    return rec


def read(days: int = ROLLUP_DAYS, agent: str | None = None, root: Path | None = None) -> list[dict]:
    """The recorded runs of the last `days` days, oldest first, optionally of one agent."""
    root = root or stats_dir()
    since = (_now() - timedelta(days=days)).isoformat(timespec="seconds")
    out: list[dict] = []
    if not root.is_dir():
        return out
    for f in sorted(root.glob("runs-*.jsonl")):
        if f.stem[5:] < since[:7]:
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or str(rec.get("at", "")) < since:
                continue
            if agent and rec.get("agent") != agent:
                continue
            out.append(rec)
    out.sort(key=lambda r: r.get("at", ""))
    return out


def summarize(records: Iterable[dict]) -> dict[str, dict]:
    """Per agent: runs by path, failed runs, model requests, tokens and time."""
    agg: dict[str, dict] = {}
    for r in records:
        a = agg.setdefault(
            str(r.get("agent")),
            {
                "runs": 0,
                "model": 0,
                "deterministic": 0,
                "failed": 0,
                "llm_requests": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "tokens_total": 0,
                "function_calls": 0,
                "duration_s": 0.0,
            },
        )
        a["runs"] += 1
        a[r.get("path") if r.get("path") in PATHS else "model"] += 1
        if r.get("outcome") != "ok":
            a["failed"] += 1
        if r.get("outcome") == "budget":  # failed, and the reason is the definition's cap
            a["budget"] = a.get("budget", 0) + 1
        for k in ("llm_requests", "tokens_in", "tokens_out", "tokens_total", "function_calls"):
            v = r.get(k)
            if isinstance(v, int):
                a[k] += v
        if isinstance(r.get("duration_s"), (int, float)):
            a["duration_s"] = round(a["duration_s"] + r["duration_s"], 3)
    for a in agg.values():
        a["deterministic_share"] = round(a["deterministic"] / a["runs"], 3) if a["runs"] else 0.0
        a["avg_duration_s"] = round(a["duration_s"] / a["runs"], 1) if a["runs"] else 0.0
    return agg


def rollup(agent: str, days: int = ROLLUP_DAYS, root: Path | None = None) -> dict:
    """The agent's own summary for its node key: totals of the window and its last runs."""
    recs = read(days, agent, root)
    total = summarize(recs).get(agent) or {"runs": 0}
    return {
        "window_days": days,
        "updated": _now().isoformat(timespec="seconds"),
        **total,
        "recent": [
            {
                **{
                    k: r.get(k) for k in ("at", "task", "path", "duration_s", "llm_requests", "tokens_total", "outcome")
                },
                **{k: r[k] for k in ("tool_limits", "tool_limits_notice") if r.get(k)},
            }
            for r in recs[-RECENT:]
        ],
    }


def publish_rollup(agent: str, call: Callable[..., Any], node_key: str) -> None:
    """Write the agent's rollup to `node_key` with the agent's own credential. Never raises."""
    try:
        call(agent, "aimeat_memory_write", {"key": node_key, "value": rollup(agent), "visibility": "owner"})
    except Exception as exc:  # noqa: BLE001 — statistics never fail a run
        print(f"[{agent}] run statistics not published: {exc!r}", file=sys.stderr)


def _table(summary: dict[str, dict]) -> str:
    head = f"{'agent':<34} {'runs':>5} {'model':>6} {'determ':>7} {'share':>6} {'failed':>6} {'calls':>6} {'tokens':>10} {'avg s':>7}"
    lines = [head, "-" * len(head)]
    keys = ("runs", "model", "deterministic", "failed", "llm_requests", "tokens_total", "duration_s")
    totals = dict.fromkeys(keys, 0)
    for name, a in sorted(summary.items(), key=lambda kv: -kv[1]["tokens_total"]):
        lines.append(
            f"{name[:34]:<34} {a['runs']:>5} {a['model']:>6} {a['deterministic']:>7} "
            f"{a['deterministic_share']:>6.0%} {a['failed']:>6} {a['llm_requests']:>6} {a['tokens_total']:>10} "
            f"{a['avg_duration_s']:>7}"
        )
        for k in keys:
            totals[k] += a[k]
    if totals["runs"]:
        lines.append("-" * len(head))
        share = totals["deterministic"] / totals["runs"]
        avg = round(totals["duration_s"] / totals["runs"], 1)
        lines.append(
            f"{'ALL':<34} {totals['runs']:>5} {totals['model']:>6} {totals['deterministic']:>7} {share:>6.0%} "
            f"{totals['failed']:>6} {totals['llm_requests']:>6} {totals['tokens_total']:>10} {avg:>7}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="crewaimeat stats", description="Crew runs by path, model calls and tokens.")
    p.add_argument("--days", type=int, default=ROLLUP_DAYS)
    p.add_argument("--agent")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    summary = summarize(read(args.days, args.agent))
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    elif not summary:
        print(f"No runs recorded in the last {args.days} days under {stats_dir()}.")
    else:
        print(f"Runs of the last {args.days} days ({stats_dir()}):\n")
        print(_table(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
