"""HPG fork: the "video diag:" lines describe the Mac's H.264 stream with
numbers only, and never raise on junk."""
from __future__ import annotations

from isharescreen.proxy.media.video_diag import (
    VideoDiag, sei_has_recovery_point, slice_kind, sps_summary, stap_a_layout)


class _Bits:
    def __init__(self):
        self.bits = []

    def u(self, n, v):
        self.bits += [(v >> (n - 1 - i)) & 1 for i in range(n)]

    def ue(self, v):
        v += 1
        n = v.bit_length()
        self.bits += [0] * (n - 1)
        self.u(n, v)

    def se(self, v):
        self.ue(2 * v - 1 if v > 0 else -2 * v)

    def bytes(self):
        b = self.bits + [1]                      # rbsp stop bit
        while len(b) % 8:
            b.append(0)
        return bytes(int("".join(map(str, b[i:i + 8])), 2) for i in range(0, len(b), 8))


def _sps(profile=100, chroma=1, w_mbs=120, h_mbs=68, refs=4):
    b = _Bits()
    b.ue(0)                                      # sps id
    if profile >= 100:
        b.ue(chroma)
        if chroma == 3:
            b.u(1, 0)
        b.ue(0)
        b.ue(0)
        b.u(1, 0)
        b.u(1, 0)
    b.ue(4)                                      # log2_max_frame_num - 4
    b.ue(2)                                      # poc type 2
    b.ue(refs)
    b.u(1, 0)
    b.ue(w_mbs - 1)
    b.ue(h_mbs - 1)
    b.u(1, 1)                                    # frame_mbs_only
    return bytes([0x67, profile, 0x00, 0x34]) + b.bytes()


def _slice(nal_type, slice_type, first_mb=0, ref_idc=3):
    b = _Bits()
    b.ue(first_mb)
    b.ue(slice_type)
    b.ue(0)
    return bytes([(ref_idc << 5) | nal_type]) + b.bytes() + b"\x80" * 4


def test_sps_summary_reads_profile_chroma_and_size():
    t = sps_summary(_sps())
    assert "profile=100" in t and "chroma=1" in t and "level=52" in t
    assert "mbs=120x68" in t and "refs=4" in t and "bits=8/8" in t


def test_sps_summary_shows_a_444_stream():
    assert "chroma=3" in sps_summary(_sps(profile=244, chroma=3))


def test_sps_summary_survives_junk():
    assert sps_summary(b"").startswith("unparsed")
    assert sps_summary(b"\x67\x64").startswith("unparsed")
    assert sps_summary(b"\x41" + b"\xff" * 20).startswith("unparsed")


def test_slice_kind_names_idr_intra_and_inter_slices():
    assert slice_kind(_slice(5, 7)) == ("IDR-I", 0)
    assert slice_kind(_slice(1, 2)) == ("I", 0)
    assert slice_kind(_slice(1, 5, first_mb=40)) == ("P", 40)
    assert slice_kind(_slice(1, 1)) == ("B", 0)
    assert slice_kind(bytes([0x67, 1, 2, 3])) is None


def test_sei_recovery_point_is_found():
    sei = bytes([0x06, 0x06, 0x04, 0x80, 0x00, 0x00, 0x80, 0x80])
    assert sei_has_recovery_point(sei)
    other = bytes([0x06, 0x05, 0x02, 0x00, 0x00, 0x80])
    assert not sei_has_recovery_point(other)
    assert not sei_has_recovery_point(b"\x06")


class _Clock:
    t = 100.0

    def __call__(self):
        return self.t


def test_summary_counts_a_window_and_says_no_keyframe_ever():
    lines, clk = [], _Clock()
    d = VideoDiag(lines.append, clk)
    for i in range(5):
        clk.t += 1
        d.note_au(0xAB, [_slice(1, 5)], False)
    d.note_fir()
    d.note_fir()
    clk.t += 6
    d.note_au(0xAB, [_slice(1, 5)], False)
    summary = [x for x in lines if x.startswith("10s aus=")]
    assert len(summary) == 1
    s = summary[0]
    assert "aus=6" in s and "keyframes=0 total=0 last=never" in s
    assert "firs=2" in s and "slice=P:6" in s


def test_first_keyframe_is_reported_once_with_time_and_fir_count():
    lines, clk = [], _Clock()
    d = VideoDiag(lines.append, clk)
    d.note_au(1, [_slice(1, 5)], False)
    d.note_fir()
    clk.t += 4.0
    d.note_au(1, [_slice(5, 7)], True)
    d.note_au(1, [_slice(5, 7)], True)
    first = [x for x in lines if x.startswith("first keyframe")]
    assert len(first) == 1 and "after 4.0s" in first[0] and "1 FIRs" in first[0]
    assert d.total_keys == 2


