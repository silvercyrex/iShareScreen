# Added by the HPG fork (https://github.com/silvercyrex/iShareScreen), 2026-11.
"""Safe diagnostics for the H.264 pass-through: what the Mac really sends.

Everything logged here is a number or a short name taken from stream headers
(NAL types, slice types, SPS fields, packet sizes). Never picture data, keys,
tickets or any text from the network. Lines start with "video diag:".

Why it exists: on an Intel Mac the bridge receives frames but never sees a
keyframe, and the ordinary log cannot say whether the Mac sends no intra
picture at all, an intra picture the keyframe test misses, or another codec.
"""
from __future__ import annotations

import struct
import time
from collections import Counter
from typing import Callable, Iterable, Optional

from .avc_nalu import avc_sps_size
from .bitstream import BitReader, remove_emulation_prevention

PREFIX = "video diag: "
# cap on the lines written before the steady 10 s summaries start, per session
_EARLY_LINES = 24
_SUMMARY_S = 10.0
_SLICE_NAMES = {0: "P", 1: "B", 2: "I", 3: "SP", 4: "SI"}


def sps_summary(sps: bytes) -> str:
    """Profile, level, chroma, bit depth, size and reference fields of an
    H.264 SPS (raw NAL, no start code), as 'k=v' text. 'unparsed' on junk."""
    try:
        if len(sps) < 5 or (sps[0] & 0x1F) != 7:
            return "unparsed(not an SPS)"
        profile, compat, level = sps[1], sps[2], sps[3]
        br = BitReader(remove_emulation_prevention(sps[4:]))
        sps_id = br.read_ue()
        chroma, bd_luma, bd_chroma = 1, 8, 8
        if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
            chroma = br.read_ue()
            if chroma == 3:
                br.read1()                       # separate_colour_plane_flag
            bd_luma = 8 + br.read_ue()
            bd_chroma = 8 + br.read_ue()
            br.read1()                           # qpprime_y_zero_transform_bypass
            if br.read1():                       # seq_scaling_matrix_present
                for i in range(8 if chroma != 3 else 12):
                    if br.read1():
                        size = 16 if i < 6 else 64
                        last = nxt = 8
                        for _ in range(size):
                            if nxt != 0:
                                nxt = (last + br.read_se()) % 256
                            last = last if nxt == 0 else nxt
        log2_fn = br.read_ue() + 4
        poc_type = br.read_ue()
        if poc_type == 0:
            br.read_ue()
        elif poc_type == 1:
            br.read1()
            br.read_se()
            br.read_se()
            for _ in range(br.read_ue()):
                br.read_se()
        refs = br.read_ue()
        br.read1()                               # gaps_in_frame_num_allowed
        w_mbs = br.read_ue() + 1
        h_map = br.read_ue() + 1
        frame_mbs_only = br.read1()
        h_mbs = h_map * (2 - frame_mbs_only)
        return ("profile=%d constraint=0x%02x level=%d sps_id=%d chroma=%d "
                "bits=%d/%d log2_frame_num=%d poc_type=%d refs=%d "
                "mbs=%dx%d frame_mbs_only=%d" % (
                    profile, compat, level, sps_id, chroma, bd_luma,
                    bd_chroma, log2_fn, poc_type, refs, w_mbs, h_mbs,
                    frame_mbs_only))
    except Exception:
        return "unparsed"


def slice_kind(nal: bytes) -> Optional[tuple[str, int]]:
    """(kind, first_mb) of a type 1 or 5 slice NAL: kind is I P B SP SI,
    prefixed 'IDR-' for type 5. None for other NAL types or a short NAL."""
    if len(nal) < 2:
        return None
    t = nal[0] & 0x1F
    if t not in (1, 5):
        return None
    try:
        br = BitReader(remove_emulation_prevention(nal[1:33]))
        first_mb = br.read_ue()
        st = br.read_ue() % 5
    except Exception:
        return None
    kind = _SLICE_NAMES.get(st, "?")
    return ("IDR-" + kind if t == 5 else kind), first_mb


