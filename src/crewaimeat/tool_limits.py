"""How many times one run may call a tool: a definition's `tool_limits`.

    "tool_limits": {"web": 5, "connections": 3}

WHY. How often an agent calls a tool was a sentence in its prompt ("at most six searches"), and a sentence
does not hold a model: on 2026-10-12 an agent told to run its searches ran them to its iteration limit, about
a hundred in an hour, and the shared search engine was blocked by its sources for every crew on the machine.
Some calls are also billed each (X replies), and nothing in the runtime counted them. Jouni approved the
field on 2026-12-22 (spec doc-mxjmoayizfx0, section 12).

WHAT IS COUNTED. The key is a tool id exactly as the definition's agents name it, a selector included
(`mcp:orders`). One counter per id covers the WHOLE RUN: every agent that has the tool and every tool the id
builds (`connections` builds two). A call is counted before it is made, so a failed one counts, and calls made
at the same time cannot go past the number. crewai's own `max_usage_count` belongs to one tool object, so two
agents would each have had the full number.

AT THE LIMIT the tool does not run and the model is told so and to finish with what it has. The run goes on
and is not failed for it (Jouni's decision): a run that had to leave something behind has `required_outcome`.

THE PERSON IS TOLD, in code and not by the model:
- under the published result and under a message's reply, every time (`Limits.under`); the task's own closing
  words carry it too, and are the only place for it when the result is JSON, which a program reads;
- in the owner's notifications the first time for a definition, never by email (WHO SENDS IT, below);
- in the run's statistics line, `tool_limits: {"web": {"limit": 5, "used": 5, "refused": 3}}`.
A run that used its number exactly and was refused nothing says nothing: nothing was left undone.

WHO SENDS THE NOTIFICATION: ONE SIDE, NEVER BOTH (agreed with aimeat-protocol 2026-12-22, its 3dc0d6c233).
- The node, when its `GET /v1/agents/<name>/crew` lists `tool_limit_notice` in `node_features`. The run then
  carries `tool_limits_notice: {"by": "node", "revision": 7}` beside `tool_limits` in its statistics, the
  runtime sends nothing, and the agent needs no permission for it. The node tells the owner once for each
  published revision, and only about the live one, so the number is that of the document the run was built
  from (`json_agent.Definition.build`). Every run of the revision may carry the field.
- The runtime (`Limits.tell_owner`), in every other case: an older node, a read that failed or was refused, a
  definition without a revision. Once for a definition, and it needs the agent's `notifications:send`;
  without it the note under the result is what the person has.
- Nobody, when the runtime has already told the owner about this definition.
`Limits.left_to_node` decides it, before the statistics line is written.

THE NOTE IS NOT IN THE MODEL'S ANSWER. It is added to the text that is published, never to the task's output,
because `required_outcome` reads that output: its `none_when` is an exact line and its `write_answer` a list.

NO DEFAULT. A limit is the owner's number; a definition without the field runs as before.
"""

from __future__ import annotations

import functools
import json
import re
import sys
import threading
from collections.abc import Callable, Iterable
from typing import Any

NOTICE_KIND = "tool_limit_notice"  # crewaimeat.published: the definition the owner was last told about
NODE_FEATURE = "tool_limit_notice"  # in the node's `node_features`: the node sends the notification


def tool_ids(doc: Any) -> set[str]:
    """Every tool id the definition's agents name."""
    agents = doc.get("agents") if isinstance(doc, dict) else None
    named: set[str] = set()
    for a in agents if isinstance(agents, list) else []:
        tools = a.get("tools") if isinstance(a, dict) else None
        named.update(t for t in (tools if isinstance(tools, list) else []) if isinstance(t, str))
    return named


def validation_errors(doc: dict) -> list[str]:
    """What is wrong with the definition's `tool_limits`, as crew_def's validator says it. [] for none."""
    value = doc.get("tool_limits")
    if value is None:
        return []
    if not isinstance(value, dict) or not value:
        return ['tool_limits: must be an object of tool id and number of calls, e.g. {"web": 5}']
    used = tool_ids(doc)
    errors = []
    for tool_id, limit in value.items():
        if tool_id not in used:
            errors.append(f"tool_limits: no agent has the tool {tool_id!r} (tools in use: {sorted(used) or 'none'})")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            errors.append(f"tool_limits.{tool_id}: must be a whole number above 0")
    return errors


