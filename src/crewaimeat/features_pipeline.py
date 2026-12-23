"""DETERMINISTIC evening features — koodaus + prompt-niksi + matikka + news quiz, all via direct grok.

The daily-features crew skipped tasks (koodaus/matikka came up empty). Here each piece is a direct grok call
in a code loop, and the quiz JSON is parsed + validated before it is stored — so nothing is silently dropped.
"""

from __future__ import annotations

import json
import re
import sys

from aimeat_crewai.provenance import HumanInvolvement, Level, Method, declare

from crewaimeat.aimeat_crew import _aimeat_call
from crewaimeat.edition_status import step_status
from crewaimeat.llm import get_llm, resolved_model, resolved_provider
from crewaimeat.prose_style import FINNISH_NATIVE_STYLE

_TIDBITS = {
    "koodaus": (
        "PÄIVÄN KOODAUSOSIO — yksi näppärä, itsenäinen ohjelmointivinkki (kikka, kuvio tai sudenkuoppa) "
        "lyhyellä oikealla ```koodi```-lohkolla ja 2-4 lauseen suomenkielisellä selityksellä. "
        "Allekirjoita '— Koodi-Kalle'."
    ),
    "prompt-niksi": (
        "PROMPT-NIKSINURKKA — yksi käytännön prompt-engineering-vinkki jonka lukija voi käyttää "
        "tänään, 3-5 lausetta suomeksi + lyhyt esimerkkikehote. Allekirjoita '— Prompt-Pia'."
    ),
    "matikka": (
        "MATEMATIIKKAHETKI — yksi ihastuttava matemaattinen uteliaisuus, pulma tai elegantti fakta, "
        "selkeä suomenkielinen selitys JA vastaus (piilota vastaus loppuun riville 'Vastaus:'). "
        "Allekirjoita '— Matikka-Make'."
    ),
}
_QUIZ_EXCL = {"koodaus", "prompt-niksi", "matikka"}
# The quiz never makes a game of a violent or a sexual crime. Three places hold the rule: an article whose
# excerpt tells of one never reaches the prompt, the prompt says it, and a question that still does is
# dropped. The newspaper app (laimeatsanomat.html) draws the quiz through the same word list.
_CRIME = re.compile(
    r"raiska|seksuaali\S*(?:rik|väki|ahdist|hyväks)|seksirik|hyväksikäyt|ahdistel|insesti|pedofi|seksikau"
    r"|kaupitel\S* seksi|seksiä verkossa|ihmiskau|(?<!itse)murha|tappoi|tappanee|tappami"
    r"|tapettiin|tapetut?\b|tappo(?:a|n|ja|jen)?\b"
    r"|tapon\b|henkirik|surmas|surmat|surman(?!sa)|surmatyö|puukot|ampumistap|ampumisväl"
    r"|ammuske|ampuja|joukkoampu|pahoinpi|väkival|kidnap|siepattiin|sieppau|panttivan|kidut"
    r"|silpo|kurist|huumattiin|ryöst|terrori-?isk|terrorism",
    re.IGNORECASE,
)


def build_features(agent_name: str, date: str, edition: str) -> str:
    # SECTION MEMORY (anti-repetition): the tidbit briefs are CONSTANT prompts, so over weeks the model
    # converges on retelling the same tips/facts. Deterministic loop: generate -> semantic dedup-check
    # against everything this section has published -> ONE retry with the near-duplicate shown as a
    # negative example -> publish regardless (the paper ships; a repeat is logged, never a hole).
    from crewaimeat.pipeline_memory import open_store

    store = open_store(agent_name)
    llm = get_llm(for_tool_use=False, temperature=0.7, agent_name=agent_name)
    lines = []
    for cat, brief in _TIDBITS.items():
        content = "Kirjoita markdownina: " + brief + FINNISH_NATIVE_STYLE
        out = llm.call([{"role": "user", "content": content}])
        out = out if isinstance(out, str) else str(out)
        if len(out.strip()) < 80:  # hiccup → retry once
            out = llm.call([{"role": "user", "content": content}])
            out = out if isinstance(out, str) else str(out)
        if store:
            # 0.83 (not the 0.87 default): tidbits are short, so a same-tip-other-words rerun scores a
            # touch lower than long-form near-duplicates do.
            dup = store.dedup_check(out, threshold=0.83, category=cat)
            if dup.is_dup:
                print(
                    f"[features] {cat}: near-duplicate of a past item (score {dup.best_score:.2f}) — retrying "
                    f"with the old item as a negative example",
                    file=sys.stderr,
                )
                retry = (
                    content
                    + "\n\nHUOM: Olet JO julkaissut tämän aiemmin:\n---\n"
                    + dup.best_content[:600]
                    + "\n---\nKirjoita SELVÄSTI ERI aihe tai vinkki — ei samaa asiaa eri sanoin."
                )
                out2 = llm.call([{"role": "user", "content": retry}])
                out2 = out2 if isinstance(out2, str) else str(out2)
                if len(out2.strip()) >= 80:
                    out = out2
                    still = store.dedup_check(out, threshold=0.83, category=cat)
                    if still.is_dup:
                        print(
                            f"[features] {cat}: STILL similar after retry (score {still.best_score:.2f}) — "
                            f"publishing anyway (logged, no hole in the paper)",
                            file=sys.stderr,
                        )
        # PROVENANCE: a feature tidbit is invented by the model outright — no outside material to
        # recombine, so AI_GENERATED rather than SYNTHESIZED, and no `sources` to cite. This matches
        # what the node would infer anyway, but declaring it makes the paper the ATTESTOR of a fact it
        # actually knows (stampedBy: principal) and names the model, instead of leaving an inference.
        _aimeat_call(
            agent_name,
            "aimeat_memory_write",
            {
                "key": f"news.{date}.{edition}.article.{cat}",
                "value": out,
                "visibility": "public",
                "ai_provenance": declare(
                    Level.AI_GENERATED,
                    method=Method.FULLY_GENERATED,
                    human_involvement=HumanInvolvement.NONE,
                    model=resolved_model(llm),
                    provider=resolved_provider(),
                ),
            },
        )
        if store:
            store.remember(out, source="tidbit", metadata={"date": date, "edition": edition, "category": cat})
        lines.append(f"{cat}={len(out)}c")

    lines.append(build_quiz(agent_name, date, edition))
    return "features: " + ", ".join(lines)


