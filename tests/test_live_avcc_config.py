"""HPG fork: the bridge reads every avcC config (0x92) the Mac sends, not only
the start-up burst's. A Mac can start its live picture on a new SSRC with a
config of its own (WS1906, two screens); upstream kept the burst's SPS/PPS for
the browser, and every viewer showed a green strip along the bottom."""
from __future__ import annotations

import logging
import struct
import threading
import types

from isharescreen.proxy.input import InputController
from isharescreen.proxy.media.avc_nalu import avc_sps_size
from isharescreen.proxy.media.bitstream import add_emulation_prevention
from isharescreen.proxy.media.video_diag import VideoDiag, avc_entry_summary
from isharescreen.proxy.protocol.rfb import parse_apple_display_layout
from isharescreen.proxy.session import Session

from test_multi_display_stream import MAIN, SPS_2560, WS1906, _click

PPS = bytes.fromhex("68ee3cb0")
PPS2 = bytes.fromhex("68ee3c80")
SSRC = 0x113B0847
IDR = b"\x65\x88\x84\x00\x10"


def _sps(w_mbs: int, h_mbs: int, crop_bottom: int = 0) -> bytes:
    """A High-profile 4:2:0 SPS with the given size and bottom crop (rows)."""
    bits: list[int] = []

    def u(n, v):
        bits.extend((v >> (n - 1 - i)) & 1 for i in range(n))

    def ue(v):
        code = v + 1
        nz = code.bit_length() - 1
        bits.extend([0] * nz)
        u(nz + 1, code)

    ue(0)                       # sps_id
    ue(1)                       # chroma_format_idc 4:2:0
    ue(0), ue(0), u(1, 0), u(1, 0)
    ue(8)                       # log2_max_frame_num - 4
    ue(0), ue(10)               # poc type 0, log2_max_poc_lsb - 4
    ue(4), u(1, 0)              # refs, gaps
    ue(w_mbs - 1), ue(h_mbs - 1)
    u(1, 1), u(1, 1)            # frame_mbs_only, direct_8x8
    if crop_bottom:
        u(1, 1)
        ue(0), ue(0), ue(0), ue(crop_bottom // 2)
    else:
        u(1, 0)
    u(1, 0)                     # no VUI
    bits.append(1)
    bits.extend([0] * (-len(bits) % 8))
    body = bytes(int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8))
    return b"\x27\x64\x00\x29" + add_emulation_prevention(body)


SPS_1408 = _sps(160, 90, crop_bottom=32)    # 1440 coded, 1408 shown


def _cfg_packet(sps: bytes, pps: bytes, entry=(2560, 1440), clap=None) -> bytes:
    """An Apple 0x92 config packet: an avc1 sample entry holding an avcC box."""
    avcc = (b"avcC" + bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1])
            + struct.pack(">H", len(sps)) + sps
            + b"\x01" + struct.pack(">H", len(pps)) + pps)
    children = struct.pack(">I", 4 + len(avcc)) + avcc
    if clap:
        w, h, dx, dy = clap
        children += struct.pack(">I", 40) + b"clap" + struct.pack(
            ">IIIIiIiI", w, 1, h, 1, dx, 1, dy, 1)
    avc1 = b"avc1" + bytes(24) + struct.pack(">HH", *entry) + bytes(50) + children
    return b"\x92\x00\x00\x00" + struct.pack(">I", 4 + len(avc1)) + avc1


class _Decoder:
    def __init__(self, sps: bytes, pps: bytes):
        self._sps, self._pps = sps, pps
        self.restarts = 0

    def set_params(self, _vps, sps, all_pps):
        self._sps = sps
        self._pps = next(iter(all_pps.values()))

    def restart(self):
        self.restarts += 1


class _Sock:
    def __init__(self):
        self.sent = []

    def sendall(self, data):
        self.sent.append(bytes(data))


def _session(monkeypatch, mapped=(SSRC,)):
    """A session after the burst: WS1906's layout, the burst's SPS/PPS."""
    s = Session.__new__(Session)
    bw, bh, rects = parse_apple_display_layout(WS1906)
    s._runtime_canvas_w, s._runtime_canvas_h = bw, bh
    s._display_rects = rects
    s._negotiation = types.SimpleNamespace(canvas_width=2560, canvas_height=1440)
    s._config = types.SimpleNamespace(curtain=False, alt_session=False)
    s._decoder = _Decoder(SPS_2560, PPS)
    s._avc_cfg_sps = SPS_2560
    s._input = InputController(_Sock(), None, server_width=2560, server_height=1440)
    s._video_codec = "avc"
    s._avc_needs_reconfig = False
    s._pending_groups, s._group_arrival, s._recently_flushed = {}, {}, {}
    s._ssrc_to_tile = {ssrc: 0 for ssrc in mapped}
    s._tile_bytes, s._frame_rx_t = {}, {}
    s._ltr_enabled = False
    s._needs_param_harvest = False
    s._last_publish_t = 0.0
    s._fresh_evt = threading.Event()
    s._sync_input_mapping()
    s.firs = 0

    def fir(*_a, **_k):
        s.firs += 1
    monkeypatch.setattr(s, "request_fir", fir)
    s.forwarded = []
    # What the bridge puts in front of this keyframe for the browser.
    s._video_au_callback = lambda ti, ts, au: s.forwarded.append(
        (au, s.video_params()[0], s.canvas_dims))
    return s


