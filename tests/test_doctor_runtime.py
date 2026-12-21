"""`crewaimeat doctor --runtime`: the form a runtime image runs as its smoke test (suositus 06, 2026-12-21).

The image carries `src/`, the lock and only the crews it ships (aimeat-commercial ops/crew-image-build.sh),
not `skills/` and not `doctor-baseline.json`. Plain `doctor` there failed on a skill a pipeline in the
package names for a crew the image does not carry. `--runtime` judges the shipped crews only and leaves
the route conformance of main's own code to CI.
"""

from __future__ import annotations

from pathlib import Path

from crewaimeat.doctor import cli


def _image_root(tmp_path: Path) -> Path:
    (tmp_path / "crews").mkdir()
    (tmp_path / "crews" / "shipped_crew.py").write_text(
        'AGENT_NAME = "shipped"\nLLM_PROFILE = "coding"\nTOOLS = []\n\n\ndef build_domain(ctx):\n    return [], []\n\n\ndef run():\n    pass\n',
        encoding="utf-8",
    )
    pkg = tmp_path / "src" / "crewaimeat"
    pkg.mkdir(parents=True)
    # A pipeline of a crew the image does not ship, naming a skill that is not in the image.
    (pkg / "other_pipeline.py").write_text(
        'EDITORIAL = "house-voice"\nBODY = skill_body(EDITORIAL)\n', encoding="utf-8"
    )
    return tmp_path


def _rules(report) -> set[str]:
    return {f.rule for f in report.findings}


def test_the_full_doctor_finds_the_missing_skill_of_a_crew_that_is_not_shipped(tmp_path):
    report = cli.run(_image_root(tmp_path))
    assert "registry.skill.missing" in _rules(report)
    assert "conformance" in report.lenses_run


def test_the_runtime_form_judges_only_the_shipped_crews_and_skips_conformance(tmp_path):
    report = cli.run(_image_root(tmp_path), runtime=True)
    assert "registry.skill.missing" not in _rules(report)
    assert "conformance" not in report.lenses_run and "conformance" in report.lenses_skipped


def test_the_runtime_form_still_fails_a_shipped_crew_that_names_a_missing_skill(tmp_path):
    root = _image_root(tmp_path)
    (root / "crews" / "shipped_crew.py").write_text(
        'AGENT_NAME = "shipped"\nLLM_PROFILE = "coding"\nTOOLS = []\nSKILLS = ["not-here"]\n\n\n'
        "def build_domain(ctx):\n    return [], []\n\n\ndef run():\n    pass\n\n\nspec = dict(skills=SKILLS)\n",
        encoding="utf-8",
    )
    assert "registry.skill.missing" in _rules(cli.run(root, runtime=True))


def test_the_runtime_flag_reaches_the_command_line(tmp_path, capsys):
    assert cli.main(["--runtime", "--root", str(_image_root(tmp_path))]) == 0
    assert "conformance' SKIPPED" in capsys.readouterr().out
