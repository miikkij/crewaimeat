"""space-weather-writer: deterministic 'Avaruussää tänään' article for (L)AIMEAT Sanomat.

The category fetch + write run in code (crewaimeat.space_weather_pipeline): NOAA SWPC + spaceweather.com
are fetched, grok writes ONE original Finnish article (aurora chances, solar activity), and it is stored
under news.<date>.<edition>.article.avaruussaa. The old crew let the LLM guess the edition from the prompt
and defaulted to 'am' when it couldn't — so a scheduled 'evening' run wrote the wrong key and the workflow's
evening signal went RED. This crew is a thin wrapper: the agent resolves the target date+edition and calls
write_space_weather ONCE; the edition is then used verbatim. The sky-panel images (auroral oval / coronal
holes / daily sun) are hotlinked live in the app itself — this crew writes the words. Sources are
public-domain (NOAA) / freely readable (spaceweather.com); we reproduce facts, not text.

Register + approve before running:
  npx aimeat@latest connect --url https://aimeat.io --owner <your-aimeat-account> --agent space-weather-writer
Run: uv run python crews/space_weather_writer_crew.py
"""

from __future__ import annotations

from crewai import Agent, Task

from crewaimeat import direct
from crewaimeat.aimeat_crew import BuildContext, CrewSpec, run_crew
from crewaimeat.space_weather_pipeline import make_space_weather_tools

AGENT_NAME = "space-weather-writer"

# ── This agent's own declaration ─────────────────────────────────────────────────────────────
# The single source for what this agent is: its model routing, how it is discovered, and what it
# promises. These used to live in three central lists (fleet_identity.py / llm_providers.json /
# offers.py) that nothing kept in step, so an agent could — and did — come online missing from
# all of them. crewaimeat.agent_manifest reads these statically; the lists are derived.
LLM_PROFILE = "news"
TAGS = ["space-weather", "laimeat", "role.task-runner"]
OFFERS = [
    {
        "id": "space-weather",
        "title": "Space-weather article from NOAA/NASA data",
        "ask": "I write the day's space-weather article from official NOAA/NASA feeds. Runs on the evening schedule "
        "by itself — ask only for an extra/edition re-run. I don't forecast beyond what the source data says.",
        "example": "Re-run today's space weather article (evening edition)",
        "cost": "cheap",
        "latency": "minutes",
        "repeatability": "accumulative",
        "verification": "ungated",
        "scheduleBorn": "daily 17:00 Europe/Helsinki — runs automatically",
        "consequences": [{"type": "publishes-public", "note": "the article is public newspaper content"}],
        "sample": "## Avaruussää — 2026-06-16 (iltapainos)\n"
        "\n"
        "Aurinko on rauhallinen: **Kp-indeksi 2** (NOAA SWPC), ei merkittäviä purkauksia viimeisen 24 t "
        "aikana. Aurinkotuuli ~380 km/s.\n"
        "\n"
        "**Revontulet:** epätodennäköisiä Etelä-Suomessa tänä yönä.\n"
        "\n"
        "Lähteet: NOAA SWPC, NASA DONKI.\n"
        "\n"
        "…",
    }
]


README = """[[FIGLET:slant]["Space Weather"]]

Reads NOAA SWPC + spaceweather.com and writes one Finnish "Avaruussää tänään" article (revontulet,
auringon aktiivisuus) into the newspaper — deterministic fetch+write loop, grok prose, in Tähti Sointu's voice.

**How to task me:** "Kirjoita tämän illan avaruussää-artikkeli editioon <morning/evening>."
"""


def build_domain(ctx: BuildContext):
    writer = Agent(
        role="Space-Weather Write Runner",
        goal="Resolve the target date + edition from the request and trigger the deterministic avaruussää write.",
        backstory="You do not write the article by hand. You read the request, work out the target date and "
        "edition, and call write_space_weather ONCE — the tool fetches NOAA/spaceweather.com and grok "
        "writes one Finnish 'Avaruussää tänään' article in Tähti Sointu's voice. You then report the key.",
        llm=ctx.llm,
        tools=[*make_space_weather_tools(AGENT_NAME)],
    )
    task = Task(
        description=(
            f"Today is {ctx.today}. Request: '{ctx.prompt}'\n\n"
            "1. Resolve the TARGET DATE (YYYY-MM-DD — the date in the request, else today) and EDITION "
            "('morning' if the request mentions aamu/morning, else 'evening' — evening is the scheduled default).\n"
            "2. Call write_space_weather(date=<resolved>, edition=<resolved>) EXACTLY ONCE. It fetches the "
            "sources and writes the article — you do NOT write it yourself.\n"
            "3. Return the key + char-count report it gives you."
        ),
        agent=writer,
        expected_output="The write_space_weather report: the avaruussaa key written + char count.",
    )
    return ([writer], [task])


# EXECUTE in code: this crew's whole job is one call of its own tool, so the date and edition are read from the
# task (a workflow step's scope first, then the text, by the rule the prompt below gives the model)
# and the tool runs with no model. A request the rule cannot settle answers None, and the agent below
# runs as before. crewaimeat.direct; spec doc-mxjmoayizfx0, phase 2.
ON_TASK = direct.edition_tool(lambda: make_space_weather_tools(AGENT_NAME), "write_space_weather")


def run() -> None:
    run_crew(
        CrewSpec(agent_name=AGENT_NAME, build_domain=build_domain, on_task=ON_TASK, readme_md=README, temperature=0.6)
    )


if __name__ == "__main__":
    run()
