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


def test_browser_replay_of_the_same_keyframe_is_left_out(caplog, monkeypatch):
    b = _bridge()
    t = [200.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: t[0])
    with caplog.at_level(logging.INFO):
        for seq in (3, 3, 858):              # seq 3 replayed, then a new one
            b.handle_input_event({"type": "kfcheck", "seq": seq, "bytes": 10,
                                  "crc": 1}, _Viewer())
            t[0] += 1.0
    lines = [m for m in caplog.messages if m.startswith("video diag: kf browser")]
    assert [l.split()[4] for l in lines] == ["seq=3", "seq=858"]
    assert lines[1].endswith("skipped=1")


# -- every frame (SwCheck) ----------------------------------------------------

@pytest.fixture(scope="module")
def gop():
    """An IDR and four P frames of a moving noisy 320x192 picture."""
    enc = av.CodecContext.create("libx264", "w")
    enc.width, enc.height, enc.pix_fmt = 320, 192, "yuv420p"
    enc.options = {"x264-params": "keyint=60:slices=1:bframes=0:threads=1:scenecut=0",
                   "preset": "veryfast"}
    rng = np.random.default_rng(5)
    base = rng.integers(0, 255, (192, 640, 3), dtype=np.uint8)
    pkts = []
    for i in range(5):
        img = np.ascontiguousarray(base[:, i * 8:i * 8 + 320])
        pkts += list(enc.encode(av.VideoFrame.from_ndarray(img, format="rgb24")))
    pkts += list(enc.encode(None))
    aus = [_split(bytes(p)) for p in pkts]
    sps = next(n for n in aus[0] if n[0] & 0x1F == 7)
    pps = next(n for n in aus[0] if n[0] & 0x1F == 8)
    frames = [[n for n in au if n[0] & 0x1F in (1, 5)] for au in aus]
    return sps, pps, frames