_MIN_QUIZ_ARTICLES = 3  # below this the quiz is SKIPPED, never fabricated
_TEMPLATE_OPTIONS = ["a", "b", "c", "d", "e"]  # the prompt's example echoed back = garbage


def _valid_quiz(quiz: dict) -> str | None:
    """Structural validation. Returns an error string, or None when the quiz is sound."""
    qs = quiz.get("questions")
    if not isinstance(qs, list) or len(qs) < 3:
        return f"only {len(qs) if isinstance(qs, list) else 0} questions"
    for i, q in enumerate(qs):
        text = (q.get("q") or "").strip()
        opts = q.get("options")
        correct = q.get("correct")
        if len(text) < 10 or "ei artikkele" in text.lower():
            return f"question {i + 1} is placeholder/too short: {text[:40]!r}"
        if not isinstance(opts, list) or len(opts) != 5 or [str(o).strip().lower() for o in opts] == _TEMPLATE_OPTIONS:
            return f"question {i + 1} has invalid/template options"
        if not isinstance(correct, list) or not correct or not all(isinstance(c, int) and 0 <= c < 5 for c in correct):
            return f"question {i + 1} has invalid correct indices"
    return None


def _tells_of_crime(q: dict) -> bool:
    return bool(_CRIME.search(" ".join(str(x) for x in [q.get("q"), q.get("explain"), *(q.get("options") or [])])))


def drop_crime_questions(quiz: dict) -> int:
    """Drop the questions that tell of a violent or a sexual crime. Returns how many went."""
    qs = quiz.get("questions")
    if not isinstance(qs, list):
        return 0
    kept = [q for q in qs if not (isinstance(q, dict) and _tells_of_crime(q))]
    quiz["questions"] = kept
    return len(qs) - len(kept)


def clean_published_quizzes(agent_name: str, *, days: int = 7) -> int:
    """Take such questions out of the quizzes already published in the last `days` evening editions,
    today's and tomorrow's included. Returns how many questions went."""
    import datetime
    from zoneinfo import ZoneInfo

    gone = 0
    day = datetime.datetime.now(ZoneInfo("Europe/Helsinki")).date() + datetime.timedelta(days=1)
    for back in range(days + 1):
        key = f"news.{(day - datetime.timedelta(days=back)).isoformat()}.evening.quiz"
        rec = _aimeat_call(agent_name, "aimeat_memory_read", {"key": key})
        quiz = rec.get("value") if isinstance(rec, dict) else None
        if not isinstance(quiz, dict) or not (n := drop_crime_questions(quiz)):
            continue
        # The questions that stay are the same text, so the record keeps saying how it was made.
        prov = declare(Level.SYNTHESIZED, method=Method.SYNTHESIZED, human_involvement=HumanInvolvement.NONE)
        payload = {"key": key, "value": quiz, "visibility": "public", "ai_provenance": prov}
        if _aimeat_call(agent_name, "aimeat_memory_write", payload) is not None:
            gone += n
    return gone


def build_quiz(agent_name: str, date: str, edition: str) -> str:
    """The news quiz from the day's articles — SKIPPED loudly when articles aren't readable yet
    (the 17:45 schedule can race the 17:25 writers); a retry guard re-calls this until they are.
    A failed/skipped build never writes, so an existing good quiz is never clobbered."""
    with step_status(agent_name, date, edition, "features") as st:
        report = _build_quiz(agent_name, date, edition)
        # This stage says "no" by RETURNING, not by raising — a skipped quiz is a correct refusal to
        # fabricate, but it is not a finished step, and the status record must not round it up to one.
        if "SKIPPED" in report or "FAILED" in report:
            st.fail()
        return report


