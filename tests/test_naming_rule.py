"""No victim, minor, private person or suspect is named: the prompt, the check, the rewrite and the stop."""

import json

import pytest

from crewaimeat import editorial_pipeline as ep
from crewaimeat import naming_rule as nr
from crewaimeat import write_pipeline as wp

STORY = (
    "**Etsintä jatkuu Virtasen tapauksessa**\n\nAino Virtanen, 49, huumattiin kotonaan. Aino Virtasen entinen "
    "mies tuomittiin maanantaina. Ministeri Pekka Puro lupasi lisää rahaa poliisille.\n\n" + "Taustaa. " * 40
)
CLEAN = STORY.replace("Virtasen tapauksessa", "raiskausvyyhdessä").replace("Aino Virtanen, 49,", "49-vuotias nainen")
CLEAN = CLEAN.replace("Aino Virtasen entinen", "Uhrin entinen")


class _LLM:
    """Answers the calls in order; the last answer repeats."""

    def __init__(self, *answers):
        self.answers, self.seen = list(answers), []

    def call(self, messages):
        self.seen.append(messages[0]["content"])
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def _names(*names):
    return json.dumps({"names": [{"name": n, "why": "victim"} for n in names]})


def _checker(monkeypatch, *answers):
    llm = _LLM(*answers)
    monkeypatch.setattr(nr, "get_llm", lambda **_k: llm)
    return llm


def test_a_text_that_names_nobody_is_published_as_it_is(monkeypatch):
    _checker(monkeypatch, _names())
    writer = _LLM("never called")
    assert nr.clear_names("news-writer", CLEAN, writer) == CLEAN
    assert writer.seen == []


def test_a_named_victim_is_written_out(monkeypatch):
    _checker(monkeypatch, _names("Aino Virtanen"), _names())
    writer = _LLM(CLEAN)
    out = nr.clear_names("news-writer", STORY, writer)
    assert "Virta" not in out and "Pekka Puro" in out
    assert "- Aino Virtanen" in writer.seen[0]


def test_an_inflected_name_left_behind_is_seen_without_the_model(monkeypatch):
    """The second check says the text is clean, and "Aino Virtasen" is still in it."""
    half = STORY.replace("Aino Virtanen, 49,", "49-vuotias nainen")
    _checker(monkeypatch, _names("Aino Virtanen"), _names())
    with pytest.raises(nr.NamesNotCleared) as exc:
        nr.clear_names("news-writer", STORY, _LLM(half))
    assert "Virta" not in str(exc.value) and "Aino" not in str(exc.value)


def test_a_stub_is_not_taken_as_the_rewritten_piece(monkeypatch):
    _checker(monkeypatch, _names("Aino Virtanen"), _names())
    assert nr.clear_names("news-writer", STORY, _LLM("En voi auttaa.", CLEAN)) == CLEAN.strip()


@pytest.mark.parametrize("answer", ["", "Ei nimiä.", '{"ok": true}', "{broken"])
def test_an_unreadable_check_is_never_a_pass(monkeypatch, answer):
    _checker(monkeypatch, answer)
    with pytest.raises(nr.NamesNotCleared):
        nr.clear_names("news-writer", CLEAN, _LLM(CLEAN))


def _desk(monkeypatch, writer):
    published = {}
    monkeypatch.setattr(wp, "get_llm", lambda **_k: writer)
    monkeypatch.setattr(wp, "resolved_model", lambda _l: "m")
    monkeypatch.setattr(wp, "resolved_provider", lambda: "p")
    monkeypatch.setattr("crewaimeat.pipeline_memory.open_store", lambda _a: None)
    monkeypatch.setattr(wp, "_read_edition_raw", lambda *a, **k: {"paivankohtaiset": [{"content": "x" * 300}]})
    monkeypatch.setattr(wp, "_publish_article", lambda _a, _d, _e, cat, art, **k: published.update({cat: art}) or True)
    return published


def test_the_desk_publishes_the_text_without_the_name(monkeypatch):
    writer = _LLM(STORY, CLEAN)
    published = _desk(monkeypatch, writer)
    _checker(monkeypatch, _names("Aino Virtanen"), _names())
    wp.write_edition_articles("news-writer", "2026-12-24", "evening", ["paivankohtaiset"])
    assert "Virta" not in published["paivankohtaiset"]
    assert "ÄLÄ nimeä rikoksen, onnettomuuden tai väkivallan uhria" in writer.seen[0]


def test_the_desk_publishes_nothing_when_the_name_stays(monkeypatch):
    published = _desk(monkeypatch, _LLM(STORY))
    _checker(monkeypatch, _names("Aino Virtanen"))
    with pytest.raises(wp.WriteIncomplete) as exc:
        wp.write_edition_articles("news-writer", "2026-12-24", "evening", ["paivankohtaiset"])
    assert published == {}
    assert "NOT PUBLISHED" in exc.value.report and "Virta" not in exc.value.report


@pytest.mark.parametrize(("second", "stored"), [(_names(), True), (_names("Aino Virtanen"), False)])
def test_the_column_is_checked_and_the_index_is_built_anyway(monkeypatch, second, stored):
    wrote, indexed = [], []

    class _Tool:
        name = "index_frontpage_auto"

        def run(self, **k):
            indexed.append(k)
            return "OK"

    def _call(_agent, tool, payload):
        if tool == "aimeat_memory_list":
            return {"items": [{"key": "news.2026-12-24.evening.article.talous"}]}
        if tool == "aimeat_memory_write":
            wrote.append(payload)
        return {"value": "Otsikko\n\nteksti"}

    column, clean = STORY + "\n" + STORY, CLEAN + "\n" + CLEAN
    llm = _LLM("english " * 100, column, clean if stored else column)
    monkeypatch.setattr(ep, "_aimeat_call", _call)
    monkeypatch.setattr(ep, "get_llm", lambda **_k: llm)
    monkeypatch.setattr(ep, "resolved_model", lambda _l: "m")
    monkeypatch.setattr(ep, "resolved_provider", lambda: "p")
    monkeypatch.setattr(ep, "make_memory_tools", lambda _a: [_Tool()])
    monkeypatch.setattr("crewaimeat.pipeline_memory.open_store", lambda _a: None)
    _checker(monkeypatch, _names("Aino Virtanen"), second)

    report = ep._build_editorial_and_index("editorial-writer", "2026-12-24", "evening")
    assert indexed and bool(wrote) is stored
    assert report.startswith("editorial written" if stored else "NOT_PUBLISHED")
    assert "Virta" not in report and "Virta" not in json.dumps(wrote, ensure_ascii=False)


def test_the_column_s_craft_says_the_rule():
    assert "Never name a victim" in ep.prompt_en()
