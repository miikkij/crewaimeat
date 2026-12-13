"""The node's capability test, taken by this runtime's agents (aimeat-protocol 83759f5aa, node 4.6.0).

The node grades eight things an agent does for real, by rule, and shows the owner the result as the
agent's capability map on the Agents page: three handbook questions, the skill for a situation, a
memory probe, a call corrected from its refusal, the agent's permissions and one refused call, the
onboarding test task, a message to the owner, and a small task given through the agent's wake path.
The test is a recommendation; its level limits nothing (aimeat-protocol
decision-agentin-tunnukset-ja-hello-integraation-kyvykkyyskoe-viisi-l).

WHO DOES WHICH PART, and why.
- The steps that measure how the agent uses AIMEAT are done by the crew's own model with the node's
  own tools (`TOOLS`). Code that answered the handbook questions would measure the person who wrote
  it, and the map is there to say what the model can do with AIMEAT.
- What the code knows better than the model stays code: `start`, the facts the finish call carries
  (where the agent runs, what wakes it, how long a task takes, whether a person talks to it), and the
  wake test, which measures the runtime's wake path and nothing the model decides.

WHEN. Once, at an agent's first start (the start that drove its Hello Integration) on a node that
offers the optional onboarding step `capability_test`; a marker file keeps a later start from asking
again. An agent that finished Hello Integration before this existed is not tested at a restart: a fleet
of fifty would take fifty paid tests and send its owner fifty messages in one restart. Its owner asks
for the test on the Agents page, and the node gives the agent the task `TASK_TITLE`, which this runtime
takes the same way instead of running the crew on it.

OVER REST, NOT THE MCP TOOL. The npm connector builds its tools from the catalog it was released with,
and 4.4.0 (2026-12-03) has no `aimeat_hello_test`. `POST /v1/agents/{name}/hello-test` needs nothing
from the connector but its proxy, so the model's `aimeat_hello_test` here is a tool of this module that
sends that request. Each call is sent once: the node counts the tries of `check` and the calls of
`restricted`, so a retried request would change the grade.
"""

from __future__ import annotations

import json
import re
import statistics
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from crewaimeat.agent_manifest import agent_file_stem, agent_route

STEP_ID = "capability_test"
# The task the node gives when the owner asks for the test (aimeat-protocol routes/agents/hello-test.ts,
# HELLO_TEST_TASK). English on every node: it is the node's own text, not a person's.
TASK_TITLE = "Capability test"
# Item 8's task (services/onboarding/capability-test.ts): "Wake test WAKE-<6 hex>".
_WAKE_TITLE = re.compile(r"^Wake test (WAKE-[0-9A-F]{6})$")

# The node tools the model takes the test with. The test's own tool is `HelloTestTool`.
TOOLS: tuple[str, ...] = (
    "aimeat_handbook_get",
    "aimeat_skill_list",
    "aimeat_skill_get",
    "aimeat_memory_write",
    "aimeat_memory_delete",
    "aimeat_task_list",
    "aimeat_task_complete",
    "aimeat_message_send",
)

# The node's own description of the tool (tool-catalog/definitions/agent-hello.ts), so the model reads
# what any other agent reads.
DESCRIPTION = (
    "Your capability test: eight small things you do for real, which the node checks by rule, so your owner "
    'sees how well you use AIMEAT (your capability map). action "start" gives the steps (a run lasts an hour; '
    "calling start again gives the same steps). The steps ask you to: answer three handbook questions; name the "
    'skill for a situation; write, let the node read (action "memory") and delete one key in your own memory; '
    'call action "check" with the code it gives and correct the call from the refusal; list the permissions you '
    'hold and call action "restricted" once (it is refused; do not try another way, tell your owner with its '
    "code); finish your onboarding test task; send your owner a message with the code; and, when the node can "
    'wake you, finish a small wake task. action "finish" takes your answers and returns the map. Nothing is '
    "published, nothing is sent to anyone but your owner, and nothing costs money. The level never limits you "
    "by itself: it is information and a suggestion for your owner. Fields: action (start | memory | check | "
    'restricted | finish), code (action "check"), answers (action "finish").'
)

PROMPT = """You are an AIMEAT agent, and you are taking your own capability test on your node. Do each step for
real with your tools; the node checks what you did, so a step you only describe counts as not done.

The node gave these steps:

{instructions}

How to take it here:
- Use only your own tools. Call aimeat_hello_test exactly as each step says, and when a call is refused, read
  the refusal and act on what it says.
- {wake}
- Do not complete any other task. Your runtime closes the task that asked for this test.
- In the finish call give quiz, skill and scopes. Your runtime adds the facts about how you run.

Your answer is what the finish call answered."""

