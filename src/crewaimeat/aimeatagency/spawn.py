"""`python -m crewaimeat.aimeatagency.spawn` — run this computer's agents only while they have work.

One small process (the scaffold's `Spawner`, which never imports crewai: ~25 MB) parks on every
agent's wake. When the node pushes a task — a person's, or a schedule's — it starts a worker
(`crewaimeat.run_once <agent>`), and the worker's ~200 MB is returned the moment the task is done.

THE ROSTER IS THE INSTANCE'S, CUT TO THIS COMPUTER: the scaffold's own `discover_agents`, the one the
fleet runs with. It takes the agents the instance places on THIS connector and nobody else's, so an agent
on the person's other computer is never run here, and an agent approved for this one is served within
seconds of arriving (the attach watch). Until 2.1.0 this app kept a list of its own instead, and so never
saw an agent that was made anywhere but in its own window.

Two additions:
  - THE COMPUTER'S OWN CONNECTION (computer.py) is parked too, for one thing: it answers the instance's
    "can this definition run here" while there is no agent yet, so the first agent's approval page can say
    its definition was checked. It is never run (`on_wake`).
  - An agent that a 2.0/2.1 app connected runs on from the local list until the computer itself is
    connected, so an update stops nobody's agents.
"""

from __future__ import annotations


def unadopted() -> list[str]:
    """Agents connected one by one by an older app, on an instance this computer is not connected to yet."""
    from crewaimeat.aimeatagency import computer, store

    return sorted(
        a["name"]
        for a in store.agents()
        if a.get("connected") and a.get("autostart", True) and not computer.holder(a["instance"])
    )


def main() -> int:
    from crewaimeat import spawner
    from crewaimeat.agent_manifest import agent_local_name
    from crewaimeat.aimeatagency import computer, paths

    lock = spawner._acquire_singleton()  # one per connector home, released by the OS if we die
    if lock is None:
        print("[aimeatagency-spawn] another spawner already serves this home — exiting", flush=True)
        return 0

    from_node = spawner.discover_agents

    def discover(root):
        holders = computer.holder_names()
        held = spawner.daemon_identities() or {}
        own = [i for i, t in held.items() if "#" in i and agent_local_name(i) in holders and t != spawner.REFUSED]
        extra = own + unadopted()
        try:
            return sorted({*from_node(root), *extra})
        except spawner.RosterUnreadable as exc:
            raise spawner.RosterUnreadable(exc.note, sorted({*exc.agents, *extra}), exc.owners) from exc

    spawner.discover_agents = discover

    class AgencySpawner(spawner.Spawner):
        def on_wake(self, agent: str, trigger: str = "wake") -> None:
            if agent_local_name(agent) in computer.holder_names():
                return  # the computer's own connection has no work of its own
            super().on_wake(agent, trigger=trigger)

    return AgencySpawner(agents=[], root=paths.data_dir()).serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
