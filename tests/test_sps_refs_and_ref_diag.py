"""HPG fork: ISS_BROWSER_SPS_REFS=keep keeps the Mac's reference count in the
browser's SPS (level still raised), and the video diag counts how slices use
reference pictures. WS1906 (Intel, 2560x1440) decodes without errors in every
browser yet drifts; the raised count also widens the decoder's sliding window."""
from __future__ import annotations

import logging

import isharescreen.frontend.wt.server as server
from isharescreen.proxy.media.avc import _patch_avc_sps_dpb
from isharescreen.proxy.media.bitstream import add_emulation_prevention
from isharescreen.proxy.media.video_diag import (
    VideoDiag, avc_ref_params, slice_refs, sps_summary)

SPS = bytes.fromhex("27640029ac1316500a002d6c01b860100f606000bb80002ee0bdef8280")  # WS1906
PPS = bytes.fromhex("28ee1f2c")                                                     # WS1906
P = avc_ref_params(SPS, PPS)


class _Bits:
    def __init__(self):
        self.b: list[int] = []

    def u(self, n, v):
        self.b.extend((v >> (n - 1 - i)) & 1 for i in range(n))
        return self

    def ue(self, v):
        code = v + 1
        nz = code.bit_length() - 1
        self.b.extend([0] * nz)
        return self.u(nz + 1, code)

    def nal(self, header: int) -> bytes:
        bits = self.b + [1, 0, 1, 1, 0, 0, 1, 0] * 4 + [1]   # some slice data
        bits += [0] * (-len(bits) % 8)
        body = bytes(int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8))
        return bytes([header]) + add_emulation_prevention(body)


def _p_slice(frame_num, *, header=0x41, active=None, mods=(), mmco=()):
    w = _Bits().ue(0).ue(5).ue(0).u(12, frame_num).u(14, 2 * frame_num)
    if active is None:
        w.u(1, 0)
    else:
        w.u(1, 1).ue(active - 1)
    if mods:
        w.u(1, 1)
        for idc, v in mods:
            w.ue(idc).ue(v)
        w.ue(3)
    else:
        w.u(1, 0)
    if header & 0x60:
        if mmco:
            w.u(1, 1)
            for op, *args in mmco:
                w.ue(op)
                for a in args:
                    w.ue(a)
            w.ue(0)
        else:
            w.u(1, 0)
    return w.nal(header)


def _idr(long_term: int) -> bytes:
    w = _Bits().ue(0).ue(7).ue(0).u(12, 0).ue(0).u(14, 0).u(1, 0).u(1, long_term)
    return w.nal(0x65)


def test_ws1906_params():
    assert P["log2_fn"] == 12 and P["poc_type"] == 0 and P["log2_poc"] == 14
    assert P["max_refs"] == 4 and P["l0_default"] == 1 and not P["wp"]


def test_slice_refs_reads_each_case():
    assert slice_refs(_idr(1), P) == (0, 0, 0, (), 1, True)
    assert slice_refs(_p_slice(1), P) == (1, 0, 0, (), None, True)
    assert slice_refs(_p_slice(2, active=3, mods=((0, 0), (2, 1)),
                               mmco=((1, 2), (6, 0))), P) == (3, 1, 1, (1, 6), None, True)
    assert slice_refs(_p_slice(3, header=0x01), P) == (1, 0, 0, (), None, False)
    assert slice_refs(b"\x41", P) is None


def test_refs_summary_line():
    lines: list[str] = []
    t = [0.0]
    d = VideoDiag(lines.append, lambda: t[0])
    d.note_config(SPS, PPS)
    d.note_au(1, [_idr(1)], True)
    for i in range(1, 4):
        d.note_au(1, [_p_slice(i)], False)
    d.note_au(1, [_p_slice(4, active=2, mods=((2, 0),), mmco=((6, 1),))], False)
    t[0] = 11.0
    d.note_au(1, [_p_slice(5, header=0x01)], False)
    refs = [l for l in lines if l.startswith("10s refs ")]
    assert refs == ["10s refs sps_max=4 active=0:1,1:4,2:1 mod=lt:1 mmco=6:1 "
                    "idr_lt=1:1 nonref=1 unparsed=0"]


def test_keep_refs_rewrites_only_the_level():
    kept = _patch_avc_sps_dpb(SPS, raise_refs=False)
    assert "level=60" in sps_summary(kept) and "refs=4 " in sps_summary(kept)
    raised = _patch_avc_sps_dpb(SPS)
    assert "level=60" in sps_summary(raised) and "refs=16 " in sps_summary(raised)
    assert sps_summary(kept).replace("refs=4", "refs=16") == sps_summary(raised)


def test_browser_sps_switch(monkeypatch):
    assert server._browser_sps(SPS) == _sps_no_reorder(_patch_avc_sps_dpb(SPS))
    monkeypatch.setattr(server, "_BROWSER_SPS_KEEP_REFS", True)
    out = server._browser_sps(SPS)
    assert "refs=4 " in sps_summary(out) and "level=60" in sps_summary(out)
    assert out[2] & 0x10        # no-reorder signal still applied


def _sps_no_reorder(sps):
    return server._sps_signal_no_reorder(sps)


def test_browser_sps_logged_once(caplog):
    b = server.WebTransportBridge.__new__(server.WebTransportBridge)
    sps = server._browser_sps(SPS)
    with caplog.at_level(logging.INFO):
        b._log_browser_sps(sps)
        b._log_browser_sps(sps)
    lines = [m for m in caplog.messages if m.startswith("video diag: browser sps ")]
    assert lines == ["video diag: browser sps " + sps_summary(sps)]
    assert "refs=16 " in lines[0] and len(lines[0]) <= 300