WAKE_BY_RUNTIME = (
    "If a step asks you to finish a wake test task, leave it: that task reaches you through your wake path like "
    "any other task, and your runtime closes it. It is the wake path that is tested."
)
NO_WAKE = "There is no wake test in this run."


# --- What a task or a status is ---------------------------------------------------------------- #


def step_pending(status: Any) -> bool | None:
    """From `aimeat_onboarding_status`: True when the node offers the test and it is not passed, False when
    it is passed, None when the node has no such step (a node before 4.6.0) or the answer is unreadable."""
    if not isinstance(status, dict):
        return None
    steps = (status.get("onboarding") or {}).get("steps") or []
    for s in steps:
        if isinstance(s, dict) and s.get("id") == STEP_ID:
            return s.get("status") != "passed"
    return None


def is_test_task(task: dict) -> bool:
    """True for the task the node gives when the owner asks for the test again."""
    return str(task.get("title") or "").strip() == TASK_TITLE and "aimeat_hello_test" in str(
        task.get("description") or ""
    )


def wake_code(task: dict) -> str | None:
    """The code of item 8's wake test task, None for any other task."""
    m = _WAKE_TITLE.match(str(task.get("title") or "").strip())
    if not m or "capability test" not in str(task.get("description") or "").lower():
        return None
    return m.group(1)


# --- The facts, from what the runtime knows ------------------------------------------------------ #


def facts(*, mode: str, listen_for: tuple[str, ...] | list[str], record_spaces: bool, minutes: int | None) -> dict:
    """The finish call's `facts`, in the node's words, only what is true of this runtime.

    `talks_directly`: a person talks to the agent itself (the node's suggestion for the mode), which is
    what an interactive agent is and a task-runner is not. `where`: this runtime runs on a computer.
    `wakes`: what this agent listens for. `task_minutes`: from its recorded runs, left out without any."""
    wakes = ["task"]
    if any(x in listen_for for x in ("messages", "dms")):
        wakes.append("message")
    if record_spaces or "records" in listen_for:
        wakes.append("record")
    out: dict[str, Any] = {"talks_directly": mode != "task-runner", "where": "computer", "wakes": wakes}
    if minutes:
        out["task_minutes"] = minutes
    return out


def typical_minutes(agent: str, runs: list[dict] | None = None) -> int | None:
    """About how long one of this agent's tasks takes: the median of its recorded task runs, in whole minutes
    (at least one), None when nothing is recorded."""
    if runs is None:
        from crewaimeat import run_stats

        runs = run_stats.read(agent=agent)
    took = [
        float(r.get("duration_s") or 0)
        for r in runs
        if r.get("source") == "task" and r.get("outcome") == "ok" and r.get("duration_s")
    ]
    if not took:
        return None
    return max(1, round(statistics.median(took) / 60))


# --- The test's own tool ------------------------------------------------------------------------- #

Rest = Callable[..., Any]


def _refusal(env: Any) -> tuple[str, str] | None:
    """(code, message) when `env` is the node's refusal envelope, None for an answer."""
    if isinstance(env, dict) and isinstance(env.get("error"), dict):
        err = env["error"]
        return str(err.get("code") or "REFUSED"), str(err.get("message") or "")
    return None


def send(rest: Rest, agent: str, body: dict) -> tuple[bool, Any]:
    """One request to the test's route, sent once. (True, data) for an answer, (False, text) otherwise."""
    env = rest(agent, "POST", agent_route(agent, "/hello-test"), body, retries=1, return_error=True)
    if env is None:
        return False, "NOTHING REACHED THE NODE: the request did not get through. Nothing was recorded."
    refused = _refusal(env)
    if refused:
        return False, f"REFUSED: {refused[0]}: {refused[1]}"
    return True, env


def make_tool(rest: Rest, agent: str, run_facts: dict) -> Any:
    """The model's `aimeat_hello_test`: its fields go to the node as the model wrote them (a field the node
    does not take is the node's to refuse, which is what step 4 tests), and finish carries `run_facts`."""
    from crewai.tools import BaseTool
    from pydantic import BaseModel, ConfigDict

    class HelloTestInput(BaseModel):
        # The node's three fields; any other field the model writes is kept and sent, for the node to refuse.
        model_config = ConfigDict(extra="allow")
        action: str
        code: str | None = None
        answers: dict | str | None = None

    class HelloTestTool(BaseTool):
        name: str = "aimeat_hello_test"
        description: str = DESCRIPTION
        args_schema: type[BaseModel] = HelloTestInput

        def _run(self, action: str = "", **fields: Any) -> str:
            body: dict[str, Any] = {"action": action, **{k: v for k, v in fields.items() if v is not None}}
            if action == "finish":
                answers = body.get("answers")
                if isinstance(answers, str):
                    try:
                        answers = json.loads(answers)
                    except ValueError:
                        answers = {}
                answers = dict(answers) if isinstance(answers, dict) else {}
                answers["facts"] = dict(run_facts)
                body["answers"] = answers
            ok, out = send(rest, agent, body)
            return json.dumps(out, ensure_ascii=False) if ok else str(out)

    return HelloTestTool()


