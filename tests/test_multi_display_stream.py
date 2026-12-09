"""HPG fork: a Mac with two screens, shared as it is, streams only its main
screen while its layout and pointer space cover both. WS1906: the left screen
at 0,0, the main one at 2560,0, one 2560x1440 stream of the main screen; the
viewer showed it at 0,0 of a 5120x1440 canvas (right half black) and every
click landed one screen to the left."""
from __future__ import annotations

import logging
import struct
import types

from isharescreen.proxy.input import InputController
from isharescreen.proxy.media.avc_nalu import avc_sps_size
from isharescreen.proxy.protocol.rfb import DisplayRect, parse_apple_display_layout
from isharescreen.proxy.session import Session

MAIN, LEFT = 722494358, 722473620
# WS1906's SPS (2560x1440), M2's (1920x1080 after cropping), MoneyWorks' (1280x1024).
SPS_2560 = bytes.fromhex("27640029ac1316500a002d6c01b860100f606000bb80002ee0bdef8280")
SPS_M2 = bytes.fromhex("2764002aac1314501e0089f966e181a02040")
SPS_MW = bytes.fromhex("27640029ac131650140081b006e180403d818002ee0000bb82f7be0a")


def _layout(backing, displays) -> bytes:
    """A 0x451 payload. displays: (id, point (x, y), pixel (x, y), (w, h))."""
    bw, bh = backing
    out = struct.pack(">HHHHHIIH", 1, bw, bh, bw, bh, 0xFFFFFFFF, 0, len(displays))
    for did, (vx, vy), (px, py), (w, h) in displays:
        out += struct.pack(">ddI", 1.0, 1.0, did)
        out += struct.pack(">hhhh", vy, vx, vy + h, vx + w)
        out += struct.pack(">hhhh", py, px, py + h, px + w)
        out += b"\0" * 20
    return out


WS1906 = _layout((5120, 1440), [
    (MAIN, (0, 0), (2560, 0), (2560, 1440)),
    (LEFT, (-2560, 0), (0, 0), (2560, 1440)),
])
ABOVE = _layout((2560, 2880), [
    (MAIN, (0, 0), (0, 1440), (2560, 1440)),
    (LEFT, (0, -1440), (0, 0), (2560, 1440)),
])


class _Sock:
    def __init__(self):
        self.sent = []

    def sendall(self, data):
        self.sent.append(bytes(data))


def _session(layout: bytes, sps: bytes = SPS_2560, *, curtain=False, alt=False):
    s = Session.__new__(Session)
    bw, bh, rects = parse_apple_display_layout(layout)
    s._runtime_canvas_w, s._runtime_canvas_h = bw, bh
    s._display_rects = rects
    w, h = avc_sps_size(sps)
    s._negotiation = types.SimpleNamespace(canvas_width=w, canvas_height=h)
    s._avc_cfg_sps = sps
    s._config = types.SimpleNamespace(curtain=curtain, alt_session=alt)
    s._input = InputController(_Sock(), None, server_width=w, server_height=h)
    s._sync_input_mapping()
    return s


def _click(s, x, y):
    s._input.pointer_event(1, x, y)
    _t, _b, px, py = struct.unpack(">BBHH", s._input._sock.sent[-1])
    return px, py


def test_sps_size_reads_real_macs():
    assert avc_sps_size(SPS_2560) == (2560, 1440)
    assert avc_sps_size(SPS_M2) == (1920, 1080)       # 1088 coded, cropped
    assert avc_sps_size(SPS_MW) == (1280, 1024)
    assert avc_sps_size(b"\x68\x00\x00\x00") is None   # not an SPS


def test_layout_with_a_screen_left_of_main():
    bw, bh, rects = parse_apple_display_layout(WS1906)
    assert (bw, bh) == (5120, 1440)
    assert rects == [DisplayRect(MAIN, 2560, 0, 2560, 1440, main=True),
                     DisplayRect(LEFT, 0, 0, 2560, 1440, main=False)]


def test_layout_with_a_screen_above_main_and_main_listed_second():
    layout = _layout((2560, 2880), [
        (LEFT, (0, -1440), (0, 0), (2560, 1440)),
        (MAIN, (0, 0), (0, 1440), (2560, 1440)),
    ])
    rects = parse_apple_display_layout(layout)[2]
    assert [(r.display_id, r.y, r.main) for r in rects] == [(LEFT, 0, False), (MAIN, 1440, True)]


def test_negative_pixel_rects_are_moved_to_zero():
    layout = _layout((5120, 1440), [
        (MAIN, (0, 0), (0, 0), (2560, 1440)),
        (LEFT, (-2560, 0), (-2560, 0), (2560, 1440)),
    ])
    rects = parse_apple_display_layout(layout)[2]
    assert [(r.display_id, r.x, r.main) for r in rects] == [(MAIN, 2560, True), (LEFT, 0, False)]


