"""The morning report's sections that are read from data products on the node.

Two products of the same owner, both read as rows with a search (GET /v1/datapackages/<owner>/<name>/rows/<table>):

  varoituskartta-historia (public)   one row per country and day: the travel warning level
      -> the countries whose level changed since the day the last report showed
  kiikari-havainnot (its organism)   one row per Competitor Watch observation
      -> the observations saved after the newest one the last report showed

No model reads or writes anything here. What the last report showed is kept in the agent's own private
record SEEN_KEY, written after the mail has left, so a report that failed is told again the next time.
A product that could not be read is said in its section and never reads as "nothing new".

`shareable` on a section says whether it may be repeated outside the mail. The morning report is also
written to a workspace of another organism and to a public record, and the observations may be read by
the members of their own organism only, so that section goes into the mail to the owner and nowhere else.
"""

from __future__ import annotations

import datetime
import sys
from dataclasses import dataclass, field
from urllib.parse import quote, urlencode

OWNER = "happydude500001"
WARNINGS = ("varoituskartta-historia", "levels")
OBSERVATIONS = ("kiikari-havainnot", "rows")
SEEN_KEY = "mail.morning.data.seen"

MAP_URL = "https://varoituskartta.apps.aimeat.io/"
WATCH_URL = "https://kiikari.apps.aimeat.io/"
LEVELS = {
    1: "tavalliset varotoimet",
    2: "lisääntynyt varovaisuus",
    3: "vain välttämättömät matkat",
    4: "älä matkusta",
}
SHOWN = 15  # observations listed; the rest are counted and linked
OLD_AFTER_DAYS = 2  # a newest state older than this is said


@dataclass
class Section:
    markdown: str
    shareable: bool
    seen: dict = field(default_factory=dict)  # what to remember once the mail has left


def _rows(request, package: tuple[str, str], **search) -> list[dict]:
    """The rows of one search. Raises with the node's own words when they were not read."""
    name, table = package
    path = f"/v1/datapackages/{OWNER}/{name}/rows/{table}?{urlencode(search, quote_via=quote)}"
    res = request("GET", path)
    if res is None:
        raise RuntimeError("palvelin ei vastannut")
    try:
        doc = res.json()
    except ValueError:
        doc = {}
    if res.status_code != 200:
        raise RuntimeError(f"HTTP {res.status_code} {(doc.get('error') or {}).get('code') or ''}".strip())
    rows = (doc.get("data") or {}).get("rows")
    if not isinstance(rows, list):
        raise RuntimeError("vastauksessa ei ollut rivejä")
    return rows


def _day(iso: str) -> str:
    d = datetime.date.fromisoformat(iso)
    return f"{d.day}.{d.month}."


def _level(n) -> str:
    return f"{n} ({LEVELS[n]})" if n in LEVELS else str(n)


