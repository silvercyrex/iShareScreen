"""HPG fork: the browser's video decode errors reach the stats log line as a
number (the gateway keeps only fixed-format lines, never page text)."""
from __future__ import annotations

from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1]
        / "src/isharescreen/frontend/wt/static/index.html").read_text()
SERVER = (Path(__file__).resolve().parents[1]
          / "src/isharescreen/frontend/wt/server.py").read_text()


def test_page_sends_the_decode_error_count():
    assert "video_decode_err: decodeErrCount" in PAGE


def test_bridge_logs_it_as_a_number_only():
    from isharescreen.frontend.wt.server import _int_or_zero
    assert 'raw_dy=%s verr=%d"' in SERVER
    assert '_int_or_zero(msg.get("video_decode_err"))' in SERVER
    assert _int_or_zero(7) == 7 and _int_or_zero("3") == 3
    for junk in (None, "x<script>", float("inf"), float("nan"), [1]):
        assert _int_or_zero(junk) == 0