def test_point_rects_without_negatives_take_the_first_entry_as_main():
    layout = _layout((5120, 1440), [
        (MAIN, (2560, 0), (2560, 0), (2560, 1440)),
        (LEFT, (0, 0), (0, 0), (2560, 1440)),
    ])
    rects = parse_apple_display_layout(layout)[2]
    assert [r.main for r in rects] == [True, False]


def test_ws1906_shows_the_main_screen_and_clicks_land_on_it(caplog):
    with caplog.at_level(logging.INFO):
        s = _session(WS1906)
    assert s.stream_display == DisplayRect(MAIN, 2560, 0, 2560, 1440, main=True)
    assert s.canvas_dims == (2560, 1440)
    assert s.display_rects == [DisplayRect(MAIN, 0, 0, 2560, 1440, main=True)]
    assert s.display_content_rect is None
    assert _click(s, 100, 50) == (2660, 50)
    assert _click(s, 99999, 99999) == (5119, 1439)   # never onto the left screen
    assert _click(s, -5, -5) == (2560, 0)
    s._input.scroll_event(10, 20, 0, 1)
    assert struct.unpack(">BBHH", s._input._sock.sent[-1])[2:] == (2570, 20)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("video diag: ")]
    assert ("video diag: shown display id=%d x=2560 y=0 w=2560 h=1440 main=1 "
            "stream=2560x1440 layout=5120x1440 displays=2" % MAIN) in lines


def test_screen_above_main_offsets_y():
    s = _session(ABOVE)
    assert s.canvas_dims == (2560, 1440)
    assert _click(s, 100, 100) == (100, 1540)


def test_one_screen_mac_is_unchanged():
    s = _session(_layout((1920, 1080), [(MAIN, (0, 0), (0, 0), (1920, 1080))]), SPS_M2)
    assert s.stream_display is None
    assert s.canvas_dims == (1920, 1080)
    assert s.display_rects == [DisplayRect(MAIN, 0, 0, 1920, 1080, main=True)]
    assert _click(s, 100, 50) == (100, 50)


def test_a_stream_of_the_whole_layout_keeps_the_whole_canvas():
    two = _layout((3840, 1080), [
        (MAIN, (0, 0), (0, 0), (1920, 1080)),
        (LEFT, (1920, 0), (1920, 0), (1920, 1080)),
    ])
    s = _session(two, SPS_M2)
    s._negotiation = types.SimpleNamespace(canvas_width=3840, canvas_height=1080)
    s._avc_cfg_sps = b""
    assert s.stream_display is None and s.canvas_dims == (3840, 1080)
    assert len(s.display_rects) == 2


def test_no_screen_of_the_stream_size_changes_nothing():
    s = _session(WS1906, SPS_M2)
    assert s.stream_display is None and s.canvas_dims == (5120, 1440)
    assert _click(s, 100, 50) == (100, 50)


def test_curtain_and_own_session_are_left_alone():
    for kw in ({"curtain": True}, {"alt": True}):
        s = _session(WS1906, **kw)
        assert s.stream_display is None and s.canvas_dims == (5120, 1440)


def test_layout_lines_stay_digits_and_hex():
    """The gateway keeps "AppleDisplayLayout: N display(s): #id@x,y WxH" lines
    with digits only; positions here are never negative."""
    for layout in (WS1906, ABOVE):
        for r in parse_apple_display_layout(layout)[2]:
            assert r.x >= 0 and r.y >= 0


def test_layout_message_through_the_session(caplog, monkeypatch):
    """The real 0x451 path: the raw layout is logged as hex, and the input
    follows the shown screen when the layout arrives after the input exists."""
    s = Session.__new__(Session)
    s._runtime_canvas_w = s._runtime_canvas_h = 0
    s._runtime_scaled_w = s._runtime_scaled_h = 0
    s._display_rects = []
    s._negotiation = types.SimpleNamespace(canvas_width=2560, canvas_height=1440)
    s._avc_cfg_sps = SPS_2560
    s._config = types.SimpleNamespace(curtain=False, alt_session=False)
    s._input = InputController(_Sock(), None, server_width=2560, server_height=1440)
    monkeypatch.setattr(s, "_send_cursor_rearm", lambda: None)
    msg = (b"\x00\x00" + struct.pack(">H", 1)
           + struct.pack(">HHHHi", 0, 0, 5120, 1440, 0x451)
           + struct.pack(">H", len(WS1906)) + WS1906)
    with caplog.at_level(logging.INFO):
        s._handle_fbu(msg)
    lines = [r.getMessage() for r in caplog.records]
    assert "video diag: layout hex=" + WS1906.hex() in lines
    assert any(l.startswith("AppleDisplayLayout: 2 display(s): #%d@2560,0 2560x1440, "
                            "#%d@0,0 2560x1440" % (MAIN, LEFT)) for l in lines)
    assert s.canvas_dims == (2560, 1440)
    assert _click(s, 100, 50) == (2660, 50)
