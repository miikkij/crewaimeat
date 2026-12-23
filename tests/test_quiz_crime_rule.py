"""The news quiz never asks about a violent or a sexual crime: the article, the prompt and the question."""

import json

from crewaimeat import features_pipeline as fp


def _q(text, explain="", options=None):
    return {
        "q": text,
        "options": options or ["yksi", "kaksi", "kolme", "neljä", "viisi"],
        "correct": [0],
        "explain": explain,
    }


def test_crime_questions_are_dropped():
    quiz = {
        "questions": [
            _q(
                "Mitkä väitteet tapauksesta pitävät paikkansa?",
                options=["Häntä kaupiteltiin seksiin verkossa", *"abcd"],
            ),
            _q("Mitä oikeus päätti maanantaina?", explain="Mies tuomittiin murhasta."),
            _q("Mitä raportti kertoo?", explain="Raportti kirjaa seksuaaliväkivallan tapauksia."),
            _q("Kuka voitti ottelun lauantaina?", explain="Aseman sinetöi 3–2-tappio."),
            _q("Mitä uutinen kertoo kirjailijasta?", explain="Kirjailijan itsemurha vuonna 1970."),
            _q("Montako ihmistä maanvyörymässä sai surmansa?"),
        ]
    }
    assert fp.drop_crime_questions(quiz) == 3
    assert [q["q"][:9] for q in quiz["questions"]] == ["Kuka voit", "Mitä uuti", "Montako i"]


def test_build_quiz_keeps_crime_articles_from_the_model(monkeypatch):
    arts = {
        "news.2026-12-23.evening.article.rikos": "Mies tuomittiin raiskauksesta.",
        "news.2026-12-23.evening.article.saa": "Aurinko paistoi koko päivän.",
        "news.2026-12-23.evening.article.urheilu": "Joukkue voitti 3–0.",
        "news.2026-12-23.evening.article.talous": "Työttömyys laski.",
    }
    seen, wrote = [], []

    class _LLM:
        def call(self, messages):
            seen.append(messages[0]["content"])
            qs = [_q(f"Mitä uutinen numero {i} kertoo?") for i in range(4)] + [_q("Kuka teki murhan Turussa?")]
            return json.dumps({"title": "Päivän uutisvisa", "questions": qs})

    def _call(agent, tool, payload):
        if tool == "aimeat_memory_list":
            return {"items": [{"key": k} for k in arts]}
        if tool == "aimeat_memory_write":
            wrote.append(payload)
        return {"ok": True}

    monkeypatch.setattr(fp, "_aimeat_call", _call)
    monkeypatch.setattr(fp, "get_llm", lambda **k: _LLM())
    monkeypatch.setattr(fp, "resolved_model", lambda llm: "m")
    monkeypatch.setattr(fp, "resolved_provider", lambda: "p")
    monkeypatch.setattr("crewaimeat.memory_tools.owner_scope_values", lambda agent, keys: {k: arts[k] for k in keys})

    assert fp._build_quiz("daily-features-writer", "2026-12-23", "evening") == "quiz=4Q"
    assert "raiskauksesta" not in seen[0] and "Aurinko" in seen[0]
    assert "ÄLÄ tee kysymystä väkivaltarikoksesta" in seen[0]
    assert not any("murhan" in q["q"] for q in wrote[0]["value"]["questions"])


def test_published_quizzes_are_cleaned(monkeypatch):
    store = {}

    def _call(agent, tool, payload):
        if tool == "aimeat_memory_read":
            if not store:
                store[payload["key"]] = {"questions": [_q("Kuka teki murhan Turussa?"), _q("Kuka voitti ottelun?")]}
            return {"value": store.get(payload["key"])}
        store[payload["key"]] = payload["value"]
        return {"ok": True}

    monkeypatch.setattr(fp, "_aimeat_call", _call)
    assert fp.clean_published_quizzes("daily-features-writer") == 1
    assert [q["q"] for v in store.values() for q in v["questions"]] == ["Kuka voitti ottelun?"]
    assert fp.clean_published_quizzes("daily-features-writer") == 0
