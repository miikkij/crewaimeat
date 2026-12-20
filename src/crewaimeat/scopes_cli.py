"""`crewaimeat scopes`: an agent's permissions with their reasons, as JSON, from a file and no agent.

The answer is `agent_scopes.needs_json`, the same function `crew.menu`, the concierge's proposals and
crew-forge's registration call (suositus 05). This command is what a place's first start calls before
any agent exists, so it runs with NO running agent, NO node and NO crewai import: a crew file is read
statically (agent_manifest, ast), a definition as JSON, a tool list as given.

    crewaimeat scopes --crew concierge --road node --role roster --defaults
    crewaimeat scopes --def crew_defs/foo.json --road local
    crewaimeat scopes --tools memory,workspace,dm --road node

`--road` is required: whether the agent's model calls go through the node decides `ai:use`, and that is
the owner's choice, which a file cannot say. Guessing it is how an agent is approved without the word
its first model call needs.

FAILS LOUD. A tool, role or field the table has no row for, a crew file that names no tools, or a crew
whose definition lives on the node exits 2 with the reason on stderr and NOTHING on stdout: an empty list
is not a list, and a caller that wrote "[]" into a device-authorize would grant the node's bare minimum.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from crewaimeat import agent_manifest
from crewaimeat.agent_scopes import UnknownTool, needs_json


class NoAnswer(ValueError):
    """The input cannot say which tools the agent has."""


def manifest_needs(m: agent_manifest.Manifest) -> tuple[list[str], list[str], list[str]]:
    """`(tools, roles, fields)` one crew declares.

    A Python crew states TOOLS (and ROLES); a crew forge generated states its tools in the forge-emitted
    `_tools(ctx)` block, which forge_catalog reads back. A crew file that does neither cannot say what it
    calls, and a node-backed crew's definition is on the node: both are refused, never answered empty.
    """
    if m.kind == "node":
        raise NoAnswer(f"{m.agent}: the definition lives on the node; pass it with --def, or its tools with --tools")
    tools = list(m.tools or [])
    if not tools and m.kind == "python":
        from crewaimeat.forge_catalog import capabilities_in_source

        try:
            tools = capabilities_in_source(m.path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise NoAnswer(f"{m.path}: {exc}") from exc
        if not tools and m.tools is None:
            raise NoAnswer(
                f"{m.path.name} declares no TOOLS: add `TOOLS = [...]` (tool ids of agent_scopes.TOOL_NEEDS; "
                "`TOOLS = []` for a crew that calls no node tool)"
            )
    fields = ["record_spaces"] if m.record_spaces else []
    return tools, list(m.roles or []), fields


def doc_needs(doc: dict) -> tuple[list[str], list[str], list[str]]:
    """`(tools, roles, fields)` of a JSON crew definition."""
    if not isinstance(doc, dict) or not isinstance(doc.get("agents"), list):
        raise NoAnswer("the definition has no `agents` list")
    roles = doc.get("roles") or []
    fields = ["record_spaces"] if agent_manifest.doc_declares_records(doc) else []
    return agent_manifest.doc_tools(doc), [str(r) for r in roles], fields


def _crew_manifest(ref: str, root: Path) -> agent_manifest.Manifest:
    path = Path(ref)
    if path.suffix == ".py" and path.exists():
        m = agent_manifest.read(path.resolve(), root)
    else:
        m = agent_manifest.manifest_for(ref, root)
    if m is None:
        raise NoAnswer(f"no crew file for {ref!r} under {agent_manifest.crews_dir(root)}")
    return m


def answer(args: argparse.Namespace) -> dict:
    root = Path(args.root).resolve()
    agent = args.agent
    if args.crew:
        m = _crew_manifest(args.crew, root)
        tools, roles, fields = manifest_needs(m)
        agent = agent or m.agent
    elif args.definition:
        doc = json.loads(Path(args.definition).read_text(encoding="utf-8"))
        tools, roles, fields = doc_needs(doc)
        agent = agent or doc.get("agent_name")
    else:
        tools = [t.strip() for t in args.tools.split(",") if t.strip()]
        roles, fields = [], []
    for r in args.role or []:
        if r not in roles:
            roles.append(r)
    return needs_json(
        tools=tools, roles=roles, fields=fields, node_road=args.road == "node", defaults=args.defaults, agent=agent
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="crewaimeat scopes", description=__doc__.split("\n\n")[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--crew", help="a crew file, or an agent's name under crews/")
    src.add_argument("--def", dest="definition", help="a JSON crew definition")
    src.add_argument("--tools", help="tool ids, comma separated")
    ap.add_argument("--road", choices=("node", "local"), required=True, help="the agent's model road")
    ap.add_argument("--role", action="append", help="a role the agent has here (roster, anchor, proposer)")
    ap.add_argument("--defaults", action="store_true", help="include the node's stock default (a registration)")
    ap.add_argument("--agent", help="the agent's name, for the answer")
    ap.add_argument("--root", default=".", help="the crewaimeat checkout (default: the current directory)")
    args = ap.parse_args(argv)
    try:
        out = answer(args)
    except (NoAnswer, UnknownTool, OSError, ValueError) as exc:
        print(f"crewaimeat scopes: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
