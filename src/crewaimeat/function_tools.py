"""AI functions: a crew calls a named, versioned AI work unit on the node.

An AI function is a capability row on the node (source type `ai-function`, id `aifn:<owner>/<name>`) whose
body is a prompt, a workflow or an extension action, with an input and an output schema. It is called
with `aimeat_capabilities_invoke { id, input, version? }` (POST /v1/capabilities/<id>/invoke) and runs AS
THE CALLER: the agent's own key and daily cap first, then its owner's model settings. The answer is
`{ capability, result, duration_ms, source, mode, function: { version, model, cached, model_calls,
cost_usd, ... } }`, and `result` is always an object that matches the function's output schema.
(Contract agreed with the AI-functions session, 2026-12-12; aimeat-protocol, wish
wish-teko-lyfunktiot-nimetty-sopimus-kehotteen-ty-nkulun-tai-laaj.)

Two ways in, both here, neither in the liaison (the liaison has no task in any run, and every tool on
its list is paid on every one of its calls):

* the definition tool id `function:<id>`: ONE tool for ONE function the owner approved in the definition,
  so the owner sees which functions an agent can call. There is no "any function by id" tool.
* `crewaimeat.direct.function(...)`: an `on_task` for a crew whose whole job is one function call.

A call is made ONCE. A function is model work that the caller pays for, and a retry of a call whose
answer did not arrive could pay twice; the answer says so instead.

THREE ENDINGS, as with an attached MCP server, and the answer starts with which one:
  the function's answer (the result object as JSON),
  `THE FUNCTION SAID NO.` (it was asked and refused: wrong input, a missed output shape, a budget or a
  cap; correct the input or report it), or
  `NOT ALLOWED, NOTHING RAN.` (no permission, or no function of that id that this agent may call: the
  node does not tell the two apart on purpose).

The permissions are `work:request` and `ai:use` (`USE_SCOPES`, the one source for the proposer, which asks
for them for a `function:<id>` tool; the feature `ai_functions` is announced since 2026-12-12): a run makes model calls in the owner's name, and every model call on the node needs
`ai:use` (contract change of 2026-12-12; without it 403 SCOPE_DENIED, details.required "ai:use", and no
model is asked). One invoke takes one turn of the account's AI call limit (a cache hit none); over it the
node answers 429 RATE_LIMITED with details.retry_after_seconds, which is THE FUNCTION SAID NO.

A background run (aimeat_ai_job_start { function: {id, input, version?}, result_key }) exists too and is
not used here: a crew that waits for the result is the call above.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from crewaimeat.agent_scopes import SELECTOR_NEEDS

USE_SCOPES = SELECTOR_NEEDS["function"].scopes  # agent_scopes.SELECTOR_NEEDS, the one table

# `aifn:<owner>/<name>`. The owner is an account name; the name is the function's own slug. Anything else
# is refused when the definition is validated, before anything is built.
FUNCTION_ID_RE = re.compile(r"^aifn:[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[a-z0-9][a-z0-9_.-]{0,99}$")

FUNCTION_SAID_NO = "THE FUNCTION SAID NO."
NOT_ALLOWED = "NOT ALLOWED, NOTHING RAN."
NO_ANSWER = "NO ANSWER."

# The codes that mean nothing ran and a person has to act (the contract's list). 404 NOT_FOUND is one of
# them: a private function of another account and no such id answer alike, on purpose. Every other code
# is THE FUNCTION SAID NO with the code shown: INPUT_SHAPE, INPUT_TOO_LARGE, OUTPUT_SHAPE,
# VERSION_NOT_FOUND, and the AI call's own refusals (a budget, a cap, AI_ROLE_LACKS_CAPABILITY).
_NOT_ALLOWED_CODES = frozenset(
    {"UNAUTHORIZED", "AUTH_REQUIRED", "SCOPE_DENIED", "ACCESS_DENIED", "NOT_FOUND", "FUNCTION_CALLER_NOT_SUPPORTED"}
)
# Over MCP a failed tool's text reads "Invoke failed: <CODE>: <message>".
_INVOKE_FAILED = re.compile(r"^\s*Invoke failed:\s*([A-Z][A-Z0-9_]*)\s*:\s*(.*)$", re.S)


def _refusal(answer: Any) -> tuple[str, str] | None:
    """`(code, message)` when `answer` is the node's refusal, else None."""
    if isinstance(answer, dict) and answer.get("ok") is False:
        err = answer.get("error") if isinstance(answer.get("error"), dict) else {}
        message = str(err.get("message") or "").strip()
        details = err.get("details") if isinstance(err.get("details"), dict) else {}
        if details.get("retry_after_seconds") is not None:
            message = f"{message} (the node says to try again in {details['retry_after_seconds']} s)".strip()
        if details.get("required"):
            message = f"{message} (needs {details['required']})".strip()
        return str(err.get("code") or "REFUSED"), message
    if isinstance(answer, str):
        m = _INVOKE_FAILED.match(answer)
        if m:
            return m.group(1), m.group(2).strip()
    return None


