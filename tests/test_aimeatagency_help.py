"""The help and the look of the desktop app's page (the owner, 2026-12-23: not everybody knows these things)."""

import re
from pathlib import Path

import pytest

from crewaimeat.aimeatagency import engine, store

PAGE = (Path(store.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")


def _script_entries(lang):
    js = PAGE[PAGE.index("const HELP = {") : PAGE.index("const EXAMPLES")]
    part = js[js.index(" fi:[") : js.index(" en:[")] if lang == "fi" else js[js.index(" en:[") :]
    return dict(re.findall(r'^\s+(\w+):\["([^"]+)","', part, re.M))


def test_every_question_mark_opens_an_entry_in_both_languages():
    fi, en = _script_entries("fi"), _script_entries("en")
    assert set(fi) == set(en) and len(fi) > 15
    asked = set(re.findall(r'\bq\("(\w+)"\)', PAGE))
    assert asked and asked <= set(fi), asked - set(fi)


def test_an_answer_is_short_and_says_nothing_only_a_programmer_knows():
    js = PAGE[PAGE.index("const HELP = {") : PAGE.index("const EXAMPLES")]
    answers = re.findall(r'^\s+\w+:\["[^"]+","([^"]+)"', js, re.M)
    assert len(answers) > 30
    for a in answers:
        assert len(a) < 420, a
        for word in ("daemon", "connector", "liitin", "JSON", "instance", "instanssi", "scope", "localhost"):
            assert word.lower() not in a.lower(), (word, a)


def test_an_example_has_a_name_the_app_takes():
    js = PAGE[PAGE.index("const EXAMPLES") : PAGE.index("const qs = new URLSearchParams")]
    rows = re.findall(r'\["([^"]+)","([^"]+)","([^"]+)"\]', js)
    assert len(rows) == 5
    for _title, name, _text in rows:
        assert store.tidy_name(name) == name and store.check_agent_name(name) == name


def _luminance(colour):
    parts = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in parts)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


@pytest.mark.parametrize("look", ["light", "dark"])
def test_words_and_states_are_readable_in_both_looks(look):
    css = PAGE[PAGE.index(":root{") : PAGE.index("*{box-sizing")]
    light, dark = css.split(':root[data-theme="dark"]')
    colours = dict(re.findall(r"--([\w-]+):\s*(#[0-9a-f]{6})", light))
    if look == "dark":
        colours |= dict(re.findall(r"--([\w-]+):\s*(#[0-9a-f]{6})", dark))
    for word in ("ink", "muted", "accent", "ok", "warn", "err"):
        for ground in ("panel", "bg", "soft"):
            a, b = sorted((_luminance(colours[word]), _luminance(colours[ground])), reverse=True)
            assert (a + 0.05) / (b + 0.05) >= 4.5, (look, word, ground)


def test_the_look_is_decided_before_the_page_is_drawn():
    assert PAGE.index("dataset.theme =") < PAGE.index("<style>")


def test_no_child_sends_crewais_own_telemetry(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMEAT_AGENCY_DATA", str(tmp_path))
    env = engine.child_env()
    for var in ("CREWAI_DISABLE_TELEMETRY", "OTEL_SDK_DISABLED", "CREWAI_DISABLE_TRACKING"):
        assert env[var] == "true"


def test_todays_news_is_read_from_the_news_feeds_and_not_searched():
    """The writer of new agents picks from this menu; without `news` in it every news agent got `web`."""
    from crewaimeat import crew_def, forge_catalog

    offered = {c.id for c in forge_catalog.CATALOG}
    assert "news" in offered and offered <= set(crew_def.TOOL_REGISTRY)
    from crewaimeat.aimeatagency import author

    for words in author._TOOL_WORDS.values():
        assert offered <= set(words), offered - set(words)
