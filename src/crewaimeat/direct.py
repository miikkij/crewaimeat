"""EXECUTE in code for a crew whose whole job is ONE call of ONE deterministic tool.

Eleven crews were a model wrapped around one tool: the agent read a sentence, worked out a date and an
edition (or a window in hours, or nothing at all), and called the tool EXACTLY ONCE. The tool did all
the work, including the writing, which is a direct model call inside it. The crew run around it was an
argument parser that costs a ReAct loop, can stall on a slow model, and can get the date wrong (the
front page of 2026-09-04). CLAUDE.md, "THE MODEL WRITES AND JUDGES", rules (2) and (3).

This module answers such a task in code through `CrewSpec.on_task`, which goes through the same publish
and completion callbacks as a model run (`aimeat_crew._build`), so the deliverable key, the todos and
the verify gate are unchanged.

Two promises:

* **The tool is the one the agent would have called.** The handler builds the crew's own tool list and
  calls that tool object, so its answer is the same text the agent was told to report.
* **No request gets worse.** Parameters come from the task's SCOPE first (a workflow step carries
  `var.date` and `var.edition`), then from the text by the rule the crew's prompt gave the model. When
  the text holds something that rule cannot settle (a day with no year, a weekday, a month's name, two
  different dates), the handler answers None and the crew runs with the model exactly as before.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import date, timedelta
from typing import Any

OnTask = Callable[[dict], "str | None"]

_ISO = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_FI_DATE = re.compile(r"(?<![\d.])(\d{1,2})\.(\d{1,2})\.(\d{4})(?!\d)")
# A day and a month without a year ("3.12.", "3.12"), which the rule cannot place in a year.
_DAY_MONTH = re.compile(r"(?<![\d.])\d{1,2}\.\s?\d{1,2}\.?(?![\d.])")
_MONTH_NAME = re.compile(
    r"\b(?:tammi|helmi|maalis|huhti|touko|kesä|heinä|elo|syys|loka|marras|joulu)kuu\w*"
    r"|\b(?:january|february|march|april|june|july|august|september|october|november|december)\b",
    re.IGNORECASE,
)
_YESTERDAY = re.compile(r"\b(?:eilen|eilinen|eilisen|yesterday)\b", re.IGNORECASE)
_TOMORROW = re.compile(r"\b(?:huomenna|huominen|huomisen|tomorrow)\b", re.IGNORECASE)
# Relative days the rule does not name: the model handled these, so it still does.
_OTHER_RELATIVE = re.compile(
    r"\b(?:toissa\w*|ylihuomenna|viime\s+viik\w*|ensi\s+viik\w*|last\s+week|next\s+week"
    r"|maanantai\w*|tiistai\w*|keskiviikko\w*|torstai\w*|perjantai\w*|lauantai\w*|sunnuntai\w*"
    r"|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    re.IGNORECASE,
)
# The crews' own rule: "'evening' if the request mentions ilta/evening, else 'morning'".
_EVENING = re.compile(r"ilta|evening", re.IGNORECASE)
_EDITIONS = ("morning", "evening")


def task_text(task: dict | None) -> str:
    """The text the crew's agent was given as the request (the scaffold's `raw_prompt`)."""
    task = task or {}
    return str(task.get("description") or task.get("title") or "")


def _scope(task: dict | None) -> dict[str, str]:
    from crewaimeat.task_scope import entries

    return entries(task)


def _valid_iso(y: int, m: int, d: int) -> str | None:
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def date_from_text(text: str, today: str) -> str | None:
    """The target date by the crews' rule: the date in the request, else today. None when the text
    holds a date expression the rule cannot settle, so the caller hands the task to the model."""
    found: set[str] = set()
    for y, m, d in _ISO.findall(text):
        iso = _valid_iso(int(y), int(m), int(d))
        if iso is None:
            return None
        found.add(iso)
    for d, m, y in _FI_DATE.findall(text):
        iso = _valid_iso(int(y), int(m), int(d))
        if iso is None:
            return None
        found.add(iso)
    if len(found) > 1:
        return None
    if found:
        return found.pop()
    if _DAY_MONTH.search(text) or _MONTH_NAME.search(text) or _OTHER_RELATIVE.search(text):
        return None
    back, ahead = bool(_YESTERDAY.search(text)), bool(_TOMORROW.search(text))
    if back and ahead:
        return None
    base = date.fromisoformat(today)
    if back:
        return (base - timedelta(days=1)).isoformat()
    if ahead:
        return (base + timedelta(days=1)).isoformat()
    return today


def edition_args(task: dict | None, today: str) -> dict[str, str] | None:
    """`{"date", "edition"}` for a Sanomat step, or None when the model should decide.

    The scope wins: a workflow run's `var.date` and `var.edition` are what the run is about. A value the
    engine did not fill in (`<run-date>`) or one that is not a date / an edition is not taken, and the
    text decides instead."""
    scope = _scope(task)
    text = task_text(task)
    wanted = scope.get("var.date")
    day = wanted if wanted and _ISO.fullmatch(wanted) and _valid_iso(*map(int, wanted.split("-"))) else None
    if day is None:
        day = date_from_text(text, today)
        if day is None:
            return None
    edition = (scope.get("var.edition") or "").strip().lower()
    if edition not in _EDITIONS:
        edition = "evening" if _EVENING.search(text) else "morning"
    return {"date": day, "edition": edition}


_HOURS = re.compile(r"(?<!\d)(\d{1,4})\s*(?:h\b|hours?\b|tuntia\b|tunnin\b|tunti\b|t\b)", re.IGNORECASE)
_TODAY_WINDOW = re.compile(r"\b(?:today|tänään|24\s*h)\b", re.IGNORECASE)
_WEEK_WINDOW = re.compile(r"\b(?:week|viikko\w*|viikon)\b", re.IGNORECASE)
_DIGITS = re.compile(r"\d+")


def window_hours(task: dict | None, default: int = 48) -> dict[str, int] | None:
    """some-listener's rule: default 48; 24 for today/24h; 168 for a week; an explicit `<n>h` as
    written. Any other number in the text is the model's to read."""
    text = task_text(task)
    explicit = _HOURS.findall(text)
    if len(set(explicit)) > 1:
        return None
    rest = _HOURS.sub(" ", text)
    if _DIGITS.search(rest):
        return None
    if explicit:
        return {"hours": int(explicit[0])}
    if _WEEK_WINDOW.search(text):
        return {"hours": 168}
    if _TODAY_WINDOW.search(text):
        return {"hours": 24}
    return {"hours": default}


