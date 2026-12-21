"""postman: email-out as a workspace contract + the 07:00 morning report.

Layer 1 — any agent gets email by writing ONE `mail-request` record ({subject, body_md, image_key?});
postman sends it over SMTP with the AIMEAT_MAIL_TO allowlist enforced on every send (a recipient not
on the list is refused — the structural spam risk is zero). Sending is plain smtplib, zero LLM. On a
machine with no SMTP settings (a hosted place) the mail goes to the OWNER through the node instead
(aimeat_notify, email true; mail_contract.mail_road), as text without the image.

Layer 2 — every morning at 07:00 (Europe/Helsinki) the idle hook composes yesterday's digest:
the organism-wide activity delta (who did what, distilled), the SOME radar's fresh opportunities,
and a day-brightening image (SearXNG + qwen-vl pick) — and emails it. Once per day, dedup by the
morning-<date> record's existence (restart-safe).

Quick test (after registering):
  uv run python -c "from crewaimeat.mail_contract import process_mail; print(process_mail())"

Run as a crew:
  npx aimeat@latest connect --url https://aimeat.io --owner <you> --agent postman
  uv run python crews/postman_crew.py
"""

from __future__ import annotations

from crewai import Agent, Task

from crewaimeat.aimeat_crew import BuildContext, CrewSpec, run_crew
from crewaimeat.contract_adopt import build_adopt_domain, is_adopt_task
from crewaimeat.mail_contract import CONTRACT, idle_pass, make_mail_tools

AGENT_NAME = "postman"

# ── This agent's own declaration ─────────────────────────────────────────────────────────────
# The single source for what this agent is: its model routing, how it is discovered, and what it
# promises. These used to live in three central lists (fleet_identity.py / llm_providers.json /
# offers.py) that nothing kept in step, so an agent could — and did — come online missing from
# all of them. crewaimeat.agent_manifest reads these statically; the lists are derived.
LLM_PROFILE = "content-free"
TAGS = ["mail", "notifications", "role.workspace-contract", "contract.mail"]
CAPABILITIES = {
    "technical": [{"name": "workspace-contract", "type": "skill"}, {"name": "postman", "type": "skill"}],
    "domain": ["deterministic email-out (allowlist-enforced)", "07:00 morning report", "mail-request contract"],
    "languages": ["en"],
}


README = """[[FIGLET:slant]["Postman"]]

Email-out as a **workspace contract**: write a `mail-request` record ({subject, body_md, image_key?})
and I send it over SMTP — with a **recipient allowlist enforced on every send** (anything off-list is
refused). Where this computer has no SMTP, I mail it to my owner through the node instead, as text.
Sending is deterministic, zero LLM. I also compose and send the **07:00 morning
report**: yesterday's organism activity (distilled), the SOME radar's fresh finds, and a
day-brightening image picked by a vision model. Once per day, restart-safe.

**How to task me:** "send" — I run process_mail ONCE and send any pending mail-requests.
"""


def build_domain(ctx: BuildContext):
    if is_adopt_task(ctx.task):  # UI "Adopt contract" chip -> provision the mail-request space there
        return build_adopt_domain(ctx, AGENT_NAME, CONTRACT)
    courier = Agent(
        role="Mail Courier",
        goal="Send pending mail-request records over SMTP, allowlist-enforced.",
        backstory="You deliver workspace mail: you call process_mail EXACTLY ONCE and report its "
        "result. The tool enforces the recipient allowlist; you never compose recipients "
        "yourself and never send anything outside the records.",
        llm=ctx.llm,
        tools=[*make_mail_tools(AGENT_NAME)],
    )
    send_task = Task(
        description=(
            f"Today is {ctx.today}. Request: '{ctx.prompt}'\n\n"
            "Call process_mail() EXACTLY ONCE. It deterministically sends any pending "
            "mail-request records (allowlist-enforced). Report the counts."
        ),
        agent=courier,
        expected_output="The process_mail report: how many mails were sent.",
    )
    return ([courier], [send_task])


def run() -> None:
    # idle_hook: clock check for the 07:00 morning report (record-existence dedup) + the pending
    # mail sweep. The CHECK is plain code; vision/distill run only when a report is actually due.
    # Once per worker (crewaimeat.recent): the worker's idle hook and the 07:00 task it was started for
    # are the same pass, and the second one a second later only found nothing left to send.
    from crewaimeat import recent

    def _pass() -> dict:
        return recent.once("postman:idle_pass", idle_pass)

    def _poll() -> None:
        res = _pass()
        if res.get("sent") or res.get("failed"):
            print(f"[{AGENT_NAME}] mail poll: {res}")

    # on_dm: an Aamukatsaus subscription arrives as a marked DM. handle_dm ignores every DM that
    # does not carry the marker, so the ordinary inbox is untouched; a marked one is validated,
    # saved and ANSWERED, because an order that vanished and an order that was rejected look the
    # same to the person who sent it.
    # on_task: the 07:00 schedule's task, done in CODE. postman listened for `dms` only, so a task the
    # node created for it could never be executed: the 2026-09-07 one sat `stalled` and the schedule
    # stopped producing, which is why the morning email went quiet after 2026-09-05. `idle_pass` is the
    # same deterministic pass the idle hook runs (report due + dedup by the day's record, then the
    # pending mail sweep), so the task now finishes and the schedule keeps its cadence. No model.
    def _on_task(task: dict) -> str:
        res = _pass()
        return f"morning report + mail sweep: {res}"

    def _on_dm(event: dict) -> None:
        from crewaimeat.subscriber_intake import handle_dm

        saved = handle_dm(event)
        if saved:
            print(f"[{AGENT_NAME}] subscription saved: {saved['subscriber']}")

    run_crew(
        CrewSpec(
            agent_name=AGENT_NAME,
            build_domain=build_domain,
            readme_md=README,
            temperature=0.3,
            on_task=_on_task,
            idle_hook=_poll,
            idle_hook_seconds=120,
            listen_for=["tasks", "dms"],
            on_dm=_on_dm,
        )
    )


if __name__ == "__main__":
    run()
