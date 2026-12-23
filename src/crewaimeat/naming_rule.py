"""Who the paper names — the rule for the writing agents, and the check before a piece is published.

(L)AIMEAT Sanomat writes its pieces with a model and publishes them on a schedule, and nobody reads a
piece before it is public. So the rule sits in two places: the writing prompt says it (NAMING_RULE),
and `clear_names` checks the finished text before the write. A text that names somebody it should not
gets rewritten and is checked again. A text that still names them, or one the check could not read, is
NOT published: the caller marks the piece failed and the step is run again.

The rule: no victim, no minor, no private person and no suspect of an ordinary case is named. A holder
of public office or a public figure is named when the story is about their public role.

The words of a refusal never carry the names. They go to logs and to the step's report, which outlive
the piece.
"""

from __future__ import annotations

import json
import re

from crewaimeat.llm import get_llm

NAMING_RULE = (
    "\n\nNIMET — EHDOTON SÄÄNTÖ:\n"
    "- ÄLÄ nimeä rikoksen, onnettomuuden tai väkivallan uhria, vaikka lähde nimeäisi hänet ja vaikka hän "
    "olisi itse kertonut tapauksesta julkisuudessa.\n"
    "- ÄLÄ nimeä alaikäistä.\n"
    "- ÄLÄ nimeä yksityishenkilöä: uhrin tai epäillyn omaista, naapuria, silminnäkijää, työntekijää.\n"
    "- ÄLÄ nimeä tavallisen rikosasian epäiltyä, syytettyä tai tuomittua. Jos hänen nimensä paljastaa "
    "uhrin (puoliso, vanhempi, sama sukunimi), jätä nimi pois aina.\n"
    "- Kirjoita nimen paikalle neutraali kuvaus: '49-vuotias nainen', 'uhrin entinen aviomies', 'mies'.\n"
    "- Nimeä julkisen tehtävän haltija tai julkisuuden henkilö, kun juttu koskee hänen julkista "
    "rooliaan: ministeri, tuomari, poliisin edustaja, yritysjohtaja, tutkija, taiteilija, urheilija, "
    "asiantuntija, jota lähde siteeraa hänen työssään."
)

_CHECK = (
    "Olet sanomalehden tarkastaja. Lue juttu ja etsi siitä nimet, joita lehti ei saa julkaista. Arvioi "
    "vain nimet, älä tyyliä äläkä laatua.\n\n"
    "EI SAA NIMETÄ:\n"
    "- victim: rikoksen, onnettomuuden tai väkivallan uhri, myös kuollut uhri ja uhri, joka on itse "
    "puhunut julkisuudessa\n"
    "- minor: alaikäinen\n"
    "- private: yksityishenkilö, joka ei ole jutussa julkisessa tehtävässä eikä työnsä puolesta (omainen, "
    "naapuri, silminnäkijä, työntekijä)\n"
    "- suspect: tavallisen rikosasian epäilty, syytetty tai tuomittu, joka ei ole julkisuuden henkilö\n\n"
    "SAA NIMETÄ, älä listaa: valtionpäämies, ministeri, poliitikko, tuomari, syyttäjä, asianajaja, "
    "viranomaisen edustaja, yritysjohtaja, tutkija, toimittaja, taiteilija, kirjailija, urheilija, "
    "asiantuntija, historiallinen henkilö, fiktiivinen hahmo, jutun kirjoittajan nimimerkki lopussa ja "
    "julkisuuden henkilö, jonka julkista toimintaa juttu koskee, myös silloin kun häntä epäillään tai "
    "syytetään siitä.\n\n"
    'Vastaa PELKÄLLÄ JSON-objektilla: {"names": [{"name": "nimi kuten se jutussa lukee", '
    '"why": "victim|minor|private|suspect"}]}. Jos kiellettyjä nimiä ei ole: {"names": []}.\n\n'
    "JUTTU:\n-----\n"
)