def _flush(s, ssrc, ts, payloads):
    key = (ssrc, ts)
    s._pending_groups[key] = [(i + 1, i == len(payloads) - 1, p)
                              for i, p in enumerate(payloads)]
    s._group_arrival[key] = 0.0
    s._flush_group(key)


def test_sample_entry_summary():
    pkt = _cfg_packet(SPS_2560, PPS, clap=(2560, 1408, 0, -16))
    assert avc_entry_summary(pkt) == "entry=2560x1440 boxes=avcC,clap clap=2560x1408,0,-16"
    assert avc_entry_summary(_cfg_packet(SPS_2560, PPS)) == "entry=2560x1440 boxes=avcC clap=-"
    assert avc_entry_summary(b"\x92junk") == "entry=-"


def test_test_sps_builder():
    assert avc_sps_size(SPS_1408) == (2560, 1408)


def test_a_changed_live_config_is_used_before_its_keyframe(monkeypatch):
    s = _session(monkeypatch)
    _flush(s, SSRC, 1000, [_cfg_packet(SPS_1408, PPS2), IDR])
    assert s._decoder._sps == SPS_1408 and s._decoder._pps == PPS2
    assert s._avc_cfg_sps == SPS_1408
    assert s._decoder.restarts == 1 and s.firs == 1
    # The keyframe went out after the switch: the browser gets the new SPS
    # with it, and the page config the new picture size.
    (au, sps_for_browser, canvas), = s.forwarded
    assert au.endswith(IDR) and sps_for_browser == SPS_1408
    assert canvas == (2560, 1408)


def test_an_unchanged_config_changes_nothing(monkeypatch):
    s = _session(monkeypatch)
    _flush(s, SSRC, 1000, [_cfg_packet(SPS_2560, PPS), IDR])
    assert s._decoder.restarts == 0 and s.firs == 0
    assert s.canvas_dims == (2560, 1440) and len(s.forwarded) == 1


def test_a_cropped_stream_keeps_its_screen_and_clicks(monkeypatch):
    """A stream a few rows short of the main screen still maps to that screen."""
    s = _session(monkeypatch)
    _flush(s, SSRC, 1000, [_cfg_packet(SPS_1408, PPS), IDR])
    assert s.stream_display.display_id == MAIN
    assert s.canvas_dims == (2560, 1408)
    assert _click(s, 100, 50) == (2660, 50)
    assert _click(s, 99999, 99999) == (5119, 1407)


def test_config_of_a_not_yet_adopted_ssrc_is_used_on_adoption(monkeypatch):
    """The new stream's config can arrive while its SSRC is still unmapped
    (dropped); adoption must start the new generation with it."""
    burst_ssrc = 0xF44FC107
    s = _session(monkeypatch, mapped=(burst_ssrc,))
    _flush(s, SSRC, 1000, [_cfg_packet(SPS_1408, PPS2), IDR])
    assert s.forwarded == [] and s._avc_cfg_sps == SPS_2560   # unmapped: dropped
    s._video_decryptor = types.SimpleNamespace(ssrc_counts={SSRC: 50})
    s._ssrc_blacklist = set()
    s._last_publish_t = 0.0
    s._needs_param_harvest = False
    s._dpb_error_window = []
    s._last_decoder_restart_t = 0.0
    monkeypatch.setattr("isharescreen.proxy.protocol.offers.tiles_per_frame", lambda: 1)
    s._note_unknown_ssrc(SSRC)
    assert s._ssrc_to_tile == {SSRC: 0}
    assert s._decoder._sps == SPS_1408 and s._decoder._pps == PPS2
    assert s._decoder.restarts == 1 and s.canvas_dims == (2560, 1408)


def test_resize_wait_still_ends_on_the_new_config(monkeypatch):
    s = _session(monkeypatch)
    s._avc_needs_reconfig = True
    _flush(s, SSRC, 1000, [IDR])
    assert s.forwarded == [] and s._avc_needs_reconfig       # still waiting
    _flush(s, SSRC, 2000, [_cfg_packet(SPS_1408, PPS), IDR])
    assert not s._avc_needs_reconfig and len(s.forwarded) == 1


def test_diag_lines_for_each_config(monkeypatch, caplog):
    lines: list[str] = []
    d = VideoDiag(lines.append)
    for _ in range(2):
        d.note_live_config(SSRC, True, False, SPS_1408, PPS2,
                           _cfg_packet(SPS_1408, PPS2, clap=(2560, 1408, 0, -16)))
    assert len(lines) == 2                     # once per distinct config
    assert lines[0].startswith("avcC cfg ssrc=113b0847 mapped=1 in_use=0 size=2560x1408 "
                               "entry=2560x1440 boxes=avcC,clap clap=2560x1408,0,-16 ")
    assert "mbs=160x90" in lines[0]
    assert lines[1] == "avcC cfg ssrc=113b0847 sps_hex=%s pps_hex=%s" % (SPS_1408.hex(), PPS2.hex())
    assert all(len("video diag: " + l) <= 300 for l in lines)
    # Through the session: unmapped SSRCs are logged too, before the drop.
    s = _session(monkeypatch, mapped=())
    s._vdiag = VideoDiag(lambda t: logging.getLogger("t").info("video diag: %s", t))
    with caplog.at_level(logging.INFO):
        _flush(s, 0x0C9858B0, 5, [_cfg_packet(SPS_2560, PPS)])
    assert any(m.startswith("video diag: avcC cfg ssrc=0c9858b0 mapped=0 in_use=1 "
                            "size=2560x1440") for m in caplog.messages)