def sei_has_recovery_point(nal: bytes) -> bool:
    """True if an SEI NAL (type 6) carries a recovery point message
    (payload type 6): a stream can start there without an IDR."""
    try:
        data = remove_emulation_prevention(nal[1:])
        pos = 0
        while pos + 2 <= len(data):
            ptype = 0
            while data[pos] == 0xFF:
                ptype += 255
                pos += 1
            ptype += data[pos]
            pos += 1
            psize = 0
            while data[pos] == 0xFF:
                psize += 255
                pos += 1
            psize += data[pos]
            pos += 1
            if ptype == 6:
                return True
            pos += psize
    except Exception:
        pass
    return False


def avc_entry_summary(payload: bytes) -> str:
    """The `avc1` sample entry around an Apple avcC config (0x92): its
    width/height, child box names and any clean-aperture (clap) crop, as
    'entry=WxH boxes=a,b clap=WxH,dx,dy'. Sizes and box names only."""
    try:
        a1 = payload.find(b"avc1")
        if a1 < 0 or a1 + 82 > len(payload):
            return "entry=-"
        end = len(payload)
        if a1 >= 4:
            size = struct.unpack(">I", payload[a1 - 4:a1])[0]
            if 86 <= size and a1 - 4 + size <= end:
                end = a1 - 4 + size
        w, h = struct.unpack(">HH", payload[a1 + 28:a1 + 32])
        names, clap = [], "-"
        pos = a1 + 82
        while pos + 8 <= end and len(names) < 8:
            bsize = struct.unpack(">I", payload[pos:pos + 4])[0]
            name = "".join(chr(c) if chr(c).isalnum() else "_"
                           for c in payload[pos + 4:pos + 8])
            names.append(name)
            if name == "clap" and bsize >= 40 and pos + 40 <= end:
                v = struct.unpack(">IIIIiIiI", payload[pos + 8:pos + 40])

                def frac(n, d):
                    return int(n / d) if d else 0
                clap = "%dx%d,%d,%d" % (frac(v[0], v[1]), frac(v[2], v[3]),
                                        frac(v[4], v[5]), frac(v[6], v[7]))
            if bsize < 8:
                break
            pos += bsize
        return "entry=%dx%d boxes=%s clap=%s" % (w, h, ",".join(names) or "-", clap)
    except Exception:
        return "entry=-"


def stap_a_layout(payload: bytes) -> str:
    """Which STAP-A layout a type 24 payload parses as: 'std' (RFC 6184,
    sizes right after the 1-byte header), 'don' (a 2-byte DON first, as
    reassemble_h264 reads it), 'both' or 'neither'. Sizes only, no data."""
    def fits(pos: int) -> bool:
        n, units = len(payload), 0
        while pos + 2 <= n:
            size = struct.unpack(">H", payload[pos:pos + 2])[0]
            pos += 2
            if size == 0 or pos + size > n:
                return False
            pos += size
            units += 1
        return units > 0 and pos == n
    std, don = fits(1), fits(3)
    return "both" if std and don else "std" if std else "don" if don else "neither"