class Limits:
    """One run's counters. Built with the crew, so every run starts from zero."""

    def __init__(self, limits: dict[str, int], definition: Any = None) -> None:
        self.limits = dict(limits)
        self._definition = definition  # what the first notification is remembered by
        self._used = dict.fromkeys(self.limits, 0)
        self._refused = dict.fromkeys(self.limits, 0)
        self._lock = threading.Lock()
        self._finnish: bool | None = None  # the language of the result the note went under
        self.revision: int | None = None  # the node's number for the definition, set by json_agent
        self._node_tells = False  # the notification of this run is the node's to send (left_to_node)

    # ---- the count ----------------------------------------------------------------------------------

    def claim(self, ids: Iterable[str]) -> str | None:
        """Take one call from each id's number, or the refusal the model reads when one of them is used up."""
        ids = list(ids)
        with self._lock:
            full = [i for i in ids if self._used[i] >= self.limits[i]]
            for i in full:
                self._refused[i] += 1
            if not full:
                for i in ids:
                    self._used[i] += 1
                return None
        limit = self.limits[full[0]]
        return (
            f"LIMIT REACHED, NOTHING RAN. This run may call `{full[0]}` {limit} time(s) and has done so; the "
            "agent's owner set the number. Do not call it again. Finish the task with what you already have, in "
            "the form the task asks for, and state nothing you could not look up as if you had."
        )

    def hold(self, tools: list, built: list[tuple[str, Any]]) -> list:
        """`tools` with every limited one held to its number.

        `built` is each tool with the id that built it, before duplicates were dropped: a tool two ids bring
        (`workspace` and `workspace_write` both carry the workspace reads) counts for each limited one."""
        out = []
        for t in tools:
            name = getattr(t, "name", None)
            ids = list(dict.fromkeys(i for i, b in built if i in self.limits and getattr(b, "name", None) == name))
            out.append(self._held(t, ids) if ids else t)
        return out

    def _held(self, tool: Any, ids: list[str]) -> Any:
        """A COPY of the tool whose work is behind the counter. A copy, because a factory may hand every
        run the same object (`article_fetch` does), and a counter left on it would outlive this run."""
        from crewai.tools.base_tool import Tool

        held = tool.model_copy()
        # crewai runs a `Tool` (made with @tool) through its `func` and any other tool through `_run`, on
        # each of its roads: BaseTool.run, and the structured copy it makes for a model without tool calls.
        attr = "func" if isinstance(held, Tool) else "_run"
        inner: Callable[..., Any] = getattr(held, attr)

        @functools.wraps(inner)
        def counted(*args: Any, **kwargs: Any) -> Any:
            refusal = self.claim(ids)
            return refusal if refusal else inner(*args, **kwargs)

        held.__dict__[attr] = counted
        return held

    # ---- what is said about it ----------------------------------------------------------------------

    def reached(self) -> dict[str, dict[str, int]]:
        """The ids that had a call refused, as the run's statistics line carries them. {} for none."""
        with self._lock:
            return {
                i: {"limit": self.limits[i], "used": self._used[i], "refused": self._refused[i]}
                for i in self.limits
                if self._refused[i]
            }

    def note(self, finnish: bool | None = None) -> str:
        """What the person reads, or "" when no call was refused."""
        fi = self._speaks_finnish() if finnish is None else finnish
        parts = []
        for tool_id, n in self.reached().items():
            used, refused = n["used"], n["refused"]
            if fi:
                parts.append(
                    f"Työkalun {tool_id} käyttöraja tuli täyteen: {used} {'kutsu' if used == 1 else 'kutsua'} "
                    f"tehtiin, {refused} jäi tekemättä."
                )
            else:
                parts.append(
                    f"The limit for the tool {tool_id} was reached: {used} {'call was' if used == 1 else 'calls were'} "
                    f"made, {refused} {'was' if refused == 1 else 'were'} not."
                )
        if not parts:
            return ""
        parts.append(
            "Tulos voi olla siksi vajaa. Rajaa voi muuttaa agentin Crew-välilehdellä."
            if fi
            else "The result may be incomplete because of it. The limit can be changed on the agent's Crew tab."
        )
        return " ".join(parts)

    def under(self, text: str) -> str:
        """The result with the note under it; unchanged when no call was refused, or when it is JSON."""
        if not text.strip():
            return text
        self._finnish = _reads_finnish(text)
        note = self.note()
        if not note or _is_json(text):
            return text
        return f"{text.rstrip()}\n\n---\n{note}"

    def _speaks_finnish(self) -> bool:
        if self._finnish is not None:
            return self._finnish
        caps = self._definition.get("capabilities") if isinstance(self._definition, dict) else None
        languages = caps.get("languages") if isinstance(caps, dict) else None
        return isinstance(languages, list) and languages[:1] == ["fi"]

    def left_to_node(self, agent_name: str) -> dict[str, Any] | None:
        """The run's `tool_limits_notice` when the node sends the owner's notification, else None, and then
        it is `tell_owner`'s. Reads the node only when a call was refused. Never raises. Called after the
        close, as `tell_owner` is, and before the statistics line is written, which carries the answer."""
        if not self.reached():
            return None
        try:
            from crewaimeat import published
            from crewaimeat.agent_manifest import agent_route
            from crewaimeat.aimeat_crew import _aimeat_rest

            if self.revision is None or published.unchanged(agent_name, NOTICE_KIND, self._definition):
                return None  # no number the node could match, or the owner has been told already
            crew = _aimeat_rest(agent_name, "GET", agent_route(agent_name, "/crew"), retries=1)
            features = crew.get("node_features") if isinstance(crew, dict) else None
            self._node_tells = isinstance(features, list) and NODE_FEATURE in features
        except Exception as exc:  # noqa: BLE001 — not known to be the node's, so the runtime tells
            print(f"[{agent_name}] could not ask who sends the tool-limit notice: {exc!r}", file=sys.stderr)
        return {"by": "node", "revision": self.revision} if self._node_tells else None

    def tell_owner(self, agent_name: str) -> str | None:
        """The runtime's own notification, the first time a definition's limit is met. Returns the outcome,
        None when there was nothing to say or the node says it. Never raises. Called after the run is
        closed, because a refused call (no `notifications:send`) is one the task's completion would
        otherwise fail the task for."""
        if self._node_tells or not self.reached():
            return None
        try:
            from crewaimeat import published
            from crewaimeat.agent_manifest import agent_local_name
            from crewaimeat.notify_tool import notify_owner

            with _NOTICE_LOCK:
                if published.unchanged(agent_name, NOTICE_KIND, self._definition):
                    return None
                name = agent_local_name(agent_name)
                fi = self._speaks_finnish()
                title = f"{name}: työkalun käyttöraja tuli täyteen" if fi else f"{name}: a tool limit was reached"
                more = (
                    "Ilmoitus tulee kerran tätä määritystä kohden; sama tieto on jokaisen tuloksen alla."
                    if fi
                    else "This is sent once for this definition; the same words are under every result."
                )
                outcome, _ = notify_owner(agent_name, title, f"{self.note()} {more}", email=False)
                if outcome not in ("refused", "no_answer", "invalid"):
                    published.remember(agent_name, NOTICE_KIND, self._definition)
            print(f"[{agent_name}] tool limit reached {self.reached()}; owner notice: {outcome}", file=sys.stderr)
            return outcome
        except Exception as exc:  # noqa: BLE001 — the run is over and its result says it already
            print(f"[{agent_name}] the owner was not notified of the tool limit: {exc!r}", file=sys.stderr)
            return "failed"


_NOTICE_LOCK = threading.Lock()  # two runs of one agent at once: one notification

_WORD = re.compile(r"[^\W\d_]+")
_FI = frozenset(
    ["ja", "on", "ei", "että", "oli", "ovat", "tai", "myös", "mutta", "kun", "sen", "joka", "mukaan", "se", "ole"]
)
_EN = frozenset(["the", "and", "of", "to", "is", "in", "was", "are", "that", "for", "with", "not", "it", "as"])


def _reads_finnish(text: str) -> bool | None:
    """Whether the text is Finnish, by its commonest words; None when it has none of either language's."""
    words = [w.lower() for w in _WORD.findall(text[:20000])]
    fi, en = sum(w in _FI for w in words), sum(w in _EN for w in words)
    return None if not fi and not en else fi > en


def _is_json(text: str) -> bool:
    """A result a program reads: one JSON object or list, with or without a code fence around it."""
    body = re.sub(r"^```\w*\s*|\s*```$", "", text.strip())
    if body[:1] not in ("{", "["):
        return False
    try:
        json.loads(body)
    except ValueError:
        return False
    return True