def warnings_section(request, seen: dict, today: datetime.date) -> Section:
    """The countries whose travel warning level changed since the last report's day."""
    head = "## Matkustusvaroitusten muutokset\n\n"
    newest = _rows(request, WARNINGS, orderby="snapshot_date desc", select="snapshot_date", limit=1)
    if not newest:
        return Section(f"{head}- (historiassa ei ole vielä yhtään päivää)\n", True)
    day = newest[0]["snapshot_date"]
    old = (today - datetime.date.fromisoformat(day)).days > OLD_AFTER_DAYS
    late = f"- Huom: uusin tieto on päivältä {_day(day)}, eli kartta ei ole päivittynyt.\n" if old else ""
    before = seen.get("warnings_day")
    if before == day:
        return Section(f"{head}{late}- Uutta päivää ei ole edellisen raportin jälkeen.\n", True)
    then: list[dict] = []
    if before and before < day:
        then = _rows(request, WARNINGS, **{"from": before, "to": before, "select": "iso2,level", "limit": 1000})
    if not then:  # the first report, or a day the history no longer keeps: the day before the newest one
        prev = _rows(
            request,
            WARNINGS,
            filter=f"snapshot_date lt {day}",
            orderby="snapshot_date desc",
            select="snapshot_date",
            limit=1,
        )
        if not prev:
            return Section(
                f"{head}{late}- Historia alkoi {_day(day)} Muutokset näkyvät, kun toinen päivä on tallentunut.\n",
                True,
                {"warnings_day": day},
            )
        before = prev[0]["snapshot_date"]
        then = _rows(request, WARNINGS, **{"from": before, "to": before, "select": "iso2,level", "limit": 1000})
    now = _rows(request, WARNINGS, **{"from": day, "to": day, "select": "iso2,name_fi,level", "limit": 1000})
    was = {r["iso2"]: r["level"] for r in then}
    moved = [
        (r["name_fi"], was[r["iso2"]], r["level"]) for r in now if r["iso2"] in was and was[r["iso2"]] != r["level"]
    ]
    up = sorted((m for m in moved if m[2] > m[1]), key=lambda m: (-m[2], m[0]))
    down = sorted((m for m in moved if m[2] < m[1]), key=lambda m: (-m[2], m[0]))
    lines = [f"- **{name}**: taso nousi {_level(a)} → {_level(b)}" for name, a, b in up]
    lines += [f"- {name}: taso laski {_level(a)} → {_level(b)}" for name, a, b in down]
    span = f"{_day(before)} → {_day(day)}"
    body = "\n".join(lines) if lines else f"- Minkään maan taso ei muuttunut ({span})."
    tail = f"\n\nVertailu {span} [Varoituskartta]({MAP_URL})" if lines else ""
    return Section(f"{head}{late}{body}{tail}\n", True, {"warnings_day": day})


def _link(title: str, url: str | None) -> str:
    text = " ".join(str(title or "").split()).replace("[", "(").replace("]", ")")
    ok = isinstance(url, str) and url.startswith(("https://", "http://")) and not any(c in url for c in " ()<>\"'")
    return f"[{text}]({url})" if ok else text


def observations_section(request, seen: dict, now: datetime.datetime) -> Section:
    """The Competitor Watch observations saved since the last report."""
    head = "## Kiikarin uudet havainnot\n\n"
    since = seen.get("observations_at")
    if not since:
        since = (now.astimezone(datetime.UTC) - datetime.timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = _rows(request, OBSERVATIONS, filter=f"saved_at gt {since}", orderby="saved_at desc,date desc", limit=500)
    if not rows:
        return Section(f"{head}- Ei uusia havaintoja edellisen raportin jälkeen.\n", False)
    lines: list[str] = []
    topic = None
    for r in sorted(rows[:SHOWN], key=lambda r: str(r.get("topic") or "")):
        if r.get("topic") != topic:
            topic = r.get("topic")
            lines.append(f"{chr(10) if lines else ''}**{topic or 'Muu aihe'}**\n")
        lines.append(f"- {_day(r['date'])} {_link(r['title'], r.get('source'))}")
    more = f" Lisäksi {len(rows) - SHOWN} muuta." if len(rows) > SHOWN else ""
    lines.append(f"\nTekoäly on kirjoittanut otsikot.{more} [Kiikari]({WATCH_URL})")
    return Section(head + "\n".join(lines) + "\n", False, {"observations_at": max(str(r["saved_at"]) for r in rows)})


def sections(request, seen: dict | None, now: datetime.datetime) -> list[Section]:
    """Both sections, each on its own: one that fails says so in its place and the other still comes."""
    seen = seen if isinstance(seen, dict) else {}
    out: list[Section] = []
    for title, shareable, make in (
        ("Matkustusvaroitusten muutokset", True, lambda: warnings_section(request, seen, now.date())),
        ("Kiikarin uudet havainnot", False, lambda: observations_section(request, seen, now)),
    ):
        try:
            out.append(make())
        except Exception as exc:  # noqa: BLE001 — the mail still goes out and names what is missing
            print(f"[postman] morning section '{title}' failed: {exc!r}", file=sys.stderr)
            out.append(Section(f"## {title}\n\n- (tietoja ei saatu luettua: {exc})\n", shareable))
    return out