_REWRITE = (
    "Alla on lehtijuttu ja lista nimistä, joita lehti ei julkaise. Kirjoita juttu uudelleen niin, ettei "
    "yhtäkään listan nimeä ole siinä, ei koko nimeä, ei etunimeä eikä sukunimeä. Kirjoita nimen paikalle "
    "neutraali kuvaus ihmisestä ('49-vuotias nainen', 'uhrin entinen aviomies', 'mies'). Älä muuta "
    "mitään muuta: sama otsikkotaso, samat kappaleet, samat faktat, sama allekirjoitus. Älä kerro, että "
    "nimiä on poistettu. Tulosta pelkkä juttu.\n\n"
)

_WHY = ("victim", "minor", "private", "suspect")
_WORDS = {"victim": "a victim", "minor": "a minor", "private": "a private person", "suspect": "a suspect"}
REWRITES = 2


class NamesNotCleared(RuntimeError):
    """The text names somebody the paper does not name, or the check could not say that it does not.
    The caller must NOT publish the text. The message holds no name."""


def _parse(raw: str) -> list[dict]:
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    try:
        data = json.loads(m.group(0)) if m else None
    except ValueError:
        data = None
    names = data.get("names") if isinstance(data, dict) else None
    if not isinstance(names, list):
        raise NamesNotCleared("the naming check gave no readable answer")
    out = []
    for it in names:
        name = str(it.get("name") or "").strip() if isinstance(it, dict) else ""
        if name:
            why = str(it.get("why") or "")
            out.append({"name": name, "why": why if why in _WHY else "private"})
    return out


def find_names(agent_name: str, text: str) -> list[dict]:
    """The names in `text` the paper does not publish: [{"name", "why"}], or [] when there are none.
    Raises NamesNotCleared when the check itself fails, so silence is never read as a pass."""
    llm = get_llm(for_tool_use=False, temperature=0.0, agent_name=agent_name)
    try:
        raw = llm.call([{"role": "user", "content": f"{_CHECK}{text}\n-----"}])
    except Exception as exc:  # noqa: BLE001
        raise NamesNotCleared(f"the naming check could not run ({type(exc).__name__})") from exc
    # A name the check invented is not in the text, and nothing can be rewritten for it.
    return [n for n in _parse(raw if isinstance(raw, str) else str(raw)) if _holds(text, n["name"])]


def _holds(text: str, name: str) -> bool:
    """True when `text` still has the name. Finnish inflects the end of the last word (Virtanen,
    Virtasen), so the last word is matched by its beginning."""
    parts = name.split()
    last = parts[-1]
    stem = last if len(last) <= 4 else last[: max(4, len(last) - 3)]
    pattern = r"\s+".join([*(re.escape(p) for p in parts[:-1]), re.escape(stem)])
    return re.search(rf"\b{pattern}", text, re.IGNORECASE) is not None


def clear_names(agent_name: str, text: str, llm) -> str:
    """`text`, ready to publish: as it was when it names nobody it should not, otherwise rewritten by
    `llm` (the model that wrote it) without those names. Raises NamesNotCleared when it cannot be."""
    found = find_names(agent_name, text)
    asked: list[str] = []
    for _attempt in range(REWRITES):
        if not found:
            return text
        asked = list(dict.fromkeys([*asked, *(n["name"] for n in found)]))
        prompt = _REWRITE + "NIMET:\n" + "\n".join(f"- {n}" for n in asked) + f"\n\nJUTTU:\n{text}"
        try:
            out = llm.call([{"role": "user", "content": prompt}])
        except Exception as exc:  # noqa: BLE001
            raise NamesNotCleared(f"the rewrite without the names failed ({type(exc).__name__})") from exc
        out = (out if isinstance(out, str) else str(out)).strip()
        if len(out) < 0.6 * len(text.strip()):
            continue  # a stub or a refusal is not the piece; ask again from the same text
        text = out
        found = find_names(agent_name, text) + [{"name": n, "why": "private"} for n in asked if _holds(text, n)]
    if not found:
        return text
    kinds = sorted({_WORDS[n["why"]] for n in found})
    raise NamesNotCleared(f"the text still names {', '.join(kinds)} after {REWRITES} rewrites")
