---
name: aimeat-agent-modes
description: The four AIMEAT agent modes (interactive / task-runner / autonomous / coordinator), what each one authorises, and why a task sits in `queued` until someone starts it. Use when an agent cannot complete its own task, when choosing a mode at registration, or when deciding whether work should run without a human in the loop.
license: MIT
metadata:
  version: "1.3.0"
---

# AIMEAT agent modes — what each one is allowed to do on its own

An agent's **mode** is not a label. It is the node's record of **how much the owner has
pre-authorised**, and it decides one thing above all: whether a task the agent is given starts
running by itself, or waits for a person.

Get this wrong and you meet the symptom that sends people bug-hunting: a task stuck in `queued`
that the agent cannot complete, with no MCP tool to start it.

## The four modes

| mode | who drives | tasks auto-start? |
|---|---|---|
| `interactive` | a person, in conversation | **no** — owner must start each one |
| `task-runner` | its own daemon | **yes** |
| `autonomous` | itself, broadly | no |
| `coordinator` | it, across other agents | no |

## The gate, and why it exists

Only `task-runner` auto-activates:

```
autoActivated = (status === 'queued') && (agent.mode === 'task-runner')
```

Everything else follows `queued → (owner starts it) → active → done`.

**This is a safety boundary, not an oversight.** The two categories exist for opposite reasons:

**`interactive` requires human confirmation ON PURPOSE.** An interactive agent is an open-ended
model in a conversation. It can be talked into things, prompt-injected, or simply wrong in a
creative way. Nothing it does should reach the world unless a person looked at it and said yes.
The `queued` gate IS that confirmation. Removing it would mean an off-the-rails model gets to act
on its own conclusions — which is exactly what the gate is there to prevent.

**`task-runner` may act automatically BECAUSE it is narrow.** A task-runner answers one specific
kind of request in one specific shape. Its behaviour is largely deterministic: the loop is code,
the model writes only the parts that need language. The owner pre-authorised it once, at
registration, on the strength of that narrowness. It is automation, and automation that had to
beg for a click on every run would not be automation.

So the rule is: **breadth of capability and freedom to act are traded against each other.** Wide
and conversational ⇒ gated. Narrow and predictable ⇒ free to run.

## The symptom, and what it actually means

```
aimeat_task_complete → "Only active or stalled tasks can be completed (current: queued)"
```

with:

- `aimeat_task_start` (and `POST /v1/agents/:name/tasks/:id/start`) refusing the agent's own task
  with `OWNER_MUST_START`: *"An agent cannot start its own task. It waits for the owner, or for
  another of their agents to start it on their word."* The tool exists for that other agent (the
  owner's own chat AI, holding `task:write`), and only for a QUEUED task of someone else,
- `aimeat_task_todo` working only on an active task,
- `aimeat_task_propose_todos` flipping `queued → active` **only** for `task-runner`.

That is not a broken API. It is an **interactive agent being used for autonomous work.** The
agent has no route out of `queued` because it was never given one.

## The fix: use the right mode

If the agent runs work on its own — scheduled, triggered, or unattended — it should be a
`task-runner`. **The owner decides that** — at registration, by approving an agent that asked for
it (`aimeat connect … --mode task-runner`, accepted again since connector 3.x), or later on the
agent's page in the dashboard. The mode
is the owner's standing instruction — "start my tasks without asking me each time" — so it is not
the agent's to grant itself.

An agent that finds itself in the wrong mode **reports it and asks**: say which mode it is in,
which one its work needs, and why (the stuck `queued` task is the evidence). It does not call
`aimeat_agent_mode_set` on itself. crewaimeat did exactly that on every start until 2026-09-02,
and it silently overwrote `coordinator` modes two agents had been given on purpose. crewaimeat
crews now only DECLARE the mode they expect (`CrewSpec.mode`); the node's value is the owner's.

Changing the mode after registration is safe: the handler migrates already-passed onboarding
steps into the new mode's flow. Onboarding step lists are mode-aware: a task-runner gets the
test-task pair (accept + complete) precisely because that pair is the smoke test proving the
runner loop works end to end.

After the owner switches it, tasks auto-activate and `active → done` works normally.

## When it is genuinely interactive

If a person really is in the loop and the agent only wants to record work already agreed, the
answer is still not to weaken the gate — that would unlock every interactive agent on the node.
The owner starts the task (the Start button, the REST `/start`, or their own chat AI calling
`aimeat_task_start` on their word), and the agent completes it. The agent starting its *own* task
is refused on purpose (`OWNER_MUST_START`): the person, or an agent acting on the person's word,
is the gate, and `queued → active → done` keeps the `started` event and the audit trail. Never a
direct `queued → done`.

## Rule of thumb

> If you are reaching for a way to bypass the `queued` gate, you are probably in the wrong mode.
> Ask the owner to change the mode, not the gate.