def ending(code: str, message: str, fid: str) -> str:
    """The first words a crew reads for a refusal, then the node's own code and sentence."""
    said = f"The node's answer to the call of {fid} ({code}): {message or 'no reason given'}"
    if code in _NOT_ALLOWED_CODES:
        return (
            f"{NOT_ALLOWED} {said} Either this agent may not call AI functions (it needs work:request and ai:use) or there "
            "is no function of that id it may call; that is the owner's to change, so the same call is refused "
            "again. Say what you could not do; do not report the work as done."
        )
    return f"{FUNCTION_SAID_NO} {said} Correct the input from that reason, or report it; do not invent a result."


def invoke(agent_name: str, fid: str, payload: dict, version: str | None = None) -> tuple[dict | None, str]:
    """Call the function ONCE: `(result, "")` on success, `(None, what to say)` otherwise. A call that ran
    (answered, or refused by the function) is counted in the run's statistics."""
    from crewaimeat import run_stats
    from crewaimeat.aimeat_crew import _aimeat_call

    body: dict[str, Any] = {"id": fid, "input": payload}
    if version:
        body["version"] = version
    t0 = time.monotonic()
    answer = _aimeat_call(agent_name, "aimeat_capabilities_invoke", body, retries=1, return_error=True)
    if answer is None:
        return None, (
            f"{NO_ANSWER} The node did not answer the call of {fid}. It is not known whether it ran, so it is "
            "not called again (a function is paid model work); do not report it as done and do not assume it "
            "failed."
        )
    refused = _refusal(answer)
    if refused is not None:
        code, message = refused
        if code not in _NOT_ALLOWED_CODES:
            run_stats.note_function_call(int((time.monotonic() - t0) * 1000))
        return None, ending(code, message, fid)
    data = answer.get("data") if isinstance(answer, dict) and isinstance(answer.get("data"), dict) else answer
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, dict):
        return None, f"{FUNCTION_SAID_NO} The call of {fid} answered without a result object: {str(data)[:300]}"
    ms = data.get("duration_ms")
    run_stats.note_function_call(int(ms) if isinstance(ms, (int, float)) else int((time.monotonic() - t0) * 1000))
    return result, ""


def describe(agent_name: str, fid: str) -> tuple[str, dict | None]:
    """`(the function's own description, its input schema)`, read from the node once at build; ("", None)
    when the node cannot be asked. Never raises: the first call then says what is wrong."""
    try:
        from crewaimeat.aimeat_crew import _aimeat_call

        got = _aimeat_call(agent_name, "aimeat_capabilities_get", {"id": fid}, retries=1, quiet=True)
    except Exception:  # noqa: BLE001 — the build goes on; the call reports
        return "", None
    row = got.get("capability") if isinstance(got, dict) and isinstance(got.get("capability"), dict) else got
    if not isinstance(row, dict):
        return "", None
    # The row says what the function does in `summary` and `whenToUse`; it has no `description`. Read on
    # aimeat.io 2026-12-12: a description taken from `description` was empty for every function.
    definition = (row.get("function") or {}).get("definition") or {}
    schema = row.get("inputSchema") or definition.get("input")
    what = str(row.get("summary") or definition.get("summary") or row.get("description") or "").strip()
    when = str(row.get("whenToUse") or definition.get("situation") or "").strip()
    text = f"{what} Use it when: {when}" if what and when and when not in what else what or when
    return text, schema if isinstance(schema, dict) else None


def tool_name(fid: str) -> str:
    """`aifn:alice/rate-offer` -> `call_rate_offer`: the name a model reads."""
    name = fid.rsplit("/", 1)[-1]
    return "call_" + re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def make_function_tool(agent_name: str, fid: str) -> list:
    """The crew_def `function:<id>` tool: ONE function, called once per use, its answer as JSON."""
    from crewai.tools import tool

    what, schema = describe(agent_name, fid)
    shape = (
        f"Its input, as a JSON Schema: {json.dumps(schema, ensure_ascii=False)}"
        if schema
        else "Its input schema could not be read when this crew was built; a wrong input is refused with the reason."
    )

    def run_function(input_json: str = "{}") -> str:
        try:
            payload = json.loads(input_json) if isinstance(input_json, str) and input_json.strip() else {}
        except ValueError as exc:
            return f"{FUNCTION_SAID_NO} input_json is not valid JSON: {exc}"
        if not isinstance(payload, dict):
            return f"{FUNCTION_SAID_NO} input_json has to be ONE JSON object, the function's input."
        result, why = invoke(agent_name, fid, payload)
        return why if result is None else json.dumps(result, ensure_ascii=False)

    run_function.__doc__ = (
        f"Call the AI function {fid}{': ' + what if what else ''}. `input_json` is ONE JSON object, the "
        f"function's input. {shape} The answer is the function's result object as JSON, checked against its "
        f'output schema. An answer that starts with "{FUNCTION_SAID_NO}" means it was asked and refused: read '
        f'why, correct the input or report it. One that starts with "{NOT_ALLOWED}" means nothing ran and a '
        "person has to act: do not call again, and do not report the work as done."
    )
    return [tool(tool_name(fid))(run_function)]