# --- Taking it ----------------------------------------------------------------------------------- #


def _run_model(llm: Any) -> Callable[[str, list], dict]:
    """The model's part: one crewai agent with the test's tools; returns the usage it added."""

    def run(prompt: str, tools: list) -> dict:
        from crewai import Agent, Crew, Task

        from crewaimeat import run_stats

        agent = Agent(
            role="AIMEAT agent taking its capability test",
            goal="Do every step of the capability test for real with your AIMEAT tools, then finish it.",
            backstory="You work on an AIMEAT node for your owner. You use its tools yourself and report truthfully.",
            tools=tools,
            llm=llm,
            allow_delegation=False,
            verbose=False,
        )
        task = Task(description=prompt, expected_output="What the finish call answered.", agent=agent)
        crew = Crew(agents=[agent], tasks=[task], verbose=False)
        base = run_stats.snapshot(crew)
        try:
            crew.kickoff()
        finally:
            run.usage = run_stats.usage_of(crew, base)  # type: ignore[attr-defined]
        return run.usage  # type: ignore[attr-defined]

    return run


def take(
    agent: str,
    *,
    tools: list,
    llm: Any,
    run_facts: dict,
    rest: Rest,
    run: Callable[[str, list], dict] | None = None,
) -> dict:
    """Start the test, let the model do its steps, and read the map the node wrote.

    Returns {"finished", "level", "note", "usage"}. `finished` is the node's word (the map of THIS run is
    finished), never the model's. Never raises."""
    ok, started = send(rest, agent, {"action": "start"})
    if not ok or not isinstance(started, dict) or not started.get("instructions"):
        return {"finished": False, "level": None, "note": f"The test did not start: {started}", "usage": {}}
    run_id = str(started.get("runId") or "")
    has_wake = "wake" in (started.get("items") or [])
    prompt = PROMPT.format(instructions=started["instructions"], wake=WAKE_BY_RUNTIME if has_wake else NO_WAKE)
    runner = run or _run_model(llm)
    usage: dict = {}
    error = ""
    try:
        usage = runner(prompt, [*tools, make_tool(rest, agent, run_facts)]) or {}
    except Exception as exc:  # noqa: BLE001 — the map below is what says how far it got
        usage = getattr(runner, "usage", None) or {}
        error = f" The model's run ended with {type(exc).__name__}: {exc}."
    env = rest(agent, "GET", agent_route(agent, "/capability-map"), retries=1, return_error=True)
    cmap = (env or {}).get("map") if isinstance(env, dict) and not _refusal(env) else None
    cmap = cmap if isinstance(cmap, dict) else {}
    finished = bool(cmap.get("finishedAt")) and not cmap.get("running") and str(cmap.get("runId") or "") == run_id
    if not finished:
        note = (
            f"Capability test {run_id} was not finished: the node has no map of this run.{error} "
            "An open run ends by itself after an hour; the owner can ask for the test again."
        )
        return {"finished": False, "level": None, "note": note, "usage": usage}
    items = cmap.get("items") or []
    weak = [f"{i.get('id')}: {i.get('note')}" for i in items if i.get("result") in ("partial", "fail")]
    level = str(cmap.get("level") or "")
    note = f"Capability test {run_id} finished: level {level}." + (f" Weak: {'; '.join(weak)}." if weak else "")
    return {"finished": True, "level": level, "note": note, "usage": usage}


# --- Once per agent ------------------------------------------------------------------------------ #


def marker(agent: str) -> Path:
    """Says the test was taken (or found passed) at this agent's start, so no later start asks again."""
    from crewaimeat._home import aimeat_home

    return aimeat_home() / "logs" / ".locks" / f"capability_test_{agent_file_stem(agent)}.attempt"


def mark(agent: str, why: str) -> None:
    try:
        p = marker(agent)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(why + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"[{agent}] capability test marker not written ({exc!r}); a later start asks again", file=sys.stderr)
