"""`crewaimeat new-crew <name>` — scaffold a new AIMEAT crew from the template.

Copies the blank template (crewaimeat/templates/example_crew.py) into your current
directory as `<name>_crew.py`, sets AGENT_NAME, and prints the next steps
(register on AIMEAT, set up .env, edit build_domain, run).

The generated file imports the locked scaffold from the installed `crewaimeat`
package, so you only ever edit your own `build_domain`.
"""

from __future__ import annotations

import re
import sys
from importlib import resources
from pathlib import Path

from crewaimeat.agent_manifest import agent_key

_TEMPLATE_PKG = "crewaimeat.templates"
_TEMPLATE_FILE = "example_crew.py"


def _usage() -> str:
    return (
        "Usage:\n"
        "  crewaimeat new-crew <agent-name>       scaffold a new crew from the template\n"
        "  crewaimeat new-json-agent <agent>      an agent whose crew lives ON THE NODE, editable in AIMEAT\n"
        "  crewaimeat try <def.json> --prompt X   run a JSON crew def ONCE, locally — registers nothing\n"
        "  crewaimeat publish <def.json> --as A   validate + publish a def to the node's crew registry\n"
        "  crewaimeat install <agent> --as A      materialise a def from the registry (--node-backed)\n"
        "  crewaimeat defs --as A                 what the crew registry holds\n"
        "  crewaimeat spawner [--agents ...]      run spawn-mode agents on demand (idle costs nothing)\n"
        "  crewaimeat run-once <agent>            one cycle for one agent, then exit and free the memory\n"
        "  crewaimeat doctor [--live] [--strict]  reconcile registries + routes (and the node)\n"
        "  crewaimeat retire <agent> [--apply]    stop an agent participating (the opposite of forging one)\n"
        "  crewaimeat costs [--days N]            model spend per agent + is the routing still priced right\n"
        "  crewaimeat costs --prices              only the price check (needs no node token)\n"
        "  crewaimeat quality [--days N]          published-article grounding + completeness, by MODEL\n"
        "  crewaimeat stats [--days N] [--agent A]  runs by path (model / in code), model calls, tokens, time\n"
        "  crewaimeat orphans [--apply]           agents the NODE holds that no crew file backs\n"
        "  crewaimeat connector [--install] [--bump-pin]  npm latest vs installed aimeat vs the repo pin\n"
        "  crewaimeat health [--sold|--not-sold] [--home DIR]  can this home run its agents? files only, exit 0/1\n"
        "  crewaimeat scopes (--crew X | --def F | --tools a,b) --road node|local [--role R] [--defaults]\n"
        "                                         an agent's permissions with their reasons, as JSON\n\n"
        "Examples:\n"
        "  crewaimeat new-crew support-bot\n"
        "  -> creates ./support_bot_crew.py for the AIMEAT agent 'support-bot'.\n"
        "  crewaimeat doctor --strict\n"
        "  -> what CI runs: every registry must agree and every route must be sanctioned.\n"
        "  crewaimeat quality --days 21\n"
        "  -> did the paper get better when the model changed? Attributed per article, not per date.\n"
        "  crewaimeat costs --prices\n"
        "  -> does any chain reach an expensive pinned model before a cheaper equal? A pin that was\n"
        "     2.7x CHEAPER when it was chosen was 4.2x DEARER eleven days later, and nothing went red.\n"
        "  crewaimeat try crew_defs/joker.json --prompt 'kissoista'\n"
        "  -> the bench: validate + one real run. No registration, no fleet restart, nothing to clean\n"
        "     up. Add --as <registered-agent> when the def uses node tools and its own name has no\n"
        "     token yet — the crew stays the doc's, only the credentials are borrowed."
    )


def _read_template() -> str:
    return resources.files(_TEMPLATE_PKG).joinpath(_TEMPLATE_FILE).read_text(encoding="utf-8")


def _next_steps(name: str, rel: str) -> str:
    from crewaimeat.agent_scopes import requested_scopes
    from crewaimeat.forge import AIMEAT_CONNECTOR as connector  # ONE source for the pinned version

    # The same list forge.register_agent asks for a new agent: the node's stock default, which the
    # node grants INSTEAD of its default once anything is asked. Without --mode task-runner every task
    # waits for the owner to start it (measured on a local node 2026-12-21, crewfive recommendation 08).
    scopes = ",".join(requested_scopes([]))
    return f"""\
Created {rel}  (AIMEAT agent: '{name}')

Next steps
──────────
1. Register the agent on AIMEAT, then approve it in the dashboard (Profile → Agents):
     npx {connector} connect --url https://aimeat.io --owner <your-aimeat-account> --agent {name} --mode task-runner --scopes {scopes}
   (<your-aimeat-account> is the AIMEAT username you sign in with — the agent's owner.)
   When the crew names its TOOLS, ask for what they need too: this prints the whole list:
     uv run crewaimeat scopes --crew {rel} --road local --defaults

2. Create .env from the template and add your keys:
     copy .env.example .env      (Windows)    |    cp .env.example .env   (macOS/Linux)
     OPENROUTER_API_KEY=...                  # get one at https://openrouter.ai/keys
     OPENROUTER_MODEL=openrouter/owl-alpha   # free, ideal for testing; pick a paid model for speed + quality
     TAVILY_API_KEY=...                      # optional, adds web search for agents that use it

3. Define your crew — this is the only file you edit:
     open {rel} and fill in build_domain() with your agents and their tasks.
     The scaffold already provides everything AIMEAT-related, so build_domain is all you write.
     (Background: SCAFFOLD_CANON.md.  Worked example: crewaimeat/research_crew.py.)

   Fastest path — let an AI assistant build it for you. In Claude Code / Copilot
   (with this folder open), paste:

     Read CREW_AUTHORING_PROMPT.md and let's build {rel} together.

4. Start the crew:
     • One test run: start the connector's serve daemon in a second terminal first and leave it
       running (npx {connector} connect serve --http), then:     uv run python {rel}
     • Let the fleet serve it:  ./scripts/start_fleet.ps1   (Windows)
                                ./scripts/start_fleet.sh    (macOS/Linux)
   The one test run completes Hello Integration and the tasks waiting for it. In the fleet,
   the spawner runs it whenever it is woken (set its run mode to spawn on its page on the
   node), or the fleet host keeps it running as a resident agent.

5. Queue a task for '{name}' from the AIMEAT dashboard (its Tasks tab → + New Task)
   and watch it run: live status appears under the memory key
   {agent_key(name)}.tasks.<id>.live, and the deliverable lands in memory when done.
"""


