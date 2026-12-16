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


def avc_ref_params(sps: bytes, pps: bytes) -> Optional[dict]:
    """The SPS/PPS fields a slice header's reference syntax depends on
    (H.264 7.3.2.1, 7.3.2.2). None if either can't be read."""
    try:
        br = BitReader(remove_emulation_prevention(sps[1:]))
        profile = br.read(8)
        br.read(16)                              # constraint flags, level
        br.read_ue()                             # sps_id
        chroma, separate = 1, 0
        if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
            chroma = br.read_ue()
            if chroma == 3:
                separate = br.read1()
            br.read_ue()
            br.read_ue()
            br.read1()
            if br.read1():                       # scaling lists: not handled
                return None
        p = {"chroma": 0 if separate else chroma, "separate": separate,
             "log2_fn": br.read_ue() + 4, "poc_type": br.read_ue(),
             "log2_poc": 0, "dpoc_zero": 1}
        if p["poc_type"] == 0:
            p["log2_poc"] = br.read_ue() + 4
        elif p["poc_type"] == 1:
            p["dpoc_zero"] = br.read1()
            br.read_se()
            br.read_se()
            for _ in range(br.read_ue()):
                br.read_se()
        p["max_refs"] = br.read_ue()
        br.read1()
        br.read_ue()
        br.read_ue()
        p["frame_mbs_only"] = br.read1()
        pr = BitReader(remove_emulation_prevention(pps[1:]))
        pr.read_ue()                             # pps_id
        pr.read_ue()                             # sps_id
        pr.read1()                               # entropy_coding_mode
        p["bottom_poc"] = pr.read1()
        if pr.read_ue():                         # slice groups: not handled
            return None
        p["l0_default"] = pr.read_ue() + 1
        p["l1_default"] = pr.read_ue() + 1
        p["wp"] = pr.read1()
        p["wbi"] = pr.read(2)
        pr.read_se()
        pr.read_se()
        pr.read_se()
        pr.read1()                               # deblocking_filter_control
        pr.read1()                               # constrained_intra_pred
        p["redundant"] = pr.read1()
        return p
    except Exception:
        return None


def parse_slice_header(nal: bytes, p: dict) -> Optional[dict]:
    """The reference-related fields of one slice header (H.264 7.3.3):
    first_mb, slice type (0 P, 1 B, 2 I, 3 SP, 4 SI), frame_num, IDR, active
    l0 references, list reorders [(idc, value)], memory management ops
    [(op, args...)], whether marking is adaptive, IDR long-term flag,
    nal_ref_idc != 0. None if unreadable."""
    try:
        t = nal[0] & 0x1F
        if t not in (1, 5):
            return None
        data = remove_emulation_prevention(nal[1:129])
        br = BitReader(data)
        first_mb = br.read_ue()
        st = br.read_ue() % 5
        br.read_ue()                             # pps_id
        if p["separate"]:
            br.read(2)
        frame_num = br.read(p["log2_fn"])
        field = 0
        if not p["frame_mbs_only"]:
            field = br.read1()
            if field:
                br.read1()
        if t == 5:
            br.read_ue()                         # idr_pic_id
        if p["poc_type"] == 0:
            br.read(p["log2_poc"])
            if p["bottom_poc"] and not field:
                br.read_se()
        elif p["poc_type"] == 1 and not p["dpoc_zero"]:
            br.read_se()
            if p["bottom_poc"] and not field:
                br.read_se()
        if p["redundant"]:
            br.read_ue()
        if st == 1:
            br.read1()                           # direct_spatial_mv_pred
        l0, l1 = p["l0_default"], p["l1_default"]
        if st in (0, 1, 3):
            if br.read1():                       # num_ref_idx_active_override
                l0 = br.read_ue() + 1
                if st == 1:
                    l1 = br.read_ue() + 1
        mods: list[tuple[int, int]] = []
        for lx in range(2 if st == 1 else 1 if st in (0, 3) else 0):
            if br.read1():
                for _ in range(64):
                    idc = br.read_ue()
                    if idc == 3:
                        break
                    v = br.read_ue()
                    if lx == 0:
                        mods.append((idc, v))
        if (p["wp"] and st in (0, 3)) or (p["wbi"] == 1 and st == 1):
            br.read_ue()
            if p["chroma"]:
                br.read_ue()
            for n in ((l0, l1) if st == 1 else (l0,)):
                for _ in range(n):
                    if br.read1():
                        br.read_se()
                        br.read_se()
                    if p["chroma"] and br.read1():
                        for _ in range(4):
                            br.read_se()
        mmco: list[tuple] = []
        idr_lt = None
        adaptive = False
        is_ref = bool(nal[0] & 0x60)
        if is_ref:
            if t == 5:
                br.read1()                       # no_output_of_prior_pics
                idr_lt = br.read1()
            elif br.read1():                     # adaptive_ref_pic_marking
                adaptive = True
                for _ in range(64):
                    op = br.read_ue()
                    if op == 0:
                        break
                    n_args = {1: 1, 2: 1, 3: 2, 4: 1, 6: 1}.get(op, 0)
                    mmco.append((op,) + tuple(br.read_ue() for _ in range(n_args)))
        # BitReader stops at the end instead of running past it; a real
        # header is always followed by slice data.
        if br.pos >= len(data) * 8:
            return None
        return {"first_mb": first_mb, "type": st, "frame_num": frame_num,
                "idr": t == 5, "active": l0 if st in (0, 1, 3) else 0,
                "mods": mods, "mmco": mmco, "adaptive": adaptive,
                "idr_lt": idr_lt, "is_ref": is_ref}
    except Exception:
        return None


