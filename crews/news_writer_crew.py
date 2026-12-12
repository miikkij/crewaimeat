"""news-writer (DESK A): deterministic article writing for (L)AIMEAT Sanomat.

The category loop runs in code (crewaimeat.write_pipeline) — every desk-A category with non-empty raw gets a
full-length article written by a direct grok call from the rich scraped raw. The old crew left "which
categories to write" to the LLM, which skipped ~30% and wrote some empty. This crew is a thin wrapper: the
agent resolves the target date+edition and calls write_edition_articles ONCE.

Register + approve, then run:
  npx aimeat@latest connect --url https://aimeat.io --owner <you> --agent news-writer
  uv run python crews/news_writer_crew.py
"""

from __future__ import annotations

from crewai import Agent, Task

from crewaimeat import direct
from crewaimeat.aimeat_crew import BuildContext, CrewSpec, run_crew
from crewaimeat.write_pipeline import make_write_tools

AGENT_NAME = "news-writer"

# ── This agent's own declaration ─────────────────────────────────────────────────────────────
# The single source for what this agent is: its model routing, how it is discovered, and what it
# promises. These used to live in three central lists (fleet_identity.py / llm_providers.json /
# offers.py) that nothing kept in step, so an agent could — and did — come online missing from
# all of them. crewaimeat.agent_manifest reads these statically; the lists are derived.
LLM_PROFILE = "news"
TAGS = ["news-writing", "laimeat", "role.task-runner"]
OFFERS = [
    {
        "id": "evening-write-a",
        "title": "Write the Desk A news articles",
        "ask": "I write a full Finnish article for every Desk A category that has raw (talous, politiikka, urheilu, "
        "kulttuuri, tiede, terveys, …) from the day's scraped material. Runs on the evening schedule — ask "
        "only for a re-run. I write from the raw; I don't fetch sources or build the front page.",
        "example": "Re-write today's Desk A articles (evening edition)",
        "cost": "cheap",
        "latency": "minutes",
        "repeatability": "accumulative",
        "verification": "deterministic",
        "scheduleBorn": "daily ~17:25 Europe/Helsinki — runs automatically",
        "consequences": [{"type": "publishes-public", "note": "the articles are public newspaper content"}],
        "sample": "## Desk A — talous (2026-06-16)\n"
        "\n"
        "**Korot pysyvät ennallaan — mitä se tarkoittaa lainanottajalle**\n"
        "\n"
        "Suomen Pankin mukaan… *(täysi suomenkielinen artikkeli per kategoria: politiikka, urheilu, "
        "kulttuuri, tiede, terveys).*\n"
        "\n"
        "*Kirjoitettu päivän raakamateriaalista.*\n"
        "\n"
        "…",
    }
]

README = """[[FIGLET:slant]["News Writer A"]]

Core-news desk (politiikka, talous, paikallinen, kulttuuri, urheilu, tiede, terveys, kevennykset,
päivänkohtaiset). Writes a full Finnish article per category from the scraped raw — deterministic loop, grok
prose, each in its named persona's voice. Runs in parallel with news-writer-b.
"""


def build_domain(ctx: BuildContext):
    writer = Agent(
        role="Desk-A Write Runner",
        goal="Resolve the target date + edition from the request and trigger the deterministic desk-A write.",
        backstory="You do not write articles by hand or choose which to write. You read the request, work out "
        "the target date and edition, and call write_edition_articles ONCE — the tool writes a full "
        "article for every desk-A category that has raw. You then report what it wrote.",
        llm=ctx.llm,
        tools=[*make_write_tools(AGENT_NAME, "A")],
    )
    task = Task(
        description=(
            f"Today is {ctx.today}. Request: '{ctx.prompt}'\n\n"
            "1. Resolve the TARGET DATE (YYYY-MM-DD — the date in the request, else today) and EDITION "
            "('evening' if the request mentions ilta/evening, else 'morning').\n"
            "2. Call write_edition_articles(date=<resolved>, edition=<resolved>) EXACTLY ONCE. It writes a "
            "full article for every desk-A category that has raw — you do NOT write articles yourself.\n"
            "3. Return the per-category char-count report it gives you."
        ),
        agent=writer,
        expected_output="The write_edition_articles report: each desk-A article key + char count, or skips.",
    )
    return ([writer], [task])


# EXECUTE in code: this crew's whole job is one call of its own tool, so the date and edition are read from the
# task (a workflow step's scope first, then the text, by the rule the prompt below gives the model)
# and the tool runs with no model. A request the rule cannot settle answers None, and the agent below
# runs as before. crewaimeat.direct; spec doc-mxjmoayizfx0, phase 2.
ON_TASK = direct.edition_tool(lambda: make_write_tools(AGENT_NAME, "A"), "write_edition_articles")


def run() -> None:
    run_crew(
        CrewSpec(agent_name=AGENT_NAME, build_domain=build_domain, on_task=ON_TASK, readme_md=README, temperature=0.2)
    )


if __name__ == "__main__":
    run()
