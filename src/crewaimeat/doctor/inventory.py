"""The facts every lens reconciles against — gathered ONCE, without importing crew code.

Importing a crew module runs its imports (crewai, litellm, every contract module) and any module-level
side effect. `doctor` must be safe to run from a pre-commit hook on a broken tree, so the crew files
are read STATICALLY — through `crewaimeat.agent_manifest`, which is the same reader the routing
resolver and `identity_for` use. That shared reader is deliberate: an earlier draft of this file had
its own copy of the AGENT_NAME resolution, which is precisely the duplication the audit was about.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from crewaimeat.agent_manifest import PARKED_PREFIX, Manifest, agent_local_name, all_manifests

__all__ = ["Inventory", "Manifest", "PARKED_PREFIX", "gather"]


@dataclass
class Inventory:
    root: Path
    crews: list[Manifest]  # every crew file's own declaration, parked ones included
    served: dict[str, dict]  # agent -> serve.json entry (token NEVER read)
    serve_found: bool  # was there a serve.json AT ALL — absent is a different fact from empty
    spare: set[str]  # registered here, but its runtime is not a crew file (chat clients, probes)
    node_roster: set[str]  # names the NODE lists as this spawner's agents (spawn/roster.json), crew file or not
    node_roster_at: str | None  # when the spawner last asked; None when there is no roster file
    node_roster_unread: list[str]  # owners that did not answer then, whose part is an older answer
    routing: dict  # parsed llm_providers.json ({} when absent)
    connector_pin: str | None  # forge.AIMEAT_CONNECTOR, e.g. "aimeat@3.5.0"
    connector_floor: str | None
    fallback_identity: dict  # fleet_identity.FLEET_IDENTITY — the library fallback, normally empty
    # The computer's connector anchor(s), set aside from `served`: an anchor holds the connection and
    # does no work, so no check here takes it for an agent (crewaimeat._home, ANCHOR_MARK).
    anchors: dict[str, dict] = field(default_factory=dict)

    @property
    def live(self) -> list[Manifest]:
        return [c for c in self.crews if c.live]

    @property
    def live_agents(self) -> set[str]:
        return {c.agent for c in self.live if c.agent}

    @property
    def node_backed(self) -> set[str]:
        """Agents whose whole definition lives at `crews.registry.<agent>`, not in this repo.

        Doctor is static and offline by design (it runs in CI, where there is no node), so for these
        it can see the NAME and nothing else. The three declaration checks below therefore step
        around them and the report says so — a check that accuses an agent of missing what doctor
        merely cannot see teaches the reader to ignore it.
        """
        return {c.agent for c in self.live if c.agent and c.kind == "node"}

    @property
    def node_defined(self) -> set[str]:
        """Agents the node serves here that have no crew file in this checkout at all.

        Created on the node (the basic-agents button, the Crew tab), defined at `crews.registry.<agent>`
        and run by the spawner. Like `node_backed`, doctor sees the NAME and nothing else, so they are
        kept out of `live_agents`: the declaration checks read the crew file, and asking for one here
        would turn a wrong error into three warnings about what doctor cannot see."""
        return self.node_roster - self.live_agents - self.parked_agents

    @property
    def parked_agents(self) -> set[str]:
        return {c.agent for c in self.crews if c.parked and c.agent}

    def crew_of(self, agent: str) -> Manifest | None:
        return next((c for c in self.crews if c.agent == agent), None)

    def declares_identity(self, agent: str) -> bool:
        c = self.crew_of(agent)
        return bool(c and (c.tags is not None or c.capabilities is not None)) or agent in self.fallback_identity

    def declares_offer(self, agent: str) -> bool:
        c = self.crew_of(agent)
        return bool(c and c.offers)

    def declared_profile(self, agent: str) -> str | None:
        c = self.crew_of(agent)
        return c.llm_profile if c else None


def serve_path(root: Path) -> Path | None:
    """Where the serve.json for this tree is, or None when there is none to read.

    Split out from :func:`_read_serve` because ABSENT and EMPTY are different facts: a checkout with
    no `.aimeat/` was never connected (a fresh clone, by design — the directory holds tokens), while
    a serve.json that lists no agents is a home that exists and left every crew out. Only the second
    is a fault per crew."""
    p = root / ".aimeat" / "serve.json"
    if p.exists():
        return p
    try:
        from crewaimeat._home import aimeat_home

        p = Path(aimeat_home()) / "serve.json"
    except Exception:  # noqa: BLE001 — doctor must work even when the package import path is odd
        return None
    return p if p.exists() else None


def _read_serve(root: Path) -> tuple[dict[str, dict], dict[str, dict]]:
    """serve.json's agent list, WITHOUT tokens, as `(agents, anchors)`.

    THE ROOT WINS when it has its own `.aimeat/`. The connector home is per-repo and every entrypoint
    pins `AIMEAT_HOME=<repo>/.aimeat`, so the file belonging to the tree being examined is the right
    answer — resolving through the ambient env instead would make `doctor --root <other-checkout>`
    silently report THIS machine's fleet.

    The computer's connector anchor goes into the second dict, by its row's mark or its config in the
    same home (`crewaimeat._home.anchor_names`): the node leaves it out of every roster and it has no
    crew file, so among the agents it would read as a ghost whose fix deletes its key.
    """
    p = serve_path(root)
    if p is None:
        return {}, {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}
    from crewaimeat._home import anchor_names

    anchored = anchor_names(p.parent, data if isinstance(data, dict) else None)
    agents: dict[str, dict] = {}
    anchors: dict[str, dict] = {}
    for entry in data.get("agents") or []:
        name = entry.get("agent")
        if name:
            (anchors if name in anchored else agents)[name] = {k: v for k, v in entry.items() if k != "token"}
    return agents, anchors


def _read_routing(root: Path) -> dict:
    p = Path(os.getenv("LLM_PROVIDERS_FILE") or (root / "llm_providers.json"))
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _read_spare(root: Path) -> set[str]:
    """Agents registered here whose runtime is somebody else's program, not a crew file.

    A chat client (Goose, Claude Desktop, VS Code) registers exactly like a crew and has no file in
    this checkout, so `registry.serve.ghost` — which exists to catch a crew whose file VANISHED —
    shouts about it. They became visible all at once on 2026-09-04, when the connector moved to keys
    and the daemon began carrying all 66 principals instead of the 50 it could authenticate.

    A list rather than baseline entries: the baseline may only shrink, and the next chat client will
    arrive the same way. `crewaimeat orphans --exclude` already uses this shape.
    """
    p = Path(os.getenv("SERVE_SPARE_AGENTS_FILE") or (root / "serve-spare-agents.json"))
    if not p.exists():
        return set()
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(a) for a in (doc.get("spare") or []) if a}


def _read_node_roster(root: Path) -> tuple[set[str], str | None, list[str]]:
    """The roster the spawner last got from the node, next to the serve.json this tree reads.

    The file and not the node, because doctor asks no node: it runs in pre-commit and CI. And the file
    and not the spawner's heartbeat, because the heartbeat is deleted when the spawner stops while the
    node's answer stays true — a verdict that flipped whenever the fleet was down would be learned as
    noise. The roster holds GAIIs; serve.json and the crew files speak in names.
    """
    serve = serve_path(root)
    if serve is None:
        return set(), None, []
    try:
        doc = json.loads((serve.parent / "spawn" / "roster.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set(), None, []
    if not isinstance(doc, dict):
        return set(), None, []
    names = {agent_local_name(str(a)) for a in (doc.get("agents") or []) if a}
    unread = [str(o) for o in (doc.get("unread_owners") or []) if o]
    # The fleet host's half: node-defined agents it keeps resident on this connector. Not spawn, so
    # the spawner's file does not hold them, and they have no crew file here either.
    try:
        resident = json.loads((serve.parent / "spawn" / "resident_roster.json").read_text(encoding="utf-8"))
        names |= {agent_local_name(str(a)) for a in (resident.get("agents") or []) if a}
    except (OSError, ValueError, AttributeError):
        pass  # no host has written one: an all-spawn home, which is most of them
    return {n for n in names if n}, (str(doc["read_at"]) if doc.get("read_at") else None), unread


def gather(root: Path) -> Inventory:
    try:
        from crewaimeat.fleet_identity import FLEET_IDENTITY

        fallback = dict(FLEET_IDENTITY)
    except Exception:  # noqa: BLE001
        fallback = {}
    try:
        from crewaimeat.forge import AIMEAT_CONNECTOR, AIMEAT_CONNECTOR_FLOOR

        pin, floor = AIMEAT_CONNECTOR, AIMEAT_CONNECTOR_FLOOR
    except Exception:  # noqa: BLE001
        pin, floor = None, None
    roster, roster_at, roster_unread = _read_node_roster(root)
    served, anchors = _read_serve(root)
    return Inventory(
        root=root,
        crews=all_manifests(root, refresh=True),
        served=served,
        anchors=anchors,
        serve_found=serve_path(root) is not None,
        spare=_read_spare(root),
        node_roster=roster,
        node_roster_at=roster_at,
        node_roster_unread=roster_unread,
        routing=_read_routing(root),
        connector_pin=pin,
        connector_floor=floor,
        fallback_identity=fallback,
    )
