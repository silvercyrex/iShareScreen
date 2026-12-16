"""HPG fork: keyframes decoded again in software at the gateway ("video diag:
keycheck") and the keyframe byte match between gateway and page ("video
diag: kf sent" / "kf browser[n]"). WS1906 shows a green bar at the bottom
with whole frames and no browser decode error; these lines tell where the
keyframe's end gets lost."""
from __future__ import annotations

import logging
import re
import zlib

import numpy as np
import pytest

av = pytest.importorskip("av")

import isharescreen.frontend.wt.server as server  # noqa: E402
from isharescreen.proxy.media import keycheck as kc  # noqa: E402
from isharescreen.proxy.media.video_diag import VideoDiag  # noqa: E402

# what the gateway launcher's log filter lets through unchanged
_ALLOWED = re.compile(r"^[A-Za-z0-9 ._:()/,\[\]#%=+;@-]*$")


def _split(annexb: bytes) -> list[bytes]:
    parts = re.split(rb"\x00\x00\x00\x01|\x00\x00\x01", annexb)
    return [p.rstrip(b"\x00") for p in parts if p]


@pytest.fixture(scope="module")
def idr():
    """One CABAC IDR of a noisy 320x192 picture (20x12 macroblocks)."""
    enc = av.CodecContext.create("libx264", "w")
    enc.width, enc.height, enc.pix_fmt = 320, 192, "yuv420p"
    enc.options = {"x264-params": "keyint=1:slices=1:bframes=0:threads=1",
                   "preset": "veryfast"}  # CABAC, one slice, like the Mac
    rng = np.random.default_rng(7)
    img = rng.integers(0, 255, (192, 320, 3), dtype=np.uint8)
    pkts = list(enc.encode(av.VideoFrame.from_ndarray(img, format="rgb24")))
    pkts += list(enc.encode(None))
    nals = _split(bytes(pkts[0]))
    sps = next(n for n in nals if n[0] & 0x1F == 7)
    pps = next(n for n in nals if n[0] & 0x1F == 8)
    body = [n for n in nals if n[0] & 0x1F == 5]
    return sps, pps, body


def test_clean_keyframe(idr):
    sps, pps, body = idr
    r = kc.check_keyframe(sps, pps, body)
    assert r["decoded"] == 1 and r["mb_err"] == 0 and r["first_err"] is None
    assert r["kf_bytes"] == sum(map(len, body)) and r["crc"] == zlib.crc32(b"".join(body))
    assert len(r["bottom"]) == 6 and all(0 <= v <= 255 for v in r["bottom"])


def test_cut_keyframe_reports_where_it_breaks(idr, caplog):
    sps, pps, body = idr
    cut = [body[0][: len(body[0]) * 2 // 3]]
    with caplog.at_level(logging.DEBUG, logger="libav"):
        r = kc.check_keyframe(sps, pps, cut)
    assert r["mb_err"] + r["other_err"] > 0 or r["conceal"]
    assert r["first_err"] is not None and r["first_err"][1] >= 4   # lower part
    # captured here, never handed to the session's concealment handler
    assert not [m for m in caplog.records if m.name.startswith("libav")]


def test_line_fits_the_log_filter(idr):
    sps, pps, body = idr
    r = kc.check_keyframe(sps, pps, [body[0][:-200]])
    line = "video diag: " + kc.format_check(r, 3)
    assert len(line) <= 300 and _ALLOWED.match(line) and "key=" not in line
    assert line.startswith("video diag: keycheck kf_bytes=") and "skipped=3" in line


def test_rate_limit_and_skip_count():
    t = [0.0]
    out: list[str] = []
    k = kc.KeyCheck(out.append, min_gap_s=3.0, clock=lambda: t[0])
    k._thread = object()                 # keep the worker out of it
    assert k.submit(b"s", b"p", [b"x"])
    assert not k.submit(b"s", b"p", [b"x"])          # too soon
    t[0] = 1.0
    assert not k.submit(b"s", b"p", [b"x"])
    assert k.skipped == 2
    k._q.get_nowait()
    t[0] = 3.5
    assert k.submit(b"s", b"p", [b"x"])
    assert k._q.get_nowait()[3] == 2 and k.skipped == 0
    assert not k.submit(None, b"p", [b"x"])          # no parameters yet


def test_video_diag_hands_keyframes_over(monkeypatch):
    seen = []

    class _Fake:
        def __init__(self, emit):
            pass

        def submit(self, sps, pps, nalus):
            seen.append((sps, pps, nalus))

    monkeypatch.setattr(kc, "KeyCheck", _Fake)
    sps = bytes.fromhex("27640029ac1316500a002d6c01b860100f606000bb80002ee0bdef8280")
    pps = bytes.fromhex("28ee1f2c")
    d = VideoDiag(lambda _l: None, keycheck=True)
    d.note_config(sps, pps)
    d.note_au(1, [b"\x41\x9a"], False)
    d.note_au(1, [b"\x65\x88"], True)
    assert seen == [(sps, pps, [b"\x65\x88"])]
    assert VideoDiag(lambda _l: None)._keycheck is None   # off unless asked


def _bridge():
    return server.WebTransportBridge.__new__(server.WebTransportBridge)


class _Viewer:
    session_id = 4
    admission = object()
    read_only = True


def test_kf_sent_and_browser_lines(caplog, monkeypatch):
    b = _bridge()
    t = [100.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: t[0])
    au = b"\x00\x00\x00\x01\x67abc\x00\x00\x00\x01\x65" + bytes(500)
    with caplog.at_level(logging.INFO):
        b._log_kf_sent(9, au)
        b._log_kf_sent(10, au)                       # same second: left out
        b.handle_input_event({"type": "kfcheck", "seq": 9, "bytes": len(au),
                              "crc": zlib.crc32(au)}, _Viewer())
        b.handle_input_event({"type": "kfcheck", "seq": "x"}, _Viewer())   # ignored
        t[0] = 101.5
        b._log_kf_sent(11, au)
    lines = [m for m in caplog.messages if m.startswith("video diag: kf ")]
    crc = "%08x" % zlib.crc32(au)
    assert lines == [
        "video diag: kf sent seq=9 kf_bytes=%d crc=%s skipped=0" % (len(au), crc),
        "video diag: kf browser[4] seq=9 kf_bytes=%d crc=%s skipped=0" % (len(au), crc),
        "video diag: kf sent seq=11 kf_bytes=%d crc=%s skipped=1" % (len(au), crc),
    ]
    assert all(_ALLOWED.match(l) and "key=" not in l for l in lines)