_LIMIT = re.compile(
    r"(?:\b(?:limit|max|enintään|korkeintaan)\s*[=:]?\s*(\d{1,3}))"
    r"|(?:(?<!\d)(\d{1,3})\s*(?:drafts?|luonno\w*|opportunit\w*|mahdollisuu\w*|vastau\w*|replies)\b)",
    re.IGNORECASE,
)


def draft_limit(task: dict | None, default: int = 5) -> dict[str, int] | None:
    """some-analyst's rule: a limit the request names, else 5. Any other number is the model's."""
    text = task_text(task)
    named = [int(a or b) for a, b in _LIMIT.findall(text)]
    if len(set(named)) > 1:
        return None
    if _DIGITS.search(_LIMIT.sub(" ", text)):
        return None
    return {"limit": named[0] if named else default}


def no_args(_task: dict | None) -> dict:
    """The tool takes nothing the request could change (`process_*()`)."""
    return {}


def call_tool(tool: Any, **kwargs: Any) -> str:
    """Run a crewai tool the way its agent would, and return its answer as text."""
    fn = getattr(tool, "func", None)
    result = fn(**kwargs) if callable(fn) else tool.run(**kwargs)
    return str(result)


def find_tool(tools: Iterable[Any], name: str) -> Any:
    for t in tools:
        if getattr(t, "name", None) == name:
            return t
    raise LookupError(f"no tool named {name!r} in the crew's own tool list")


_CALL_ARG = re.compile(r"\s*([A-Za-z_]\w*)\s*=\s*(\"[^\"]*\"|'[^']*'|-?\d+(?:\.\d+)?|true|false|True|False)\s*")


def _literal(v: str) -> Any:
    if v[0] in "\"'":
        return v[1:-1]
    if v in ("true", "True", "false", "False"):
        return v.lower() == "true"
    return float(v) if "." in v else int(v)


