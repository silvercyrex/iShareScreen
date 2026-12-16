"""HPG fork: decode each keyframe again in software, off the receive path,
and report numbers only: libav's own decode errors and where the first one
sits, plus the average brightness of the bottom macroblock rows.

WS1906 (Intel, 2560x1440) shows a green bar along the bottom of the picture
in every browser while the stream arrives whole and the browsers report no
decode error. This tells "the keyframe's bytes are already bad" (errors here)
from "the browser side loses them" (clean here). Nothing of the picture is
kept or logged beyond the per-row averages."""
from __future__ import annotations

import logging
import queue
import re
import threading
import time
import zlib
from typing import Callable, Optional

log = logging.getLogger(__name__)

_START = b"\x00\x00\x00\x01"
_BOTTOM_ROWS = 6
_MB_POS = re.compile(r"(?:MB|at) (\d+) (\d+)")
_CONCEAL = re.compile(r"concealing (\d+) DC, (\d+) AC, (\d+) MV")
_BYTESTREAM = re.compile(r"bytestream (-?\d+)")


def parse_errors(logs, error_level: int) -> dict:
    """libav's messages from one decode: macroblock errors, the first broken
    macroblock, the rows they sit in and how far the decoder read past the
    end of the slice data (`short`, bytes; 0 = it didn't)."""
    out = {"mb_err": 0, "first_err": None, "conceal": None, "other_err": 0,
           "rows": [], "short": 0}
    for level, _name, msg in logs:
        if level > error_level:
            continue
        m = _CONCEAL.search(msg)
        if m:
            out["conceal"] = tuple(int(g) for g in m.groups())
            continue
        if "error while decoding MB" in msg:
            out["mb_err"] += 1
            b = _BYTESTREAM.search(msg)
            if b and int(b.group(1)) < 0:
                out["short"] = max(out["short"], -int(b.group(1)))
        else:
            out["other_err"] += 1
        pos = _MB_POS.search(msg)
        if pos:
            out["rows"].append(int(pos.group(2)))
            if out["first_err"] is None:
                out["first_err"] = (int(pos.group(1)), int(pos.group(2)))
    return out


def check_keyframe(sps: bytes, pps: bytes, nalus: list[bytes]) -> dict:
    """Decode one keyframe with a fresh single-threaded software decoder.

    Single-threaded so every libav message is raised on this thread and
    av.logging.Capture(local=True) keeps it away from the session's own
    concealment handler (which would otherwise send FIRs)."""
    import av
    import av.logging as avlog
    import numpy as np

    body = b"".join(nalus)
    out = {"kf_bytes": len(body), "crc": zlib.crc32(body), "decoded": 0,
           "bottom": [], "ms": 0}
    failed = 0
    data = b"".join(_START + n for n in (sps, pps, *nalus) if n)
    if avlog.get_level() is None:      # PyAV drops every libav message then
        avlog.set_level(avlog.WARNING)
    t0 = time.perf_counter()
    frames = []
    with avlog.Capture(local=True) as logs:
        try:
            ctx = av.CodecContext.create("h264", "r")
            ctx.thread_count = 1
            frames = list(ctx.decode(av.Packet(data)))
            try:
                frames += list(ctx.decode(None))
            except Exception:
                pass
        except Exception:
            failed = 1
    out["ms"] = int((time.perf_counter() - t0) * 1000)
    out.update(parse_errors(logs, avlog.ERROR))
    out["other_err"] += failed
    if frames:
        f = frames[0]
        out["decoded"] = len(frames)
        plane = f.planes[0]
        y = np.frombuffer(plane, np.uint8).reshape(-1, plane.line_size)[:f.height, :f.width]
        rows = f.height // 16
        out["bottom"] = [int(y[r * 16:(r + 1) * 16].mean())
                         for r in range(max(0, rows - _BOTTOM_ROWS), rows)]
    return out


def format_check(r: dict, skipped: int) -> str:
    fe = "%d,%d" % r["first_err"] if r["first_err"] else "-"
    cc = "%d/%d/%d" % r["conceal"] if r["conceal"] else "-"
    bottom = "/".join(str(v) for v in r["bottom"]) or "-"
    return ("keycheck kf_bytes=%d crc=%08x decoded=%d mb_err=%d first_err=%s "
            "short=%d conceal=%s other_err=%d bottom=%s ms=%d skipped=%d" % (
                r["kf_bytes"], r["crc"], r["decoded"], r["mb_err"], fe,
                r["short"], cc, r["other_err"], bottom, r["ms"], skipped))