def _new_crew(name: str) -> int:
    name = name.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        print(
            f"error: invalid agent name {name!r}. Use letters, digits, '.', '_' or '-'.",
            file=sys.stderr,
        )
        return 1

    fname = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") + "_crew.py"
    crews_dir = Path.cwd() / "crews"
    crews_dir.mkdir(exist_ok=True)
    dest = crews_dir / fname
    rel = f"crews/{fname}"
    if dest.exists():
        print(
            f"error: {rel} already exists — pick another name, or edit the existing file.",
            file=sys.stderr,
        )
        return 1

    content = _read_template()
    # Set the agent identity and point the run hint at the generated file.
    content = content.replace('AGENT_NAME = "my-crew"', f'AGENT_NAME = "{name}"')
    content = content.replace("python -m crewaimeat.templates.example_crew", f"python {rel}")

    dest.write_text(content, encoding="utf-8")
    # A Windows pipe or file is cp1252, which has no arrows or box lines: the file above was already
    # written, so a crash here left it behind with no next steps (seen 2026-12-21). Unprintable
    # characters become '?' instead.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    print(_next_steps(name, rel))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) >= 2 and argv[0] == "new-crew":
        return _new_crew(argv[1])
    if len(argv) >= 2 and argv[0] == "new-json-agent":
        from crewaimeat.json_agent import registry_key, write_loader

        name = argv[1]
        try:
            path = write_loader(name)
        except (ValueError, FileExistsError) as exc:
            print(f"FAILED: {exc}")
            return 1
        print(f"wrote {path}")
        print(
            f"\nThat file is the whole of the agent HERE — it only names it. The crew itself lives on\n"
            f"the node at {registry_key(name)} and is edited in AIMEAT under\n"
            f"profile > agents > {name} > Crew. Publish there and the NEXT TASK uses it: no restart.\n\n"
            f"Before you publish, try the definition locally:\n"
            f"  crewaimeat try <def.json> --prompt 'a real request'\n\n"
            f"Then register + approve the agent once, and start the fleet:\n"
            f"  npx aimeat@latest connect --url https://aimeat.io --owner <owner> --agent {name}"
        )
        return 0
    if argv and argv[0] == "try":
        from crewaimeat.crew_try import main as try_main

        return try_main(argv[1:])
    if argv and argv[0] in ("publish", "install", "defs"):
        from crewaimeat.crew_publish import main as publish_main

        return publish_main(argv)
    if argv and argv[0] == "spawner":
        from crewaimeat.spawner import main as spawner_main

        return spawner_main(argv[1:])
    if argv and argv[0] == "run-once":
        from crewaimeat.run_once import main as run_once_main

        return run_once_main(argv[1:])
    if argv and argv[0] == "doctor":
        from crewaimeat.doctor.cli import main as doctor_main

        return doctor_main(argv[1:])
    if argv and argv[0] == "orphans":
        from crewaimeat.node_cleanup import main as orphans_main

        return orphans_main(argv[1:])
    if argv and argv[0] == "quality":
        from crewaimeat.quality import main as quality_main

        return quality_main(argv[1:])
    if argv and argv[0] == "stats":
        from crewaimeat.run_stats import main as stats_main

        return stats_main(argv[1:])
    if argv and argv[0] == "costs":
        from crewaimeat.fleet_economics import main as costs_main

        return costs_main(argv[1:])
    if argv and argv[0] == "connector":
        from crewaimeat.connector_version import main as connector_main

        return connector_main(argv[1:])
    if argv and argv[0] == "scopes":
        from crewaimeat.scopes_cli import main as scopes_main

        return scopes_main(argv[1:])
    if argv and argv[0] == "health":
        from crewaimeat.health import main as health_main

        return health_main(argv[1:])
    if argv and argv[0] == "retire":
        from crewaimeat.retire import main as retire_main

        return retire_main(argv[1:])
    print(_usage())
    return 0 if (argv and argv[0] in ("-h", "--help", "help")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