class VideoDiag:
    """Counts what arrives, writes a few early lines and one summary / 10 s.

    `emit` takes one finished line (without the prefix); `clock` is
    time.monotonic by default (tests pass their own)."""

    def __init__(self, emit: Callable[[str], None],
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._emit = emit
        self._clock = clock
        self._early = 0
        self._t0 = clock()
        self._last_summary = self._t0
        self._reset_window()
        self.total_aus = 0
        self.total_keys = 0
        self.total_firs = 0
        self._first_key_t: Optional[float] = None
        self._last_key_t: Optional[float] = None
        self._sps_seen: set[bytes] = set()
        self._cfg_seen: set[tuple] = set()

    def _reset_window(self) -> None:
        self.w_aus = 0
        self.w_bytes = 0
        self.w_max_au = 0
        self.w_nal = Counter()
        self.w_slice = Counter()
        self.w_keys = 0
        self.w_sei_rp = 0
        self.w_first_mb_nonzero = 0
        self.w_multi_slice = 0
        self.w_firs = 0
        self.w_ssrcs: set[int] = set()
        # whole-group view, before any drop: tells "no intra picture sent"
        # from "intra picture arrived incomplete and was dropped"
        self.w_groups = 0
        self.w_groups_gappy = 0
        self.w_gaps = 0
        self.w_max_pkts = 0
        self.w_max_pkts_gappy = 0
        self.w_max_bytes_gappy = 0
        self.w_drop = Counter()
        self.w_seen_ok: set[int] = set()
        self.w_seen_unmapped: set[int] = set()
        self.w_fir_targets: set[int] = set()
        self.w_rtp_types = Counter()
        self.w_stap = Counter()

    def _early_line(self, text: str) -> None:
        if self._early < _EARLY_LINES:
            self._early += 1
            self._emit(text)

    # -- inputs ----------------------------------------------------------
    def note_answer(self, text: str) -> None:
        self._early_line("media answer " + text)

    def note_config(self, sps: Optional[bytes], pps: Optional[bytes]) -> None:
        """The Mac's avcC config packet (0x92), once per distinct SPS."""
        if sps is None or sps in self._sps_seen:
            return
        self._sps_seen.add(sps)
        self._early_line("avcC sps %s sps_len=%d pps_len=%d" % (
            sps_summary(sps), len(sps), len(pps or b"")))
        # Codec parameters only (profile, size, VUI); shows what the SPS
        # rewrite for browsers starts from.
        self._early_line("avcC sps_hex=%s" % sps[:64].hex())

    def note_live_config(self, ssrc: int, mapped: bool, in_use: bool,
                         sps: bytes, pps: bytes, payload: bytes) -> None:
        """HPG fork: an avcC config seen in the stream (any SSRC, before the
        unmapped drop), once per distinct config and SSRC. Not limited to the
        early lines: a Mac can switch to a new stream with its own config
        well after the start."""
        entry = avc_entry_summary(payload)
        key = (ssrc, sps, pps, entry)
        if key in self._cfg_seen or len(self._cfg_seen) >= 32:
            return
        self._cfg_seen.add(key)
        size = avc_sps_size(sps)
        self._emit(("avcC cfg ssrc=%08x mapped=%d in_use=%d size=%s %s %s" % (
            ssrc, int(mapped), int(in_use),
            "%dx%d" % size if size else "-", entry, sps_summary(sps)))[:288])
        self._emit("avcC cfg ssrc=%08x sps_hex=%s pps_hex=%s" % (
            ssrc, sps[:64].hex(), pps[:32].hex()))

    def note_payloads(self, payloads: Iterable[bytes]) -> None:
        """First bytes of the RTP payloads (packetisation type, never data)."""
        payloads = list(payloads)
        for p in payloads:
            if not p:
                continue
            b0 = p[0]
            self.w_rtp_types[("cfg" if b0 == 0x92 else "t%d" % (b0 & 0x1F))] += 1
            if b0 != 0x92 and (b0 & 0x1F) == 24:
                self.w_stap[stap_a_layout(p)] += 1
        if self._early < 4:
            heads = [p[:4].hex() for p in payloads[:6] if p]
            if heads:
                self._early_line("rtp payload heads %s" % ",".join(heads))

    def note_group(self, ssrc: int, packets: int, nbytes: int, gaps: int,
                   mapped: bool = True) -> None:
        """One RTP timestamp group as it arrives, before any drop: packet
        count, payload bytes and the number of sequence gaps in it."""
        self.w_groups += 1
        (self.w_seen_ok if mapped else self.w_seen_unmapped).add(ssrc)
        self.w_max_pkts = max(self.w_max_pkts, packets)
        if gaps:
            self.w_groups_gappy += 1
            self.w_gaps += gaps
            self.w_max_pkts_gappy = max(self.w_max_pkts_gappy, packets)
            self.w_max_bytes_gappy = max(self.w_max_bytes_gappy, nbytes)
        self.maybe_summary()

    def note_drop(self, reason: str) -> None:
        """An AU the session dropped: 'unmapped', 'incomplete', 'empty',
        'repair' (gaps left after the repair wait) or 'nomarker'."""
        self.w_drop[reason] += 1

    def note_au(self, ssrc: int, nalus: list[bytes], is_key: bool) -> None:
        now = self._clock()
        self.total_aus += 1
        self.w_aus += 1
        self.w_ssrcs.add(ssrc)
        size = sum(len(n) for n in nalus)
        self.w_bytes += size
        self.w_max_au = max(self.w_max_au, size)
        slices = 0
        for n in nalus:
            if not n:
                continue
            t = n[0] & 0x1F
            self.w_nal[t] += 1
            if t == 6 and sei_has_recovery_point(n):
                self.w_sei_rp += 1
            sk = slice_kind(n)
            if sk is not None:
                slices += 1
                self.w_slice[sk[0]] += 1
                if sk[1] != 0:
                    self.w_first_mb_nonzero += 1
        if slices > 1:
            self.w_multi_slice += 1
        if self.total_aus <= 3:
            self._early_line("au#%d ssrc=0x%08x bytes=%d nals=%s intra=%s" % (
                self.total_aus, ssrc, size,
                ",".join("%d:%d" % (n[0] & 0x1F, len(n)) for n in nalus if n)[:120],
                "yes" if is_key else "no"))
        if is_key:
            self.total_keys += 1
            self.w_keys += 1
            if self._first_key_t is None:
                self._first_key_t = now
                self._early_line(
                    "first keyframe after %.1fs, %d AUs, %d FIRs sent, bytes=%d "
                    "slice=%s" % (now - self._t0, self.total_aus, self.total_firs,
                                  size, _fmt(self.w_slice)))
            self._last_key_t = now
        self.maybe_summary()

    def note_burst(self, tile_nalus: dict, last_idr: dict) -> None:
        """What the session-start burst held, per tile."""
        for ti in sorted(tile_nalus):
            nals = Counter()
            kinds = Counter()
            for n in tile_nalus[ti]:
                if n:
                    nals[n[0] & 0x1F] += 1
                    sk = slice_kind(bytes(n))
                    if sk:
                        kinds[sk[0]] += 1
            self._early_line("burst tile %d nal=%s slice=%s idr_nal=%s" % (
                ti, _fmt(nals), _fmt(kinds),
                ti in last_idr))
        if not tile_nalus:
            self._early_line("burst held no picture NALs")

    def note_fir(self, target_ssrc: Optional[int] = None) -> None:
        self.total_firs += 1
        self.w_firs += 1
        if target_ssrc is not None:
            self.w_fir_targets.add(target_ssrc)
        self.maybe_summary()

    # -- output ----------------------------------------------------------
    def maybe_summary(self) -> None:
        now = self._clock()
        if now - self._last_summary < _SUMMARY_S:
            return
        self._last_summary = now
        since_key = ("never" if self._last_key_t is None
                     else "%.1fs ago" % (now - self._last_key_t))
        self._emit(
            "10s aus=%d kb=%d max_kb=%d keyframes=%d total=%d last=%s firs=%d "
            "nal=%s slice=%s sei_rp=%d firstmb_nz=%d multi=%d" % (
                self.w_aus, self.w_bytes // 1024, self.w_max_au // 1024,
                self.w_keys, self.total_keys, since_key, self.w_firs,
                _fmt(self.w_nal), _fmt(self.w_slice), self.w_sei_rp,
                self.w_first_mb_nonzero, self.w_multi_slice))
        self._emit(
            "10s groups=%d gappy=%d gaps=%d max_pkts=%d gappy_max_pkts=%d "
            "gappy_max_kb=%d drop=%s fir_to=%s seen=%s unmapped=%s rtp=%s "
            "stap=%s" % (
                self.w_groups, self.w_groups_gappy, self.w_gaps,
                self.w_max_pkts, self.w_max_pkts_gappy,
                self.w_max_bytes_gappy // 1024, _fmt(self.w_drop),
                _fmt_ssrcs(self.w_fir_targets), _fmt_ssrcs(self.w_seen_ok),
                _fmt_ssrcs(self.w_seen_unmapped), _fmt(self.w_rtp_types),
                _fmt(self.w_stap)))
        self._reset_window()


def _fmt(counter) -> str:
    """'a:1,b:2' text (the launcher strips braces and quotes, so none here)."""
    return ",".join("%s:%s" % (k, v) for k, v in sorted(counter.items(), key=lambda kv: str(kv[0]))) or "-"


def _fmt_ssrcs(ssrcs, limit: int = 3) -> str:
    items = sorted(ssrcs)
    text = ",".join("%08x" % s for s in items[:limit]) or "-"
    return text + ("+%d" % (len(items) - limit) if len(items) > limit else "")


__all__ = ["PREFIX", "VideoDiag", "avc_entry_summary", "sps_summary",
           "slice_kind", "sei_has_recovery_point", "stap_a_layout"]