def test_early_lines_are_capped_and_config_is_logged_once():
    lines = []
    d = VideoDiag(lines.append, _Clock())
    sps = _sps()
    d.note_config(sps, b"\x68\xee")
    d.note_config(sps, b"\x68\xee")
    assert len(lines) == 2 and "profile=100" in lines[0]
    assert lines[1] == "avcC sps_hex=" + sps.hex()
    for i in range(100):
        d.note_answer("x%d" % i)
    assert len(lines) <= 25


def test_burst_line_tells_whether_an_idr_was_there():
    lines = []
    d = VideoDiag(lines.append, _Clock())
    d.note_burst({0: [_slice(1, 5), _slice(1, 5)]}, {})
    assert "slice=P:2" in lines[0] and "idr_nal=False" in lines[0]
    d.note_burst({}, {})
    assert "no picture" in lines[-1]


def test_rtp_payload_types_are_counted_without_content():
    lines, clk = [], _Clock()
    d = VideoDiag(lines.append, clk)
    d.note_payloads([b"\x92abc", b"\x7c\x85xx", b"\x41zz", b""])
    clk.t += 11
    d.note_au(1, [_slice(1, 5)], False)
    s = [x for x in lines if x.startswith("10s groups=")][0]
    assert "cfg:1" in s and "t28:1" in s and "t1:1" in s


def _second_line(lines):
    return [x for x in lines if x.startswith("10s groups=")][0]


def test_dropped_incomplete_groups_are_told_apart_from_no_intra():
    lines, clk = [], _Clock()
    d = VideoDiag(lines.append, clk)
    d.note_group(0xAA, 1, 900, 0)
    d.note_au(0xAA, [_slice(1, 5)], False)
    d.note_group(0xAA, 40, 52000, 2)             # a big group with gaps: dropped
    d.note_drop("incomplete")
    d.note_group(0xBB, 3, 3000, 0, mapped=False)
    d.note_drop("unmapped")
    d.note_fir(0xAA)
    clk.t += 11
    d.note_group(0xAA, 1, 800, 0)
    s = _second_line(lines)
    assert "groups=4 gappy=1 gaps=2 max_pkts=40 gappy_max_pkts=40" in s
    assert "gappy_max_kb=50" in s
    assert "drop=incomplete:1,unmapped:1" in s
    assert "fir_to=000000aa" in s and "seen=000000aa" in s and "unmapped=000000bb" in s


def test_summary_prints_even_when_no_au_ever_arrives():
    lines, clk = [], _Clock()
    d = VideoDiag(lines.append, clk)
    d.note_fir(7)
    clk.t += 11
    d.note_fir(7)
    assert any(x.startswith("10s aus=0") for x in lines)


def test_stap_a_layout_tells_rfc_from_don_prefixed():
    nal_a, nal_b = b"\x06\x05\x01\x00", b"\x41\x9a\x00\x10\x20"
    std = b"\x18" + len(nal_a).to_bytes(2, "big") + nal_a + len(nal_b).to_bytes(2, "big") + nal_b
    don = b"\x18\x00\x07" + std[1:]
    assert stap_a_layout(std) == "std"
    assert stap_a_layout(don) == "don"
    assert stap_a_layout(b"\x18\xff") == "neither"
    lines, clk = [], _Clock()
    d = VideoDiag(lines.append, clk)
    d.note_payloads([std, std, don])
    clk.t += 11
    d.note_fir()
    s = _second_line(lines)
    assert "t24:3" in s and "stap=don:1,std:2" in s


def test_lines_pass_the_gateway_launcher_filter_shape():
    """No word the launcher's never-list drops, only characters it keeps,
    and every line under its 300 character cut, even in a busy window."""
    import re
    lines, clk = [], _Clock()
    d = VideoDiag(lines.append, clk)
    d.note_answer("F1=1 F5.f4=3840 F5.f5=2160")
    d.note_config(_sps(), b"\x68\xee")
    d.note_burst({0: [_slice(1, 5)]}, {})
    d.note_payloads([b"\x92abc", b"\x7c\x85xx", b"\x78zz", b"\x41zz", b"\x18\x00\x01\x41",
                     b"\x18\x00\x02\x41\x00"])
    for i in range(6):
        d.note_group(0x1000 + i, 30, 40000, 1, mapped=i < 3)
        d.note_au(0x1000 + i, [bytes([6, 6, 1]), _slice(1, 5), _slice(5, 7)], i == 4)
        for reason in ("incomplete", "unmapped", "empty", "repair", "nomarker"):
            d.note_drop(reason)
        d.note_fir(0x2000 + i)
    clk.t += 11
    d.note_au(0x1000, [_slice(1, 5)], False)
    assert len(lines) > 6
    for x in lines:
        text = "video diag: " + x
        assert len(text) <= 300, text
        for bad in ("pass", "Password", "secret", "ticket", "token", "key="):
            assert bad not in text, (bad, text)
        assert re.sub(r"[^A-Za-z0-9 ._:()/,\[\]#%=+;-]", "", text) == text, text