def _build_quiz(agent_name: str, date: str, edition: str) -> str:
    from crewaimeat.memory_tools import owner_scope_values

    arts = []
    r = _aimeat_call(
        agent_name, "aimeat_memory_list", {"owner_scope": True, "prefix": f"news.{date}.{edition}.article."}
    )
    keys = [
        k
        for it in ((r or {}).get("items") or [])
        if (k := it.get("key", "")) and k.rsplit(".", 1)[-1] not in _QUIZ_EXCL
    ]
    # The listing names the keys; the values come from a read, and that read needs `owner_scope` — the
    # SAME scope the listing above asks for. There used to be a fallback read here without it, which
    # answers nothing for a key the owner scope holds: on 2026-09-04 all 21 articles of a finished
    # edition were present and this loop saw none of them, so the quiz refused a whole paper as
    # "0 readable articles". A refusal that cannot tell an empty edition from an unreadable one is
    # not a safe refusal.
    for key, v in owner_scope_values(agent_name, keys).items():
        if isinstance(v, str) and v.strip() and not _CRIME.search(v[:500]):
            arts.append(f"[{key.rsplit('.', 1)[-1]}] {v[:500]}")
    if len(arts) < _MIN_QUIZ_ARTICLES:
        print(
            f"[{agent_name}] quiz SKIPPED: only {len(arts)} readable articles for {date} {edition} "
            f"(writers still running or read lag) — will not fabricate",
            file=sys.stderr,
        )
        return f"quiz=SKIPPED({len(arts)} articles)"
    llm = get_llm(for_tool_use=False, temperature=0.7, agent_name=agent_name)
    quiz_prompt = (
        "Rakenna PÄIVÄN UUTISVISA näistä uutisartikkeleista. TASAN 5 kysymystä, kukin 5 vaihtoehtoa, yksi TAI "
        "useampi oikein. Perusta kysymykset VAIN siihen mitä artikkelit sanovat. Palauta VAIN JSON (ei muuta):\n"
        f'{{"title":"Päivän uutisvisa","date":"{date}","edition":"{edition}","questions":'
        '[{"q":"...","options":["a","b","c","d","e"],"correct":[0,2],"explain":"..."}]}\n'
        "questions-listassa TASAN 5 alkiota. correct = 0-pohjaiset numeeriset indeksit. options = OIKEAT "
        "vastausvaihtoehdot tekstinä (esimerkin a-e ovat vain paikanvaraajia).\n"
        "ÄLÄ tee kysymystä väkivaltarikoksesta tai seksuaalirikoksesta, äläkä nimeä sellaisen uhria.\n\nUUTISET:\n"
        + "\n\n".join(arts)
    )
    for attempt in (1, 2):
        out = llm.call([{"role": "user", "content": quiz_prompt}])
        out = out if isinstance(out, str) else str(out)
        try:
            m = re.search(r"\{.*\}", out.strip().strip("`"), re.S)
            quiz = json.loads(m.group(0))
        except Exception as e:  # noqa: BLE001
            if attempt == 2:
                return f"quiz=FAILED({type(e).__name__})"
            continue
        dropped = drop_crime_questions(quiz)
        if dropped:
            print(
                f"[{agent_name}] quiz: {dropped} question(s) about a violent or sexual crime dropped", file=sys.stderr
            )
        err = _valid_quiz(quiz)
        if err is None:
            # PROVENANCE: the quiz is written FROM the day's own articles, so it recombines real
            # material — SYNTHESIZED. Its inputs are internal article keys, so there is no URL a
            # reader could follow and no honest `sources` list to attach.
            _aimeat_call(
                agent_name,
                "aimeat_memory_write",
                {
                    "key": f"news.{date}.{edition}.quiz",
                    "value": quiz,
                    "visibility": "public",
                    "ai_provenance": declare(
                        Level.SYNTHESIZED,
                        method=Method.SYNTHESIZED,
                        human_involvement=HumanInvolvement.NONE,
                        model=resolved_model(llm),
                        provider=resolved_provider(),
                    ),
                },
            )
            return f"quiz={len(quiz['questions'])}Q"
        if attempt == 2:
            return f"quiz=FAILED({err})"
    return "quiz=FAILED(unreachable)"


def make_features_tools(agent_name: str) -> list:
    from crewai.tools import tool

    @tool("write_features")
    def write_features(date: str, edition: str) -> str:
        """Deterministically write the evening features — koodaus, prompt-niksi, matikka (each a direct grok
        call) AND the news quiz (validated JSON built from the day's news articles). Call ONCE with the
        resolved date+edition. The loop runs in code, so no feature is skipped. Returns a report."""
        return build_features(agent_name, (date or "").strip(), (edition or "").strip())

    write_features.cache_function = lambda *_a, **_k: False
    return [write_features]