class KeyCheck:
    """Runs check_keyframe on one background thread, at most one keyframe at
    a time and one per `min_gap_s`; keyframes in between are counted as
    skipped and reported on the next line."""

    def __init__(self, emit: Callable[[str], None], min_gap_s: float = 3.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._emit = emit
        self._gap = min_gap_s
        self._clock = clock
        self._q: queue.Queue = queue.Queue(maxsize=1)
        self._last = -1e9
        self.skipped = 0
        self._thread: Optional[threading.Thread] = None

    def submit(self, sps: Optional[bytes], pps: Optional[bytes],
               nalus: list[bytes]) -> bool:
        now = self._clock()
        if not sps or not pps or now - self._last < self._gap:
            self.skipped += 1
            return False
        try:
            self._q.put_nowait((sps, pps, list(nalus), self.skipped))
        except queue.Full:
            self.skipped += 1
            return False
        self._last = now
        self.skipped = 0
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="keycheck",
                                            daemon=True)
            self._thread.start()
        return True

    def _run(self) -> None:
        while True:
            sps, pps, nalus, skipped = self._q.get()
            try:
                self._emit(format_check(check_keyframe(sps, pps, nalus), skipped))
            except Exception as e:
                log.debug("keycheck failed: %s", e)


class SwCheck:
    """HPG fork: every frame decoded in software on one background thread,
    with one persistent decoder (ISS_WT_SWCHECK=1). Counts the frames libav
    finds broken, the macroblock rows they break in, how many bytes short
    the slice data was and the last broken slice's final bytes (coded data,
    four bytes), for one "swcheck" line per summary. If the thread falls
    behind it drops frames up to the next keyframe and counts them.

    `on_broken(is_key)` runs on that thread for each broken frame (the
    session's keyframe repair, ISS_WT_SWCHECK_FIR=1)."""

    _QUEUE = 120

    def __init__(self, on_broken: Optional[Callable[[bool], None]] = None) -> None:
        self._on_broken = on_broken
        self._q: queue.Queue = queue.Queue(maxsize=self._QUEUE)
        self._lock = threading.Lock()
        self._skip_to_key = False
        self._thread: Optional[threading.Thread] = None
        self._ctx = None
        self._params: tuple = (None, None)
        self._reset()

    def _reset(self) -> None:
        self.frames = 0
        self.broken = 0
        self.broken_keys = 0
        self.mb_err = 0
        self.rows: dict[int, int] = {}
        self.short = 0
        self.tail = ""
        self.behind = 0
        self.ms_max = 0

    def submit(self, sps: Optional[bytes], pps: Optional[bytes],
               nalus: list[bytes], is_key: bool) -> None:
        if self._skip_to_key and not is_key:
            with self._lock:
                self.behind += 1
            return
        try:
            self._q.put_nowait((sps, pps, list(nalus), is_key))
            self._skip_to_key = False
        except queue.Full:
            self._skip_to_key = True
            with self._lock:
                self.behind += 1
            return
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="swcheck",
                                            daemon=True)
            self._thread.start()

    def summary(self) -> str:
        """The 10 s line; resets the counters."""
        with self._lock:
            rows = ",".join("%d:%d" % (r, n) for r, n in
                            sorted(self.rows.items(), key=lambda kv: -kv[1])[:6]) or "-"
            line = ("swcheck frames=%d broken=%d broken_kf=%d mb_err=%d rows=%s "
                    "short=%d tail=%s behind=%d ms_max=%d" % (
                        self.frames, self.broken, self.broken_keys, self.mb_err,
                        rows, self.short, self.tail or "-", self.behind,
                        self.ms_max))
            self._reset()
        return line

    def _run(self) -> None:
        while True:
            item = self._q.get()
            try:
                self._decode(*item)
            except Exception as e:
                log.debug("swcheck failed: %s", e)

    def _decode(self, sps, pps, nalus, is_key) -> None:
        import av
        import av.logging as avlog

        if avlog.get_level() is None:
            avlog.set_level(avlog.WARNING)
        if self._ctx is None or (is_key and (sps, pps) != self._params):
            if not is_key:
                return                   # nothing to decode against yet
            self._ctx = av.CodecContext.create("h264", "r")
            self._ctx.thread_count = 1
            self._params = (sps, pps)
        head = (sps, pps) if is_key else ()
        data = b"".join(_START + n for n in (*head, *nalus) if n)
        t0 = time.perf_counter()
        with avlog.Capture(local=True) as logs:
            try:
                list(self._ctx.decode(av.Packet(data)))
                failed = 0
            except Exception:
                failed = 1
        ms = int((time.perf_counter() - t0) * 1000)
        e = parse_errors(logs, avlog.ERROR)
        bad = bool(e["mb_err"] or e["other_err"] or failed)
        with self._lock:
            self.frames += 1
            self.ms_max = max(self.ms_max, ms)
            if bad:
                self.broken += 1
                self.broken_keys += int(is_key)
                self.mb_err += e["mb_err"]
                for r in e["rows"]:
                    self.rows[r] = self.rows.get(r, 0) + 1
                self.short = max(self.short, e["short"])
                last = next((n for n in reversed(nalus) if n and n[0] & 0x1F in (1, 5)), b"")
                self.tail = last[-4:].hex()
        if bad and self._on_broken is not None:
            self._on_broken(is_key)
