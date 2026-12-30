"""The wheel can be built: no file of the package folder is named a second time.

Until 2026-12-30 pyproject's force-include named aimeatagency/static, which the package folder already
brings. hatchling refuses two files at one path, so `uv build` and a plain `pip install` of the repository
failed, and nothing saw it because every checkout here is an editable install.
"""

from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parents[1]


def test_no_package_file_is_force_included_again():
    wheel = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]["build"]["targets"][
        "wheel"
    ]
    for source in wheel.get("force-include", {}):
        assert not any(Path(source).is_relative_to(p) for p in wheel["packages"]), source


def test_the_cockpit_page_is_in_the_package_folder():
    assert (ROOT / "src/crewaimeat/aimeatagency/static/index.html").is_file()
