"""What the agents spent — read from the node's ledger, never estimated here.

Every model call a runtime makes is metered to the node (`/v1/ledger/usage`, aimeat-crewai's usage
telemetry), and since 3a9b998 the single-model path asks OpenRouter for the real per-call cost. The
ledger is owner-scoped: any of the owner's agents with `wallet:read` sees the whole owner's usage, so
one call per instance gives every agent's row. A call the provider did not price is COUNTED as
unpriced, not shown as free.
"""

from __future__ import annotations

from crewaimeat.aimeatagency import computer, node

DAYS = 30


def _totals(g: dict) -> dict:
    return {
        "cost_usd": round(float(g.get("cost_usd") or 0), 4),
        "calls": int(g.get("calls") or 0),
        "tokens": int(g.get("total_tokens") or 0),
        "unpriced_calls": int(g.get("unpriced_calls") or 0),
    }


def by_agent(asker: str) -> dict[str, dict]:
    """agent NAME -> totals for the last DAYS days, for every agent of the asker's owner on its node."""
    data = node.rest_get(asker, "/v1/ledger/usage", {"group_by": "agent"})
    out: dict[str, dict] = {}
    for g in (data or {}).get("groups") or []:
        name = str(g.get("key") or "").split("#")[0]
        if name:
            out[name] = _totals(g)
    return out


def for_agent(agent: str) -> dict:
    """One agent's own total over the last DAYS days, taken from the list by agent.

    Never `?agent=`: the connector's local pass-through reads that parameter as its own and does not send it
    on, so the instance answered with the sum of ALL the person's agents (measured 2026-12-22, aimeat 4.9.0:
    an agent with 2 calls was shown 6, four of them another agent's)."""
    return {"days": DAYS, "total": by_agent(computer.asker(agent)).get(agent) or _totals({})}
