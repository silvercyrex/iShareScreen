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
           "mb_err": 0, "first_err": None, "conceal": None, "other_err": 0,
           "bottom": [], "ms": 0}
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
            out["other_err"] += 1
    out["ms"] = int((time.perf_counter() - t0) * 1000)
    for level, _name, msg in logs:
        if level > avlog.ERROR:
            continue
        m = _CONCEAL.search(msg)
        if m:
            out["conceal"] = tuple(int(g) for g in m.groups())
            continue
        if "error while decoding MB" in msg:
            out["mb_err"] += 1
        else:
            out["other_err"] += 1
        pos = _MB_POS.search(msg)
        if pos and out["first_err"] is None:
            out["first_err"] = (int(pos.group(1)), int(pos.group(2)))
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
            "conceal=%s other_err=%d bottom=%s ms=%d skipped=%d" % (
                r["kf_bytes"], r["crc"], r["decoded"], r["mb_err"], fe, cc,
                r["other_err"], bottom, r["ms"], skipped))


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
