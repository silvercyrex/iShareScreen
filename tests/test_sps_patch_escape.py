"""HPG fork: the SPS rewrite for browsers (DPB 16, level 6.0) keeps an SPS
with emulation-prevention bytes valid. Intel Macs send such an SPS (VUI);
the old byte-level edit corrupted it and the browser failed every keyframe."""
from __future__ import annotations

import fractions

import pytest

from isharescreen.proxy.media.avc import _patch_avc_sps_dpb
from isharescreen.proxy.media.bitstream import (
    BitReader, add_emulation_prevention, remove_emulation_prevention)

# libx264 SPS, High 4.1, 1280x1024, refs 4, with VUI: holds 00 00 03.
VUI_SPS = bytes.fromhex("67640029acd9405002069b808080a0000003002000000f01e30632c0")


def _start_code_free(nal: bytes) -> bool:
    return not any(nal[i] == 0 and nal[i + 1] == 0 and nal[i + 2] <= 2
                   for i in range(len(nal) - 2))


def _fields(sps: bytes):
    """(level, max_num_ref_frames, remaining RBSP bits) of a High SPS
    without scaling lists, poc_type 0 or 2."""
    rbsp = remove_emulation_prevention(sps[1:])
    br = BitReader(rbsp[3:])
    level = rbsp[2]
    br.read_ue()                     # sps id
    br.read_ue()                     # chroma
    br.read_ue()
    br.read_ue()
    br.read1()
    assert br.read1() == 0           # no scaling matrix
    br.read_ue()                     # log2_max_frame_num
    poc = br.read_ue()
    assert poc in (0, 2)
    if poc == 0:
        br.read_ue()                 # log2_max_poc_lsb
    refs = br.read_ue()
    rest = []
    while br.pos < 8 * (len(rbsp) - 3):   # BitReader reads 0 past the end
        rest.append(br.read1())
    while rest and rest[-1] == 0:
        rest.pop()                   # trailing padding
    return level, refs, rest


def test_add_emulation_prevention_inverts_remove():
    for rbsp in (b"\x00\x00\x00", b"\x00\x00\x01\x00\x00\x02", b"\x01\x00\x00\x03",
                 b"\x00\x00\x04", b"\x00" * 7, b"\x12\x34"):
        nal = add_emulation_prevention(rbsp)
        assert _start_code_free(nal + b"\x01")
        assert remove_emulation_prevention(nal) == rbsp


def test_vui_sps_is_patched_and_stays_valid():
    assert b"\x00\x00\x03" in VUI_SPS
    out = _patch_avc_sps_dpb(VUI_SPS)
    assert _start_code_free(out)
    lvl0, refs0, rest0 = _fields(VUI_SPS)
    lvl1, refs1, rest1 = _fields(out)
    assert (lvl0, refs0) == (41, 4)
    assert (lvl1, refs1) == (60, 16)
    assert rest1 == rest0            # the VUI after the edit is bit-identical


def test_escape_free_sps_keeps_working():
    # Apple-silicon-like: High 5.2, 1920x1088, poc 2, refs 1, no VUI, no 00 00.
    sps = bytes.fromhex("67640034ac4d00f0044fcb80")
    assert b"\x00\x00" not in sps
    out = _patch_avc_sps_dpb(sps)
    assert _start_code_free(out)
    lvl0, refs0, rest0 = _fields(sps)
    lvl1, refs1, rest1 = _fields(out)
    assert (lvl1, refs1) == (60, 16) and rest1 == rest0


def test_a_patched_vui_stream_decodes():
    av = pytest.importorskip("av")
    np = pytest.importorskip("numpy")
    if "libx264" not in av.codecs_available:
        pytest.skip("no libx264")
    enc = av.CodecContext.create("libx264", "w")
    enc.width, enc.height, enc.pix_fmt = 1280, 1024, "yuv420p"
    enc.time_base = fractions.Fraction(1, 60)
    enc.options = {"profile": "high", "level": "4.1", "refs": "4", "bframes": "0",
                   "x264-params": "colorprim=bt709:transfer=bt709:colormatrix=bt709"}
    stream = b""
    for i in range(8):
        img = np.zeros((1024, 1280, 3), np.uint8)
        img[100 + 10 * i:300 + 10 * i, 200:400] = 255
        f = av.VideoFrame.from_ndarray(img, format="rgb24").reformat(format="yuv420p")
        f.pts = i
        stream += b"".join(bytes(p) for p in enc.encode(f))
    stream += b"".join(bytes(p) for p in enc.encode(None))
    nals = [n for n in stream.replace(b"\x00\x00\x00\x01", b"\x00\x00\x01").split(b"\x00\x00\x01") if n]
    sps = next(n for n in nals if n[0] & 0x1F == 7)
    assert b"\x00\x00\x03" in sps
    patched = b"".join(b"\x00\x00\x00\x01" + (_patch_avc_sps_dpb(n) if n is sps else n)
                       for n in nals)

    def decoded(bs):
        dec = av.CodecContext.create("h264", "r")
        n = 0
        for pkt in dec.parse(bs):
            n += len(dec.decode(pkt))
        return n + len(dec.decode(None))

    assert decoded(patched) == decoded(stream) >= 7