def called_args(text: str, tool_name: str) -> dict[str, Any] | None:
    """The arguments of a call of `tool_name` written in the request (`scan_hn(hours=48)`), when there
    is exactly one such call (written once or repeated word for word) and every argument is a literal
    (a number, a quoted string, true or false). None otherwise: no call, two different calls, a name
    given twice, or anything that is not a literal."""
    calls = {c.strip() for c in re.findall(rf"(?<![\w.]){re.escape(tool_name)}\s*\(([^()]*)\)", text)}
    if len(calls) != 1:
        return None
    inner = calls.pop()
    out: dict[str, Any] = {}
    for part in inner.split(",") if inner else []:
        m = _CALL_ARG.fullmatch(part)
        if not m or m.group(1) in out:
            return None
        out[m.group(1)] = _literal(m.group(2))
    return out


def _takes(tool: Any, kwargs: dict) -> bool:
    """Whether the tool declares every one of these parameters (a crewai tool's args_schema). A tool
    that declares none here is not trusted with a written call."""
    fields = getattr(getattr(tool, "args_schema", None), "model_fields", None)
    return isinstance(fields, dict) and set(kwargs) <= set(fields)


def one_tool(make_tools: Callable[[], Iterable[Any]], tool_name: str, args: Callable[[dict], dict | None]) -> OnTask:
    """An `on_task` that calls the crew's own `tool_name` once with `args(task)`, or answers None (the
    model decides) when the request cannot be settled. A tool that raises fails the task, as it did
    when the agent called it.

    A CALL OF THE TOOL WRITTEN IN THE REQUEST IS THE REQUEST'S OWN ANSWER (2026-12-14). Where `args`
    gives up, a request that spells the call (`Call scan_hn(hours=48) ONCE ...`) is taken at its word
    when the call is the only one, its arguments are literals and the tool declares every one of them.
    The scheduled requests of some-listener and some-analyst both went to the model on 2026-12-13: the
    rule left "48" (written as hours=48, not "48 h") and "fit>=3" (the tool's own filter, described)
    unread. A request the rule already settles is read exactly as before."""

    def on_task(task: dict) -> str | None:
        kwargs = args(task)
        if kwargs is not None:
            return call_tool(find_tool(make_tools(), tool_name), **kwargs)
        written = called_args(task_text(task), tool_name)
        if written is None:
            return None
        tool = find_tool(make_tools(), tool_name)
        if not _takes(tool, written):
            return None
        return call_tool(tool, **written)

    return on_task


def edition_tool(make_tools: Callable[[], Iterable[Any]], tool_name: str) -> OnTask:
    """`one_tool` for the Sanomat steps: (date, edition) from the scope, else from the text."""

    def args(task: dict) -> dict | None:
        from crewaimeat.aimeat_crew import today_local

        return edition_args(task, today_local())

    return one_tool(make_tools, tool_name, args)


def function(agent_name: str, fid: str, args: Callable[[dict], dict | None]) -> OnTask:
    """An `on_task` for a crew whose whole job is one call of a node AI function (`aifn:<owner>/<name>`):
    `args(task)` gives the function's input, or None to let the model decide as before. The deliverable
    is the result object as JSON. A refusal FAILS the task with the node's own reason: in code there is
    no model to read it, and a run that did nothing must not complete."""

    def on_task(task: dict) -> str | None:
        import json

        from crewaimeat.function_tools import invoke

        payload = args(task)
        if payload is None:
            return None
        result, why = invoke(agent_name, fid, payload)
        if result is None:
            raise RuntimeError(why)
        return json.dumps(result, ensure_ascii=False, indent=2)

    return on_task


def with_adopt(agent_name: str, contract: dict, then: OnTask) -> OnTask:
    """An adopt-contract task (the "Adopt contract" chip) is one deterministic call too; any other task
    goes to `then`."""

    def on_task(task: dict) -> str | None:
        from crewaimeat.contract_adopt import adopt_contract, is_adopt_task, task_scope

        if is_adopt_task(task):
            scope = task_scope(task)
            organism_id, ws = scope.get("organism_id") or "", scope.get("ws") or ""
            if not organism_id or not ws:
                return None  # the model path reports what is missing, as before
            return adopt_contract(agent_name, contract, organism_id, ws)
        return then(task)

    return on_task
