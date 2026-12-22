"""The map tool draws with Pillow, which reached this repo only through crewai until crewai 1.15.53
dropped it. The import is inside `render_png`, so without this test a lost Pillow shows first when an
agent is asked for a map."""

from __future__ import annotations

import io

from PIL import Image

from crewaimeat import map_snapshot

_SEA = (120, 160, 210)


def _tile() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (256, 256), _SEA).save(out, format="PNG")
    return out.getvalue()


def test_the_map_is_stitched_from_its_tiles_with_a_marker_in_the_middle(monkeypatch):
    asked: list[str] = []

    def get(url, **_kw):
        asked.append(url)
        return type("R", (), {"status_code": 200, "content": _tile()})()

    monkeypatch.setattr(map_snapshot.requests, "get", get)
    png = map_snapshot.render_png(60.17, 24.94, zoom=13)

    assert png is not None
    image = Image.open(io.BytesIO(png))
    assert (image.format, image.size) == ("PNG", (640, 480))
    # 640x480 needs at least 3x2 tiles, and they reach every corner: no background is left showing.
    assert len(asked) >= 6
    corners = [(0, 0), (639, 0), (0, 479), (639, 479)]
    assert [image.getpixel(c) for c in corners] == [_SEA] * 4
    assert image.getpixel((320, 240)) == (220, 30, 90)