def test_swcheck_counts_a_frame_cut_short(gop):
    sps, pps, frames = gop
    broken = []
    sw = kc.SwCheck(broken.append)
    for i, f in enumerate(frames):
        if i == 3:
            f = [f[0][:len(f[0]) * 3 // 4]]
        sw._decode(sps, pps, f, i == 0)
    assert broken == [False]                      # one broken P frame
    line = sw.summary()
    assert line.startswith("swcheck frames=5 broken=1 broken_kf=0 mb_err=")
    assert "short=" in line and "tail=" in line and "tail=- " not in line
    assert sw.summary().startswith("swcheck frames=0 broken=0 ")   # reset


def test_swcheck_clean_stream_and_backlog(gop):
    sps, pps, frames = gop
    sw = kc.SwCheck()
    for i, f in enumerate(frames):
        sw._decode(sps, pps, f, i == 0)
    assert "broken=0" in sw.summary()
    sw._thread = object()                          # no worker: let it fill
    for _ in range(sw._QUEUE + 3):
        sw.submit(sps, pps, frames[1], False)
    sw.submit(sps, pps, frames[1], False)          # skipping to a keyframe
    while not sw._q.empty():                       # the worker catches up
        sw._q.get_nowait()
    sw.submit(sps, pps, frames[0], True)           # a keyframe ends the skip
    assert sw.behind == 4 and not sw._skip_to_key


def test_swcheck_line_through_video_diag(monkeypatch):
    class _Fake:
        def __init__(self, on_broken):
            self.on_broken = on_broken

        def submit(self, *a):
            pass

        def summary(self):
            return "swcheck frames=1 broken=0"

    monkeypatch.setattr(kc, "SwCheck", _Fake)
    lines: list[str] = []
    t = [0.0]
    d = VideoDiag(lines.append, lambda: t[0], swcheck=True, on_broken=print)
    assert d._swcheck.on_broken is print
    t[0] = 11.0
    d.note_au(1, [b"\x41\x9a"], False)
    assert "10s swcheck frames=1 broken=0" in lines


def test_repair_asks_for_a_keyframe_at_most_every_5s(monkeypatch):
    import isharescreen.proxy.session as sess_mod
    s = sess_mod.Session.__new__(sess_mod.Session)
    calls = []
    s.request_fir = lambda tile=None: calls.append(tile)
    t = [1000.0]
    monkeypatch.setattr(sess_mod.time, "monotonic", lambda: t[0])
    s._swcheck_repair(False)
    t[0] += 2
    s._swcheck_repair(True)
    t[0] += 4
    s._swcheck_repair(True)
    assert calls == [None, None] and s.swcheck_firs == 2


# -- screen probe (ISS_WT_SCREEN_PROBE) ---------------------------------------

def test_set_display_msg_bytes():
    from isharescreen.proxy.protocol.negotiation import build_set_display_msg
    assert build_set_display_msg(True).hex() == "0d01000000000000"
    assert build_set_display_msg(False, 722494358).hex() == "0d0000002b106396"


def _probe_session(monkeypatch, frames_after_step):
    """A session with WS1906's two screens; `frames_after_step(i)` says
    whether frames arrive after the i-th SetDisplayMessage."""
    import isharescreen.proxy.session as sess_mod
    from isharescreen.proxy.protocol.rfb import DisplayRect
    s = sess_mod.Session.__new__(sess_mod.Session)
    sent, reoffers = [], []
    t = [0.0]

    class _In:
        def _send(self, b):
            sent.append(b.hex())

    s._input = _In()
    s._connected = True
    s._display_rects = [DisplayRect(722473620, 0, 0, 2560, 1440),
                        DisplayRect(722494358, 2560, 0, 2560, 1440, main=True)]
    s._vdiag = VideoDiag(lambda _l: None)
    s._vdiag.total_keys = 1
    s._layout_payload_logged = bytes.fromhex("0005140005a0140005a0ffffffff0000000c0002")
    monkeypatch.setattr(s, "_stream_size", lambda: (2560, 1440))
    monkeypatch.setattr(s, "_backing_dims", lambda: (5120, 1440))
    monkeypatch.setattr(s, "_send_cursor_rearm", lambda: None)
    monkeypatch.setattr(s, "_schedule_post_layout_arm", lambda: reoffers.append(len(sent)))
    monkeypatch.setattr(sess_mod.time, "monotonic", lambda: t[0])

    def _sleep(d):
        t[0] += d
        if frames_after_step(len(sent)):
            s._vdiag.total_aus += 1
    monkeypatch.setattr(sess_mod.time, "sleep", _sleep)
    return s, sent, reoffers


def test_probe_sends_all_then_each_screen(monkeypatch, caplog):
    s, sent, reoffers = _probe_session(monkeypatch, lambda _n: True)
    with caplog.at_level(logging.INFO):
        s._screen_probe()
    assert sent == ["0d01000000000000", "0d0000002b101294", "0d0000002b106396"]
    assert reoffers == [1, 2, 3]                  # media offered again each step
    lines = [m for m in caplog.messages if m.startswith("video diag: probe")]
    assert lines[0].startswith("video diag: probe start stream=2560x1440 layout=5120x1440 "
                               "displays=2 layout_current=ffffffff")
    assert "video diag: probe after all video=yes " in lines[2]
    assert lines[-1] == "video diag: probe done" and len(lines) == 8
    assert all(len(l) <= 300 and _ALLOWED.match(l) and "key=" not in l for l in lines)


def test_probe_stops_and_goes_back_when_video_stops(monkeypatch, caplog):
    # frames stop after the switch to the other screen (step 2), as on WS1906
    s, sent, reoffers = _probe_session(monkeypatch, lambda n: n != 2)
    with caplog.at_level(logging.INFO):
        s._screen_probe()
    assert sent == ["0d01000000000000", "0d0000002b101294", "0d0000002b106396"]
    lines = [m for m in caplog.messages if m.startswith("video diag: probe")]
    assert any("probe after other id=722473620 video=no" in l for l in lines)
    assert lines[-1].startswith("video diag: probe stopped: no video after other "
                                "id=722473620; back on main, video=yes")
    assert reoffers == [1, 2, 3] and "probe done" not in " ".join(lines)
    assert all(len(l) <= 300 and _ALLOWED.match(l) for l in lines)


def test_probe_skips_a_one_screen_mac(monkeypatch, caplog):
    import isharescreen.proxy.session as sess_mod
    from isharescreen.proxy.protocol.rfb import DisplayRect
    s = sess_mod.Session.__new__(sess_mod.Session)
    s._input = object()
    s._display_rects = [DisplayRect(1, 0, 0, 2560, 1440, main=True)]
    s._vdiag = None
    t = [0.0]
    monkeypatch.setattr(sess_mod.time, "monotonic", lambda: t[0])

    def _sleep(d):
        t[0] += d
    monkeypatch.setattr(sess_mod.time, "sleep", _sleep)
    with caplog.at_level(logging.INFO):
        s._screen_probe()
    assert "video diag: probe skipped: displays=1 picture=no" in caplog.messages