def slice_refs(nal: bytes, p: dict) -> Optional[tuple]:
    """How one slice uses reference pictures: (active refs, list reorders by
    short-term / long-term number, memory management ops, IDR marked
    long-term or None, nal_ref_idc != 0). None if unreadable."""
    h = parse_slice_header(nal, p)
    if h is None:
        return None
    mod_lt = sum(1 for idc, _ in h["mods"] if idc == 2)
    return (h["active"], len(h["mods"]) - mod_lt, mod_lt,
            tuple(m[0] for m in h["mmco"]), h["idr_lt"], h["is_ref"])


class DpbSim:
    """HPG fork: replays a decoder's reference bookkeeping (H.264 8.2.4,
    8.2.5; frames only) from slice headers, to count what a spec-following
    decoder would find wrong in the stream. Holds picture numbers only."""

    def __init__(self, max_refs: int, log2_fn: int) -> None:
        self.max_refs = max(1, max_refs)
        self.max_fn = 1 << log2_fn
        self.counts = Counter()
        self._next_id = 0
        self.reset()

    def reset(self) -> None:
        self.active = False                      # until the first IDR
        self.st: list[tuple[int, int]] = []      # (frame_num, picture id)
        self.lt: dict[int, int] = {}             # LongTermFrameIdx -> id
        self.max_lt_idx: Optional[int] = None
        self.prev_ref_fn: Optional[int] = None

    def _wrap(self, fn: int, cur: int) -> int:
        return fn - self.max_fn if fn > cur else fn

    def _st_by_picnum(self, pic_num: int, cur: int) -> Optional[int]:
        for i, (fn, _pid) in enumerate(self.st):
            if self._wrap(fn, cur) == pic_num:
                return i
        return None

    def picture(self, h: dict) -> Optional[int]:
        """Feed one picture's first slice. Returns the id of the picture its
        list entry 0 points at (P/SP), else None."""
        c = self.counts
        cur = h["frame_num"]
        if h["idr"]:
            self.st, self.lt, self.max_lt_idx = [], {}, None
            self.active = True
        elif not self.active:
            return None
        elif (self.prev_ref_fn is not None and cur != self.prev_ref_fn
              and cur != (self.prev_ref_fn + 1) % self.max_fn):
            c["fn_gap"] += 1
        c["frames"] += 1
        pid = self._next_id
        self._next_id += 1
        ref0 = None
        if h["type"] in (0, 3) and not h["idr"]:
            init = [p for _fn, p in sorted(self.st, key=lambda e: -self._wrap(e[0], cur))]
            init += [self.lt[k] for k in sorted(self.lt)]
            n = max(1, h["active"])
            lst: list[Optional[int]] = (init + [None] * n)[:n]
            ref_idx, pred = 0, cur
            for idc, v in h["mods"]:
                if idc in (0, 1):
                    no_wrap = pred - (v + 1) if idc == 0 else pred + (v + 1)
                    no_wrap %= self.max_fn
                    pred = no_wrap
                    i = self._st_by_picnum(self._wrap(no_wrap, cur), cur)
                    target = self.st[i][1] if i is not None else None
                    if target is None:
                        c["st_missing"] += 1
                else:
                    target = self.lt.get(v)
                    if target is None:
                        c["lt_missing"] += 1
                rest = [x for x in lst[ref_idx:] if x is None or x != target]
                lst = (lst[:ref_idx] + [target] + rest)[:n]
                ref_idx += 1
            ref0 = lst[0]
            if ref0 is None and not h["mods"]:
                c["st_missing"] += 1
        if h["is_ref"]:
            self._mark(h, cur, pid)
            self.prev_ref_fn = cur
        return ref0

    def _mark(self, h: dict, cur: int, pid: int) -> None:
        c = self.counts
        if h["idr"]:
            if h["idr_lt"]:
                self.lt, self.max_lt_idx = {0: pid}, 0
            else:
                self.st = [(cur, pid)]
            return
        cur_lt = False
        if h["adaptive"]:
            for op, *a in h["mmco"]:
                if op in (1, 3):
                    i = self._st_by_picnum(cur - (a[0] + 1), cur)
                    if i is None:
                        c["mmco_bad"] += 1
                        continue
                    _fn, p = self.st.pop(i)
                    if op == 3:
                        self.lt[a[1]] = p
                elif op == 2:
                    if self.lt.pop(a[0], None) is None:
                        c["mmco_bad"] += 1
                elif op == 4:
                    self.max_lt_idx = a[0] - 1 if a[0] else None
                    for k in [k for k in self.lt
                              if self.max_lt_idx is None or k > self.max_lt_idx]:
                        del self.lt[k]
                elif op == 5:
                    self.st, self.lt, self.max_lt_idx = [], {}, None
                elif op == 6:
                    if self.max_lt_idx is None or a[0] > self.max_lt_idx:
                        c["mmco_bad"] += 1
                    self.lt[a[0]] = pid
                    cur_lt = True
        elif len(self.st) + len(self.lt) >= self.max_refs:
            if self.st:
                self.st.remove(min(self.st, key=lambda e: self._wrap(e[0], cur)))
            else:
                c["over"] += 1
        if not cur_lt:
            self.st.append((cur, pid))
        if len(self.st) + len(self.lt) > self.max_refs:
            c["over"] += 1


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
                 clock: Callable[[], float] = time.monotonic,
                 keycheck: bool = False, swcheck: bool = False,
                 on_broken: Optional[Callable[[bool], None]] = None) -> None:
        self._emit = emit
        self._clock = clock
        self._early = 0
        self._t0 = clock()
        self._last_summary = self._t0
        self._reset_window()
        self.total_aus = 0
        self.total_keys = 0
        self.total_firs = 0
        self.total_groups = 0
        self.total_unmapped = 0
        self._first_key_t: Optional[float] = None
        self._last_key_t: Optional[float] = None
        self._sps_seen: set[bytes] = set()
        self._ref_params: Optional[dict] = None
        # HPG fork: reference bookkeeping replayed with the SPS's count and
        # with 16 (what the browser is told by default); see DpbSim.
        self._sims: Optional[tuple] = None
        self._sim_ssrc: Optional[int] = None
        self.w_diff16 = 0
        # HPG fork: each keyframe decoded again in software (see keycheck).
        self._params: tuple = (None, None)
        self._keycheck = None
        if keycheck:
            from .keycheck import KeyCheck
            self._keycheck = KeyCheck(emit)
        # every frame decoded in software, see keycheck.SwCheck
        self._swcheck = None
        if swcheck:
            from .keycheck import SwCheck
            self._swcheck = SwCheck(on_broken)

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
        # HPG fork: how slices use reference pictures (see slice_refs)
        self.w_ref_active = Counter()
        self.w_ref_mod = Counter()
        self.w_mmco = Counter()
        self.w_idr_lt = Counter()
        self.w_nonref = 0
        self.w_ref_unparsed = 0
        self.w_diff16 = 0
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
        if sps and pps:
            self._params = (sps, pps)
            self._ref_params = avc_ref_params(sps, pps)
            p = self._ref_params
            self._sims = (None if p is None else
                          (DpbSim(p["max_refs"], p["log2_fn"]), DpbSim(16, p["log2_fn"])))
        if sps is None or sps in self._sps_seen:
            return
        self._sps_seen.add(sps)
        self._early_line("avcC sps %s sps_len=%d pps_len=%d" % (
            sps_summary(sps), len(sps), len(pps or b"")))
        # Codec parameters only (profile, size, VUI); shows what the SPS
        # rewrite for browsers starts from.
        self._early_line("avcC sps_hex=%s" % sps[:64].hex())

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
        self.total_groups += 1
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
        if reason == "unmapped":
            self.total_unmapped += 1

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
                if self._ref_params is not None:
                    self._note_refs(ssrc, n)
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
            if self._keycheck is not None:
                self._keycheck.submit(*self._params, nalus)
        if self._swcheck is not None:
            self._swcheck.submit(*self._params, nalus, is_key)
        self.maybe_summary()

    def _note_refs(self, ssrc: int, nal: bytes) -> None:
        h = parse_slice_header(nal, self._ref_params)
        if h is None:
            self.w_ref_unparsed += 1
            return
        self.w_ref_active[h["active"]] += 1
        for idc, _v in h["mods"]:
            self.w_ref_mod["lt" if idc == 2 else "st"] += 1
        for m in h["mmco"]:
            self.w_mmco[m[0]] += 1
        if h["idr_lt"] is not None:
            self.w_idr_lt[h["idr_lt"]] += 1
        if not h["is_ref"]:
            self.w_nonref += 1
        if self._sims is None or h["first_mb"] != 0:
            return
        if ssrc != self._sim_ssrc:               # a new encoder generation
            self._sim_ssrc = ssrc
            for sim in self._sims:
                sim.reset()
        r_sps, r_16 = (sim.picture(h) for sim in self._sims)
        if self._sims[0].active and r_sps != r_16:
            self.w_diff16 += 1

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
        if self._ref_params is not None:
            self._emit(
                "10s refs sps_max=%d active=%s mod=%s mmco=%s idr_lt=%s "
                "nonref=%d unparsed=%d" % (
                    self._ref_params["max_refs"], _fmt(self.w_ref_active),
                    _fmt(self.w_ref_mod), _fmt(self.w_mmco),
                    _fmt(self.w_idr_lt), self.w_nonref, self.w_ref_unparsed))
        if self._sims is not None:
            c, c16 = (sim.counts for sim in self._sims)
            self._emit(
                "10s dpb frames=%d fn_gap=%d st_missing=%d lt_missing=%d "
                "mmco_bad=%d over=%d diff16=%d missing16=%d" % (
                    c["frames"], c["fn_gap"], c["st_missing"], c["lt_missing"],
                    c["mmco_bad"], c["over"], self.w_diff16,
                    c16["st_missing"] + c16["lt_missing"]))
            for sim in self._sims:
                sim.counts = Counter()
        if self._swcheck is not None:
            self._emit("10s " + self._swcheck.summary())
        self._reset_window()


def _fmt(counter) -> str:
    """'a:1,b:2' text (the launcher strips braces and quotes, so none here)."""
    return ",".join("%s:%s" % (k, v) for k, v in sorted(counter.items(), key=lambda kv: str(kv[0]))) or "-"


def _fmt_ssrcs(ssrcs, limit: int = 3) -> str:
    items = sorted(ssrcs)
    text = ",".join("%08x" % s for s in items[:limit]) or "-"
    return text + ("+%d" % (len(items) - limit) if len(items) > limit else "")


__all__ = ["PREFIX", "VideoDiag", "DpbSim", "avc_ref_params",
           "parse_slice_header", "slice_refs",
           "sps_summary", "slice_kind", "sei_has_recovery_point",
           "stap_a_layout"]
