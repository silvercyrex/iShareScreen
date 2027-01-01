# Modified by the HPG fork (https://github.com/silvercyrex/iShareScreen), 2026-11.
# See FORK.md for the list of changes.
"""WebTransport bridge server.

aioquic provides QUIC + HTTP/3 + WebTransport. We accept HTTP CONNECT
with `:protocol = webtransport` on a single endpoint (`/wt`), serve the
viewer page on `GET /`, and per WT session:

  - Open one unidirectional stream PER ENCODED FRAME from server to
    client. (Per-frame stream isolates head-of-line blocking — a lost
    or slow stream affects only its frame.)
  - Accept one bidirectional stream from client carrying JSON input
    events (mouse, key, scroll).

Multi-viewer fan-out: one iss `Session` receives Apple's H.264 access
units and forwards them unchanged (no re-encode) to every active
WebTransport session in parallel.

The handshake puts the cert SHA-256 fingerprint in the URL so the
browser passes it to `serverCertificateHashes` and skips CA validation.

Changed by the HPG fork (https://github.com/silvercyrex/iShareScreen),
2026-11: viewers must present a ticket/token before they count (see
hpg.py); listen address is configurable (default loopback); view-only
viewers and at most one controlling viewer; no POST /log or GET /stats
(diagnostics and stats travel over the authenticated stream); launcher
events on stdout; clean SIGTERM; no retry after a refused Mac login;
the Mac session lingers briefly after the last viewer; re-entrant
viewer lock (late joiners deadlocked the event loop).
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import socket
import sys
import threading
import time
import zlib
from collections import deque
from pathlib import Path
from typing import Optional

from aiohttp import web
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.asyncio.server import serve as quic_serve
from aioquic.h3.connection import H3_ALPN, H3Connection, SettingsError
from aioquic.h3.events import (
    DatagramReceived,
    DataReceived,
    H3Event,
    HeadersReceived,
    WebTransportStreamDataReceived,
)
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import ProtocolNegotiated, QuicEvent

from ...proxy.protocol.rfb import MIN_DISPLAY_H, MIN_DISPLAY_W
from ...proxy.session import MAC_WAS_SILENT, SIGN_IN_OR_OUT, Session, SessionConfig
from ...proxy.media.avc_nalu import au_is_keyframe, au_has_sps
from ...proxy.media.avc import _patch_avc_sps_dpb, _sps_signal_no_reorder
from ...proxy.media.video_diag import sps_summary
from ...util.plain import account_locked, plain_reason
from .audio import OpusEncoder
from .capsule import CapsuleType, H3Capsule, H3CapsuleDecoder
from .cert import write_cert, trust_cert_in_keychain, is_cert_trusted
from .hpg import (AdmissionError, EventSink, TokenVerifier, clean_log_text,
                  describe_frame_timing, describe_thread_cpu,
                  read_udp_rcvbuf_errors, thread_cpu_ticks, watch_stdin_close)


log = logging.getLogger(__name__)

# Diagnostic flag: dump each browser's/our HTTP/3 SETTINGS on connect (reveals
# which WebTransport draft the client speaks). Off by default (not spammy).
_DEBUG_SETTINGS = os.environ.get("ISS_WT_DEBUG_SETTINGS", "0") == "1"

# Apple's H.264 SPS declares max_num_ref_frames=8 / level 5.2, but under motion
# + packet loss its encoder references past 8 pictures (short-term + long-term
# refs) for loss robustness. A *strict* WebCodecs decoder — verified on Chrome
# for Windows (d3d11va) — honors the declared 8, can't hold the extra
# references, and the decoder freezes to a stale/black frame until the next
# keyframe. Chrome-on-macOS uses VideoToolbox, which ignores the limit and
# decodes fine — which is why this only bites on Windows. iss already patches
# the SPS DPB ceiling (→16, level 6.0) for its *own* libav decoder
# (media/avc.py) but forwarded Apple's ORIGINAL SPS to the browser. Patch the
# forwarded SPS too so the browser's decoder sizes its DPB to hold Apple's full
# reference set. ISS_BROWSER_SPS_PATCH=0 restores the old (raw) behavior for A/B.
_BROWSER_SPS_PATCH = os.environ.get("ISS_BROWSER_SPS_PATCH", "1") != "0"
# HPG fork: tell the browser's decoder the stream never reorders, so it shows
# each frame as soon as it is decoded instead of holding back up to 16 (see
# _sps_signal_no_reorder). ISS_BROWSER_NO_REORDER=0 turns it off for A/B.
_BROWSER_NO_REORDER = os.environ.get("ISS_BROWSER_NO_REORDER", "1") != "0"
# HPG fork: ISS_BROWSER_SPS_REFS=keep keeps the Mac's max_num_ref_frames in the
# browser's SPS (the level is still raised). An A/B switch: the raised count
# also widens the decoder's sliding window of reference pictures, and a
# decoder that keeps pictures the encoder dropped can pick a different one
# (a picture that decodes without errors but drifts). Default unchanged.
_BROWSER_SPS_KEEP_REFS = os.environ.get("ISS_BROWSER_SPS_REFS", "") == "keep"
_VIDEO_DIAG = os.environ.get("ISS_VIDEO_DIAG", "1") != "0"


def _int_or_dash(v) -> str:
    """A page-supplied number for a log line, or '-' (never page text)."""
    try:
        return str(int(v))
    except (TypeError, ValueError):
        return "-"


def _int_or_zero(v) -> int:
    """A page-supplied count for a %d field; 0 when it isn't a number."""
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return 0


def _browser_sps(sps: bytes) -> bytes:
    """The SPS as sent to browsers."""
    if _BROWSER_SPS_PATCH:
        sps = _patch_avc_sps_dpb(sps, raise_refs=not _BROWSER_SPS_KEEP_REFS)
    if _BROWSER_NO_REORDER:
        sps = _sps_signal_no_reorder(sps)
    return sps

# --- HTTP/3 SETTINGS codepoints for WebTransport ----------------------
# aioquic 1.3 only knows the draft-02 ENABLE_WEBTRANSPORT (0x2b603742) and the
# RFC 9297 H3_DATAGRAM (0x33). Chrome speaks draft-02, so it works out of the
# box. Safari/WebKit speaks the standardized draft (draft-ietf-webtrans-http3),
# which gates sessions on SETTINGS_WT_MAX_SESSIONS (0xc671706a) and runs the
# Capsule Protocol on the CONNECT stream (see _WebTransportH3 and the session-
# stream routing in _BridgeProtocol). We advertise BOTH the draft-02 and the
# standardized codepoints so a single endpoint serves Chrome and Safari — this
# mirrors the web-platform-tests h3 WebTransport server, which is interop-tested
# against both engines.
_H3_DATAGRAM_RFC = 0x33          # RFC 9297
_H3_DATAGRAM_DRAFT04 = 0xFFD277  # draft-ietf-masque-h3-datagram-04
_ENABLE_CONNECT_PROTOCOL = 0x08  # RFC 9220
_WT_MAX_SESSIONS = 0xC671706A    # draft-ietf-webtrans-http3 (Safari keys on this)


class _WebTransportH3(H3Connection):
    """aioquic's H3Connection extended to advertise the standardized-draft
    WebTransport settings and to track which HTTP-datagram format the peer
    negotiated (so we know datagrams are usable and in which encoding)."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # None until SETTINGS arrive; then _H3_DATAGRAM_RFC / _DRAFT04.
        self.datagram_setting: Optional[int] = None

    def _get_local_settings(self):  # type: ignore[no-untyped-def]
        # Base already adds ENABLE_WEBTRANSPORT (0x2b603742) + H3_DATAGRAM
        # (0x33) + ENABLE_CONNECT_PROTOCOL when enable_webtransport=True; keep
        # those (Chrome requires the draft-02 codepoint) and add the
        # standardized ones Safari needs.
        settings = super()._get_local_settings()
        settings[_H3_DATAGRAM_RFC] = 1
        settings[_H3_DATAGRAM_DRAFT04] = 1
        settings[_ENABLE_CONNECT_PROTOCOL] = 1
        settings[_WT_MAX_SESSIONS] = 1
        if _DEBUG_SETTINGS:
            log.info("server SENT H3 SETTINGS: %s",
                     {hex(k): v for k, v in settings.items()})
        return settings

    def _validate_settings(self, settings) -> None:  # type: ignore[no-untyped-def]
        if _DEBUG_SETTINGS:
            log.info("browser H3 SETTINGS: %s",
                     {hex(k): v for k, v in settings.items()})
        # Record the datagram format the peer offered (gates send_datagram so we
        # never blast audio at a peer that can't receive it).
        if settings.get(_H3_DATAGRAM_RFC) == 1:
            self.datagram_setting = _H3_DATAGRAM_RFC
        elif settings.get(_H3_DATAGRAM_DRAFT04) == 1:
            self.datagram_setting = _H3_DATAGRAM_DRAFT04
        else:
            self.datagram_setting = None
            log.warning("peer negotiated no HTTP-datagram support; "
                        "audio-over-datagram disabled for this session")
        # Run aioquic's real validation (the 0/1-value checks run first, so
        # malformed settings are still rejected) but tolerate ONLY its datagram/
        # WebTransport strictness: it predates the standardized WebTransport +
        # RFC 9297 drafts Safari speaks and raises SettingsError on Safari's
        # otherwise-valid SETTINGS. Video still flows over streams; audio is
        # already gated above, so leniency here is safe.
        try:
            super()._validate_settings(settings)
        except SettingsError as e:
            log.debug("tolerating H3 SETTINGS strictness for standardized-draft "
                      "peer: %s", e)

_STATIC_DIR = Path(__file__).parent / "static"

# Experiment flag (feature/single-stream-video-transport): send all video
# frames over ONE long-lived unidirectional stream (length-prefixed) instead
# of a fresh stream per frame. Set ISS_WT_VIDEO_SINGLE_STREAM=1 to enable.
_VIDEO_SINGLE_STREAM = os.environ.get("ISS_WT_VIDEO_SINGLE_STREAM", "0") == "1"
# Single-stream drop-when-behind threshold: when the one video stream's unacked
# backlog exceeds this, DELTA frames stop being written (and a keyframe is
# requested) until the stream drains, bounding end-to-end latency. Roughly this
# many bytes of video is the worst-case added latency before dropping kicks in
# (~100ms at 20 Mbit/s for 256 KB). Lower = tighter latency but more frequent
# keyframe resyncs; tune via ISS_WT_SINGLE_STREAM_HIGH_WATER. The per-frame
# transport bounds latency for free via QUIC's stream-count limit; the single
# stream needs this explicit.
_SINGLE_STREAM_HIGH_WATER = int(
    os.environ.get("ISS_WT_SINGLE_STREAM_HIGH_WATER", str(8 * 1024 * 1024)))
# HPG fork: "behind" is judged in TIME on the viewer's own path, not bytes:
# queued video / (congestion window / smoothed RTT). A fixed 256 KB limit was
# about one 1080p keyframe (248 KB measured), so on a slow path the resync
# keyframe itself tripped the next drop. The byte limit above is now only a
# hard safety cap.
_MAX_BEHIND_S = float(os.environ.get("ISS_WT_MAX_BEHIND_MS", "500")) / 1000.0
# While resyncing: ask for a keyframe only once the backlog has drained this
# far (a new keyframe on top of a full queue just adds to it) ...
_RESUME_BEHIND_S = float(os.environ.get("ISS_WT_RESUME_BEHIND_MS", "150")) / 1000.0
# ... and ask again at this interval until one arrives. The Mac answers a FIR
# about 1 s later and ignores one that comes too soon after its last keyframe
# (measured, macOS 27.2.1), so a single request is not enough.
_KEYFRAME_RETRY_S = float(os.environ.get("ISS_WT_KEYFRAME_RETRY_MS", "1500")) / 1000.0
# HPG fork: QUIC congestion control towards the browser.
_WT_CONGESTION = os.environ.get("ISS_WT_CONGESTION", "reno")
# HPG fork: with ISS_RCTL=1 the Mac's encoder is told (RCTL) to stay at this
# share of the slowest viewer's path rate, so a slow connection gets a smaller
# picture stream instead of dropped frames. Bounds in kbit/s.
_RCTL_PATH_SHARE = float(os.environ.get("ISS_WT_RCTL_SHARE", "0.8"))
_RCTL_MIN_KBPS = int(os.environ.get("ISS_WT_RCTL_MIN_KBPS", "800"))
_RCTL_MAX_KBPS = 65535
# Profiling: log iss-side forward gaps (>80ms between AUs) to localize stutter.
_PROFILE = os.environ.get("ISS_WT_PROFILE", "0") == "1"

# Send a fresh keyframe whenever a new viewer joins, so they don't
# wait for the next periodic intra-refresh column to complete.
_FORCE_KEYFRAME_ON_JOIN = True

# HPG fork: admission limits.
_AUTH_TIMEOUT_S = 5.0          # a viewer must send its ticket within this
_GOODBYE_S = 0.5              # HPG fork: from the last message to closing the link
_MAX_PENDING = 8               # unauthenticated WebTransport sessions at once
_MAX_SESSION_ATTEMPTS = 3      # Mac session start tries (never on bad login)
_CLIPBOARD_MAX_CHARS = 256 * 1024   # HPG fork: clipboard text either way
_INPUT_BUFFER_MAX = 8 * 1024 * 1024  # HPG fork: one viewer's unfinished input line
_MAC_LOST_WAIT_S = 600.0            # HPG fork: wait this long for "reconnect"
# HPG fork: --reconnect-after-logout tries, in seconds after the Mac dropped
# the connection, and no automatic try when it drops again this soon after an
# automatic return.
_AUTO_RECONNECT_AT_S = (3.0, 8.0, 15.0)
_AUTO_RECONNECT_QUIET_S = 60.0


class _ViewerSession:
    """Per-browser-tab state — the WT session, the bidi input stream,
    and bookkeeping the bridge needs to fan-out encoded bytes."""

    __slots__ = (
        "session_id", "stream_id", "h3", "loop", "transmit",
        "needs_keyframe", "input_stream_id", "input_buffer",
        "input_callback", "dgrams_sent", "last_seen_t",
        "video_stream_id", "frames_dropped", "video_discontinuity",
        "capsule_decoder", "use_single_stream", "request_keyframe",
        # HPG fork: admission + per-viewer rights.
        "admission", "read_only", "joined_t", "close_cb",
        # HPG fork: resync state (see _enter_resync / resync_tick).
        "resync_since", "last_kf_request", "resyncs", "frames_sent",
        "kf_end_offset", "decode_err_logged",
    )

    def __init__(
        self,
        session_id: int,
        stream_id: int,
        h3: H3Connection,
        loop: asyncio.AbstractEventLoop,
        transmit,
        input_callback,
        use_single_stream: bool = False,
        request_keyframe=None,
    ) -> None:
        self.session_id = session_id
        # The stream_id of the CONNECT request — closing this closes
        # the WT session.
        self.stream_id = stream_id
        self.h3 = h3
        self.loop = loop
        # `transmit` is the QuicConnectionProtocol's `transmit()`
        # method. aioquic queues writes in send_data but only flushes
        # them to UDP when transmit() is called. Auto-flush happens at
        # the END of `quic_event_received` — but our send happens from
        # an async callback (call_soon_threadsafe) outside that path,
        # so we must invoke it manually.
        self.transmit = transmit
        self.needs_keyframe = True
        self.input_stream_id: Optional[int] = None
        self.input_buffer = bytearray()
        self.input_callback = input_callback
        self.dgrams_sent = 0
        self.last_seen_t = time.monotonic()
        # Single-stream video mode: the one long-lived uni stream all
        # frames are length-prefixed onto (None until first frame).
        self.video_stream_id: Optional[int] = None
        self.frames_dropped = 0
        # True after a drop, until the next keyframe resyncs the client —
        # while set we drop ALL deltas (sending one would reference a frame
        # the client never received).
        self.video_discontinuity = False
        # Standardized-draft (Safari) sessions run the Capsule Protocol on the
        # CONNECT stream. Decode bytes that arrive there as capsules rather than
        # HTTP DATA frames. draft-02 (Chrome) sends nothing here, so this stays
        # idle for those sessions.
        self.capsule_decoder = H3CapsuleDecoder()
        # Per-viewer transport: single long-lived uni stream (Safari, to stay
        # under its WT uni-stream credit) vs one stream per frame (default).
        self.use_single_stream = use_single_stream
        # Callback to ask the source for a fresh keyframe (FIR) — used by the
        # single-stream reset-on-backlog path to resync after discarding a
        # stale backlog. None in contexts without a bridge (e.g. tests).
        self.request_keyframe = request_keyframe
        # HPG fork: None until the viewer's first input line carried a valid
        # ticket/token. Until then it gets no frames and is not counted, so it
        # cannot make the bridge log in to the Mac.
        self.admission = None
        self.read_only = True
        self.joined_t = 0.0
        # Set by the protocol: actively ends this viewer's WebTransport session.
        self.close_cb = None
        # HPG fork: 0.0 while in sync; otherwise when this viewer started
        # waiting for a resync keyframe (all deltas are dropped meanwhile).
        self.resync_since = 0.0
        self.decode_err_logged = 0
        self.last_kf_request = 0.0
        self.resyncs = 0
        self.frames_sent = 0
        # Stream offset just past the newest keyframe written (single-stream).
        self.kf_end_offset = 0

    # -- HPG fork: drop-to-keyframe resync, shared by both transports -------

    def behind_s(self) -> float:
        """Seconds of video queued for this viewer on its own path: unsent and
        unacked bytes of the video stream / (congestion window / RTT). 0 when
        unknown (per-frame transport, or no RTT sample yet).

        Bytes up to and including the newest keyframe don't count: that
        keyframe has to arrive anyway, and on a slow or lossy path (QUIC
        delivered ~2.5 Mbit/s on a 10 Mbit link with 1% loss) a 250 KB
        keyframe alone takes about a second. Counting it made every keyframe
        trip the next drop."""
        if self.video_stream_id is None:
            return 0.0
        try:
            quic = self.h3._quic
            stream = quic._streams.get(self.video_stream_id)
            if stream is None:
                return 0.0
            start = max(stream.sender._buffer_start, self.kf_end_offset)
            backlog = stream.sender._buffer_stop - start
            if backlog <= 0:
                return 0.0
            if stream.sender._buffer_stop - stream.sender._buffer_start \
                    > _SINGLE_STREAM_HIGH_WATER:
                return float("inf")
            loss = quic._loss
            rtt = max(getattr(loss, "_rtt_smoothed", 0.0) or 0.0, 0.005)
            cwnd = max(loss.congestion_window, 1)
            return backlog / (cwnd / rtt)
        except Exception:
            return 0.0

    def path_kbps(self) -> float:
        """What this viewer's connection currently carries: QUIC congestion
        window / smoothed RTT, in kbit/s. 0 when not known yet."""
        try:
            loss = self.h3._quic._loss
            rtt = getattr(loss, "_rtt_smoothed", 0.0) or 0.0
            if rtt <= 0:
                return 0.0
            return loss.congestion_window * 8 / rtt / 1000.0
        except Exception:
            return 0.0

    def _enter_resync(self, reason: str) -> None:
        self.resync_since = time.monotonic()
        self.resyncs += 1
        if self.resyncs in (1, 2, 5, 10) or self.resyncs % 50 == 0:
            log.info("viewer %d: %s — dropping frames until a keyframe "
                     "(resync #%d)", self.session_id, reason, self.resyncs)

    def resync_tick(self) -> None:
        """While resyncing, ask for a keyframe once the backlog has drained,
        and again every _KEYFRAME_RETRY_S until one gets through. Called on
        every frame offered to this viewer AND from a periodic timer, so it
        also runs on a still screen where no frames arrive."""
        if not self.resync_since or self.request_keyframe is None:
            return
        now = time.monotonic()
        if now - self.last_kf_request < _KEYFRAME_RETRY_S:
            return
        if self.behind_s() > _RESUME_BEHIND_S:
            return
        self.last_kf_request = now
        self.request_keyframe(force=True)

    def send_control(self, obj: dict) -> None:
        """HPG fork: server→page JSON line on the viewer's input stream (auth
        result, rights, server stats). Replaces the unauthenticated /stats."""
        if self.input_stream_id is None:
            return
        try:
            self.h3._quic.send_stream_data(
                stream_id=self.input_stream_id,
                data=(json.dumps(obj, separators=(",", ":")) + "\n").encode(),
                end_stream=False,
            )
            self.transmit()
        except Exception as e:
            log.debug("control send failed (viewer %d): %s", self.session_id, e)

    def send_frame(self, payload: bytes) -> None:
        """Deliver one encoded-frame envelope to the browser.

        Two transports, selected by ISS_WT_VIDEO_SINGLE_STREAM:

        - default (per-frame): a fresh unidirectional stream PER FRAME. A
          slow/behind client backs up at the QUIC stream-count limit, so iss
          stops being able to open new streams and effectively DROPS the newest
          frames rather than buffering them forever — bounding latency. Cost:
          no ordering between streams, so the client reorders by seq (jitter),
          and the WT stream-credit limit breaks Safari.

        - single-stream: ONE long-lived uni stream, each envelope length-
          prefixed ([u32 len][envelope]). Ordered (no client reorder), 1 stream
          credit (Safari-friendly). Cost: head-of-line blocking on loss, and it
          can buffer unboundedly if the client falls behind (no drop yet).
        """
        if _VIDEO_SINGLE_STREAM or self.use_single_stream:
            self._send_frame_single(payload)
            return
        t = payload[0] if payload else -1
        if t in (_TYPE_VIDEO_DELTA, _TYPE_VIDEO_KEY) and self.resync_since:
            # HPG fork: after a lost frame, only a keyframe can restart the
            # picture; deltas would decode against a frame the viewer lacks
            # (the smeared, blocky picture seen over the VPN).
            if t == _TYPE_VIDEO_DELTA:
                self.frames_dropped += 1
                self.resync_tick()
                return
        try:
            quic = self.h3._quic
            new_id = self.h3.create_webtransport_stream(
                session_id=self.session_id, is_unidirectional=True,
            )
            # aioquic bug-workaround: QuicStreamReceiver.__init__ ignores its
            # `readable` flag, so for outbound unidirectional streams
            # receiver.is_finished never flips True → the stream is never pruned
            # after its FIN is acked, making the per-pass rebuild O(N²) at 60fps.
            # Force it; the sender still tracks FIN-ack so it's pruned on deliver.
            stream = quic._streams.get(new_id)
            if stream is not None:
                stream.receiver.is_finished = True
            quic.send_stream_data(stream_id=new_id, data=payload, end_stream=True)
            self.transmit()
            if t in (_TYPE_VIDEO_DELTA, _TYPE_VIDEO_KEY):
                self.frames_sent += 1
                if t == _TYPE_VIDEO_KEY:
                    self.resync_since = 0.0
        except Exception as e:
            log.debug("frame send failed (viewer %d): %s", self.session_id, e)
            if t in (_TYPE_VIDEO_DELTA, _TYPE_VIDEO_KEY):
                # HPG fork: upstream dropped the frame silently (e.g. out of
                # stream credit on a long path) and kept sending deltas.
                self.frames_dropped += 1
                if not self.resync_since:
                    self._enter_resync("frame could not be sent")
                self.resync_tick()

    def _send_frame_single(self, payload: bytes) -> None:
        """Single-stream path: length-prefix each envelope onto ONE long-lived
        unidirectional stream. Used only for viewers whose WebTransport stack
        can't sustain the per-frame default (Safari, which grants ~100 uni-stream
        credits total and replenishes them slowly, so a stream-per-frame runs it
        out of credit in a second or two).

        Drop-when-behind (bounds latency): a reliable ordered stream can't drop
        stale data, so if the consumer lags the producer, frames pile into the
        QUIC send buffer under flow-control backpressure and latency grows without
        bound (the known failure mode of a single reliable stream). We keep the
        buffer bounded by NOT feeding it: once the unacked backlog crosses the
        high-water mark we stop writing DELTA frames and ask the source for a
        fresh keyframe, so the decoder resyncs quickly instead of waiting for a
        periodic intra-refresh. Keyframes and config/cursor always pass; a
        keyframe ends the drop window.

        We deliberately do NOT RESET_STREAM to shed the backlog: each reset would
        consume one of Safari's finite cumulative uni-stream credits, so a lossy
        link that reset a few times a second would exhaust credit and freeze the
        session permanently — trading bounded stutter for a dead stream. One
        stream, opened once, held for the whole session."""
        try:
            quic = self.h3._quic
            t = payload[0] if payload else -1

            # Lazy-open the one persistent stream (never reset — see docstring).
            if self.video_stream_id is None:
                self.video_stream_id = self.h3.create_webtransport_stream(
                    session_id=self.session_id, is_unidirectional=True,
                )
                fresh = quic._streams.get(self.video_stream_id)
                if fresh is not None:
                    fresh.receiver.is_finished = True

            # HPG fork: deltas are dropped while this viewer is more than
            # _MAX_BEHIND_S behind on its own path, then until a keyframe that
            # can actually be delivered. Config/cursor always pass.
            if t in (_TYPE_VIDEO_DELTA, _TYPE_VIDEO_KEY):
                behind = self.behind_s()
                if self.resync_since:
                    if t == _TYPE_VIDEO_KEY and behind <= _MAX_BEHIND_S:
                        self.resync_since = 0.0      # clean resync point
                        self.video_discontinuity = False
                    else:
                        self.frames_dropped += 1
                        self.resync_tick()
                        return
                elif t == _TYPE_VIDEO_DELTA and behind > _MAX_BEHIND_S:
                    self.frames_dropped += 1
                    self.video_discontinuity = True
                    self._enter_resync(
                        f"{behind * 1000:.0f} ms of video queued")
                    self.resync_tick()
                    return
                self.frames_sent += 1

            framed = len(payload).to_bytes(4, "big") + payload
            quic.send_stream_data(
                stream_id=self.video_stream_id, data=framed, end_stream=False,
            )
            if t == _TYPE_VIDEO_KEY:
                stream = quic._streams.get(self.video_stream_id)
                if stream is not None:
                    self.kf_end_offset = stream.sender._buffer_stop
            self.transmit()
        except Exception as e:
            log.debug("single-stream send failed (viewer %d): %s", self.session_id, e)

    def send_datagram(self, payload: bytes) -> None:
        """Send a WebTransport datagram (HTTP/3 DATAGRAM, RFC 9297).
        Used for audio packets — one UDP datagram per Opus frame, no
        per-frame stream-creation cost (which choked QUIC's stream
        credit at ~160 streams/sec)."""
        # Skip when the peer negotiated no HTTP-datagram support (Safari's
        # standardized-draft stack exposes no datagram writer and disables its
        # datagram reader): send_datagram would either raise per packet — an
        # audio-rate log flood — or drop silently into a channel nothing reads.
        if getattr(self.h3, "datagram_setting", None) is None:
            return
        try:
            self.h3.send_datagram(stream_id=self.session_id, data=payload)
            self.transmit()
            self.dgrams_sent += 1
            if self.dgrams_sent in (1, 50, 200, 1000):
                pending = len(self.h3._quic._datagrams_pending)
                log.info(
                    "viewer %d send_datagram #%d (queue=%d, payload=%dB)",
                    self.session_id, self.dgrams_sent, pending, len(payload),
                )
        except Exception as e:
            log.warning("datagram send failed (viewer %d): %s", self.session_id, e)

    def feed_input_bytes(self, data: bytes) -> None:
        """Append client input bytes; dispatch newline-delimited JSON
        records as they arrive."""
        self.last_seen_t = time.monotonic()
        self.input_buffer.extend(data)
        if self.admission is None and len(self.input_buffer) > 8192:
            # HPG fork: an unadmitted viewer gets no room to stream junk.
            self.input_buffer.clear()
            if self.close_cb is not None:
                self.close_cb()
            return
        if len(self.input_buffer) > _INPUT_BUFFER_MAX:
            # HPG fork: room for one clipboard line, not for an endless one.
            log.warning("viewer %d sent an input line over %d bytes; dropped",
                        self.session_id, _INPUT_BUFFER_MAX)
            self.input_buffer.clear()
            return
        while True:
            nl = self.input_buffer.find(b"\n")
            if nl < 0:
                break
            line = bytes(self.input_buffer[:nl])
            del self.input_buffer[: nl + 1]
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception as e:
                # HPG fork: length only; a line can carry clipboard text.
                log.warning("bad input json (%d bytes): %s", len(line), type(e).__name__)
                continue
            if not isinstance(msg, dict):
                continue
            try:
                self.input_callback(msg, self)
            except Exception as e:
                # HPG fork: no error text and no type field, both can hold
                # what the page sent.
                log.warning("input callback raised: %s", type(e).__name__)


class _BridgeProtocol(QuicConnectionProtocol):
    """One per QUIC connection. Owns a single H3Connection and any
    open WebTransport sessions. Routes events to the bridge."""

    def __init__(self, *args, bridge: "WebTransportBridge", **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._bridge = bridge
        self._h3: Optional[H3Connection] = None
        # session_id (= CONNECT stream_id) → _ViewerSession
        self._viewers: dict[int, _ViewerSession] = {}

    def quic_event_received(self, event: QuicEvent) -> None:
        if isinstance(event, ProtocolNegotiated):
            log.info("QUIC ALPN negotiated: %s", event.alpn_protocol)
            if event.alpn_protocol in H3_ALPN:
                self._h3 = _WebTransportH3(self._quic, enable_webtransport=True)
        if self._h3 is not None:
            for h3_evt in self._h3.handle_event(event):
                self._h3_event(h3_evt)

    def _h3_event(self, event: H3Event) -> None:
        if isinstance(event, HeadersReceived):
            headers = dict((k, v) for k, v in event.headers)
            method = headers.get(b":method", b"").decode()
            path = headers.get(b":path", b"").decode()
            protocol = headers.get(b":protocol", b"").decode()
            log.info(
                "H3 HEADERS stream=%d method=%s path=%s protocol=%s",
                event.stream_id, method, path, protocol,
            )
            base_path, _, query = path.partition("?")
            if (method == "CONNECT"
                    and protocol in ("webtransport", "webtransport-h3")
                    and base_path == "/wt"):
                # draft-02 uses :protocol=webtransport; draft-08+ (Safari) uses
                # webtransport-h3. Accept both. The client requests the single-
                # long-lived-stream transport via ?transport=single (Safari does,
                # to stay under its WebTransport uni-stream credit); the global
                # env flag forces it for everyone.
                single = _VIDEO_SINGLE_STREAM or "transport=single" in query
                self._accept_webtransport(event.stream_id, single)
            elif method == "GET":
                self._serve_get(event.stream_id, path)
            else:
                self._send_status(event.stream_id, 404, b"")
        elif isinstance(event, WebTransportStreamDataReceived):
            viewer = self._viewers.get(event.session_id)
            if viewer is None:
                return
            # Treat ANY first incoming bidi/uni stream from the client
            # as the input channel. Buffer until newlines arrive.
            if viewer.input_stream_id is None:
                viewer.input_stream_id = event.stream_id
            if viewer.input_stream_id == event.stream_id:
                viewer.feed_input_bytes(event.data)
        elif isinstance(event, DataReceived):
            viewer = self._viewers.get(event.stream_id)
            if viewer is not None:
                # Bytes on the CONNECT stream of an established WebTransport
                # session are Capsule Protocol records (Safari's draft), not
                # HTTP body. Decode them; the one we act on is
                # CLOSE_WEBTRANSPORT_SESSION (orderly teardown).
                self._recv_session_capsules(viewer, event.data,
                                            event.stream_ended)
            # else: GET/POST body bytes — not needed for /wt.
        elif isinstance(event, DatagramReceived):
            viewer = self._viewers.get(event.stream_id)
            if viewer is not None:
                self._bridge.handle_input_datagram(viewer, event.data)

    def _recv_session_capsules(
        self, viewer: "_ViewerSession", data: bytes, stream_ended: bool,
    ) -> None:
        """Decode Capsule Protocol records arriving on a session's CONNECT
        stream. We only need CLOSE_WEBTRANSPORT_SESSION for lifecycle; other
        capsule types (e.g. flow-control) are skipped, matching the WPT
        reference server which relies on SETTINGS-based initial credit."""
        try:
            if data:
                viewer.capsule_decoder.append(data)
            if stream_ended:
                viewer.capsule_decoder.final()
            for capsule in viewer.capsule_decoder:
                if capsule.type == CapsuleType.CLOSE_WEBTRANSPORT_SESSION:
                    log.info("WT viewer %d sent CLOSE_WEBTRANSPORT_SESSION",
                             viewer.session_id)
                    self._close_viewer(viewer)
                    return
        except Exception as e:  # noqa: BLE001
            # A malformed / oversized capsule (or a decoder left half-consumed)
            # is a protocol error on the session stream — don't keep feeding a
            # wedged decoder; tear the viewer down.
            log.warning("capsule decode error (viewer %d): %s — closing viewer",
                        viewer.session_id, e)
            self._close_viewer(viewer)
            return
        if stream_ended:
            # Peer half-closed the CONNECT stream without a close capsule; the
            # session is over either way.
            self._close_viewer(viewer)

    def _close_viewer(self, viewer: "_ViewerSession") -> None:
        if self._viewers.pop(viewer.session_id, None) is not None:
            self._bridge.remove_viewer(viewer)
            log.info("WT viewer %d disconnected (total=%d)",
                     viewer.session_id, len(self._bridge.viewers))

    def _end_viewer_session(self, viewer: "_ViewerSession") -> None:
        """HPG fork: actively end a viewer's WebTransport session (FIN on the
        CONNECT stream), e.g. no ticket in time, owner left, session ended."""
        try:
            self._quic.send_stream_data(viewer.stream_id, b"", end_stream=True)
            self.transmit()
        except Exception as e:
            log.debug("end viewer %d: %s", viewer.session_id, e)
        self._close_viewer(viewer)

    # -- request handlers ---------------------------------------------

    def _accept_webtransport(
        self, stream_id: int, use_single_stream: bool = False,
    ) -> None:
        assert self._h3 is not None
        self._h3.send_headers(
            stream_id=stream_id,
            headers=[
                (b":status", b"200"),
                (b"sec-webtransport-http3-draft", b"draft02"),
            ],
        )
        # Bump the per-connection unidirectional-stream credit. aioquic
        # hardcodes the initial cap to 128 and only doubles it when
        # `used > value/2` — too slow for 60+ streams/sec workloads.
        # Without this, sustained per-frame stream creation chokes the
        # connection and stalls video. There is no public API for this;
        # production aioquic-based MoQ/WebTransport stacks all patch the
        # private field directly.
        try:
            self._quic._local_max_streams_uni.value = 1 << 16
            self._quic._local_max_streams_uni.sent = 1 << 16
        except Exception as e:
            log.debug("stream credit bump failed: %s", e)
        viewer = _ViewerSession(
            session_id=stream_id,
            stream_id=stream_id,
            h3=self._h3,
            loop=asyncio.get_event_loop(),
            transmit=self.transmit,
            input_callback=self._bridge.handle_input_event,
            use_single_stream=use_single_stream,
            request_keyframe=self._bridge.request_keyframe,
        )
        viewer.close_cb = lambda v=viewer: self._end_viewer_session(v)
        self._viewers[stream_id] = viewer
        # HPG fork: not counted (no frames, no Mac login) until the first input
        # line carries a valid ticket/token; ended if none arrives in time.
        if not self._bridge.register_pending(viewer):
            self._end_viewer_session(viewer)
            return
        log.info("WT viewer %d connected, waiting for its ticket (transport=%s)",
                 stream_id, "single-stream" if use_single_stream else "per-frame")

    def _serve_get(self, stream_id: int, path: str) -> None:
        assert self._h3 is not None
        if not self._bridge.serve_page:
            self._send_status(stream_id, 404, b"")
        elif path == "/" or path == "":
            html = (_STATIC_DIR / "index.html").read_bytes()
            self._send_response(stream_id, 200, b"text/html; charset=utf-8", html)
        elif path == "/cert-hash":
            payload = self._bridge.cert_sha256.encode()
            self._send_response(stream_id, 200, b"text/plain", payload)
        else:
            self._send_status(stream_id, 404, b"")

    def _send_response(
        self, stream_id: int, status: int,
        content_type: bytes, body: bytes,
    ) -> None:
        assert self._h3 is not None
        self._h3.send_headers(
            stream_id=stream_id,
            headers=[
                (b":status", str(status).encode()),
                (b"content-type", content_type),
                (b"content-length", str(len(body)).encode()),
            ],
        )
        self._h3.send_data(stream_id=stream_id, data=body, end_stream=True)

    def _send_status(self, stream_id: int, status: int, body: bytes) -> None:
        self._send_response(stream_id, status, b"text/plain", body)

    def connection_lost(self, exc: Optional[BaseException]) -> None:
        for viewer in list(self._viewers.values()):
            self._bridge.remove_viewer(viewer)
        self._viewers.clear()
        super().connection_lost(exc)


class WebTransportBridge:
    """One bridge per process. Lazily creates the iss `Session` on
    first viewer; tears it down when the last viewer leaves."""

    def __init__(
        self,
        config: SessionConfig,
        *,
        port: int = 4433,
        bitrate_kbps: int = 5000,
        framerate: int = 60,
        tile3_crop_rows: int = 0,
        trust_cert_for_safari: bool = False,
        bind: str = "127.0.0.1",
        admission=None,
        events: Optional[EventSink] = None,
        serve_page: bool = True,
        view_only: bool = False,
        linger_s: float = 15.0,
        idle_timeout_s: float = 0.0,
        exit_after_session: bool = False,
        source_url: str = "",
        app: bool = False,
        app_browser: str = "",
        password_from_page: bool = False,
        mac_name: str = "",
        exit_on_stdin_close: bool = False,
        clipboard: bool = False,
        reconnect_after_logout: bool = False,
        stop_on_sign_in: bool = False,
    ) -> None:
        # HPG fork: this frontend forwards the Mac's H.264 to the browsers and
        # never uses iss's own decode, so the session skips decoding the burst.
        # HPG fork: --clipboard text swaps clipboard text between the Mac and
        # the controlling viewer's browser (never for view-only).
        self._clipboard = bool(clipboard) and not view_only
        self._config = dataclasses.replace(config, video_passthrough=True,
                                           clipboard_sync=self._clipboard)
        self._port = port
        # HPG fork: listen only where told (upstream: every interface).
        self._bind = bind
        # TicketVerifier (launcher) or TokenVerifier (local); never None.
        self._admission = admission if admission is not None else TokenVerifier()
        self._events = events or EventSink(False)
        self.serve_page = serve_page
        self._view_only = view_only
        self._linger_s = max(0.0, linger_s)
        self._idle_timeout_s = max(0.0, idle_timeout_s)
        self._exit_after_session = exit_after_session
        self.source_url = source_url
        # HPG fork: --app opens its own window; with no password given, the
        # page asks for it (3 tries: each wrong one is a failed login).
        self._app = app
        self._app_browser = app_browser
        self._app_window = None
        self._password_from_page = password_from_page
        self._pw_tries_left = 3
        self._mac_name = mac_name or config.host
        self._exit_on_stdin_close = exit_on_stdin_close
        # HPG fork: --reconnect-after-logout: when the Mac drops the
        # connection (a sign-out does that), come back by itself to its
        # sign-in window, never into somebody's signed-in session. Console
        # sharing only: with --alt-session the Mac always offers a choice.
        self._auto_reconnect = bool(reconnect_after_logout) and not config.alt_session
        # HPG fork: --stop-on-sign-in (also with --reconnect-after-logout,
        # which brings viewers to the sign-in window): see _on_sign_in.
        self._stop_on_sign_in = (bool(stop_on_sign_in or reconnect_after_logout)
                                 and not config.alt_session)
        self._sign_in_stop = False      # stopped; only the Reconnect click goes on
        self._sign_in_msg = {"type": "mac_lost", "signed_in": True}
        # Who the last session showed ("" = nobody named); None = not chosen
        # yet, so the next session shows whoever is there.
        self._shown_user: Optional[str] = None
        self._prompt_seen = False       # ... or it did, so this Mac asks it
        self._auto: Optional[dict] = None   # the running automatic return
        self._auto_back_t = -1e9            # when one last brought the Mac back
        self._pending: set = set()
        self._controller = None          # the one viewer allowed to send input
        self._owner = None               # first admitted, non-joiner viewer
        self._linger_handle = None
        self._last_input_t = time.monotonic()
        self._stop_event: Optional[asyncio.Event] = None
        self._end_reason = ""
        self._exit_code = 0
        self._session_attempts = 0
        self._mac_connected_t = 0.0
        self._video_drops_last = 0
        # HPG fork: per-frame stage times (s) since the last timing log line.
        self._ft_rx_fwd: list = []
        self._ft_fwd_sent: list = []
        # Opt-in: install our self-signed cert into the macOS login
        # keychain so Safari (which ignores serverCertificateHashes) can
        # do WebTransport. Set True once trusted — the page then connects
        # without hashes for Safari.
        self._trust_cert_for_safari = trust_cert_for_safari
        self._safari_trusted = False
        self._bitrate_kbps = bitrate_kbps
        self._fps = framerate
        # 0 = auto-derive from canvas height. Non-zero forces a
        # specific count for tuning.
        self._tile3_crop_override = tile3_crop_rows
        self.viewers: list[_ViewerSession] = []
        # HPG fork: re-entrant. add_viewer() replays the cached config and
        # keyframe to a late joiner via _broadcast_frame(), which takes this
        # lock again; with a plain Lock that deadlocked the event loop for
        # anyone joining a running session.
        self._viewers_lock = threading.RLock()
        self._session: Optional[Session] = None
        # Pass-through: no encoder/compose pump. AUs forwarded via _on_video_au.
        self._config_sent: bool = False
        self._last_config_env: Optional[bytes] = None
        self._au_seq: int = 0
        self._aus_lost_seen = 0
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.cert_sha256: str = ""
        self._http_runner: Optional[web.AppRunner] = None
        # Guards against multiple concurrent session-start threads if
        # several viewers connect during the slow connect dance.
        self._session_starting = False
        # Encoded canvas height — initial guess from canvas_h, refined
        # once we see tile 3's actual coded height.
        self._encode_h: int = 0
        self._tile3_crop_resolved: bool = False
        # Opus encoder for audio path.
        self._audio_enc: Optional[OpusEncoder] = None

    # -- lifecycle ----------------------------------------------------

    async def run_async(self) -> None:
        cache = Path.home() / ".cache" / "iss"
        cert_path, key_path, sha256 = write_cert(cache)
        self.cert_sha256 = sha256
        # Install into the login keychain only if asked AND not already trusted
        # (avoids a redundant prompt). The cert is reused across runs, so a
        # prior --trust-cert-for-safari (or the standalone trust step) makes it
        # trusted for good.
        if self._trust_cert_for_safari and not is_cert_trusted(cert_path):
            ok, detail = trust_cert_in_keychain(cert_path)
            if not ok:
                log.warning(
                    "Safari trust: could NOT install cert (%s). Safari will "
                    "still fail — approve the keychain prompt, or use "
                    "Chrome/Edge/Firefox.", detail)
        # Report ACTUAL keychain trust, not just whether the flag was passed —
        # so Safari connects whenever the cert is trusted, even on a plain `iss`
        # run after it was trusted once.
        self._safari_trusted = is_cert_trusted(cert_path)
        if self._safari_trusted:
            log.info("Safari trust: cert is keychain-trusted (Safari can connect)")
        # Match aioquic's reference http3_server.py exactly. The
        # additions I had (`max_data`, `max_stream_data`,
        # `max_datagram_size=1500`) caused TLS handshake completion to
        # stall — the reference uses defaults which are larger and
        # negotiate successfully with Chrome 147.
        # `max_datagram_frame_size` is required for HTTP/3 DATAGRAM
        # which WebTransport sits on top of.
        config = QuicConfiguration(
            is_client=False,
            alpn_protocols=H3_ALPN,
            max_datagram_frame_size=65536,
            # HPG fork: congestion control towards the browser (aioquic offers
            # "reno" and "cubic"); see _WT_CONGESTION.
            congestion_control_algorithm=_WT_CONGESTION,
        )
        config.load_cert_chain(str(cert_path), str(key_path))
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        # HPG fork: clean stop on SIGTERM/SIGINT (the launcher ends sessions so).
        import signal as _signal
        for sig in (_signal.SIGTERM, _signal.SIGINT):
            try:
                self._loop.add_signal_handler(
                    sig, lambda s=sig: self.stop(
                        "terminated" if s == _signal.SIGTERM else "interrupted"))
            except (NotImplementedError, RuntimeError):
                pass  # Windows: no loop signal handlers; KeyboardInterrupt path remains
        # Watchdog: evict viewers that have gone silent. Browsers send
        # stats every ~1s and input datagrams whenever the user moves;
        # 5+ seconds of zero traffic = tab almost certainly closed
        # without QUIC having delivered a clean CONNECTION_CLOSE yet.
        # Without this, idle_timeout (~30s) holds the SRP/SRTP session
        # open and Apple keeps encoding HEVC for nobody.
        async def _viewer_watchdog():
            while True:
                await asyncio.sleep(2.0)
                now = time.monotonic()
                with self._viewers_lock:
                    stale = [v for v in self.viewers if now - v.last_seen_t > 5.0]
                for v in stale:
                    log.info("evicting stale viewer %d (last_seen=%.1fs ago)",
                             v.session_id, now - v.last_seen_t)
                    self._end(v)
                # HPG fork: viewers that never presented a ticket.
                for v in [v for v in list(self._pending)
                          if now - v.last_seen_t > _AUTH_TIMEOUT_S]:
                    log.info("viewer %d sent no valid ticket in %.0fs — closing",
                             v.session_id, _AUTH_TIMEOUT_S)
                    self._pending.discard(v)
                    self._end(v)
                # HPG fork: optional idle limit (no input from anyone).
                if (self._idle_timeout_s and self.viewers
                        and now - self._last_input_t > self._idle_timeout_s):
                    self.stop("idle")
        asyncio.create_task(_viewer_watchdog())

        # HPG fork: server stats go to admitted viewers over their own
        # (authenticated) input stream, replacing the open GET /stats.
        rcvbuf_base = read_udp_rcvbuf_errors()
        rcvbuf_last = [rcvbuf_base]
        cpu_last = [thread_cpu_ticks(), time.monotonic()]

        async def _stats_push():
            while True:
                await asyncio.sleep(1.0)
                stats = self._server_stats()
                # HPG fork: where the CPU goes, every 10 s while a session runs.
                now_c = time.monotonic()
                if now_c - cpu_last[1] >= 10.0:
                    cur_c = thread_cpu_ticks()
                    if self._session is not None:
                        if cur_c:
                            log.info("cpu by thread (last %.0f s): %s", now_c - cpu_last[1],
                                     describe_thread_cpu(cpu_last[0], cur_c,
                                                         now_c - cpu_last[1]))
                        timing = describe_frame_timing(self._ft_rx_fwd, self._ft_fwd_sent)
                        if timing:
                            log.info("frame timing (last %.0f s): %s",
                                     now_c - cpu_last[1], timing)
                    self._ft_rx_fwd, self._ft_fwd_sent = [], []
                    cpu_last[0], cpu_last[1] = cur_c, now_c
                # HPG fork: kernel drops of Mac→bridge media because a socket
                # receive buffer was full (invisible to RTP loss counting).
                # Count THIS session's video socket (the network-wide
                # counter also includes other sessions in the same host or
                # container); fall back to the network-wide one.
                sess = self._session
                vd = sess.video_socket_drops() if sess is not None else None
                if vd is not None:
                    if vd > self._video_drops_last:
                        log.warning("video socket overflow: %d packets dropped by "
                                    "the kernel in the last second (session total "
                                    "%d)", vd - self._video_drops_last, vd)
                    self._video_drops_last = vd
                    stats["rcvbuf_errors"] = vd
                else:
                    cur = read_udp_rcvbuf_errors()
                    if cur is not None and rcvbuf_base is not None:
                        if rcvbuf_last[0] is not None and cur > rcvbuf_last[0]:
                            log.warning("UDP receive buffer overflow: %d datagrams "
                                        "dropped by the kernel in the last second "
                                        "(raise net.core.rmem_max on the host)",
                                        cur - rcvbuf_last[0])
                        rcvbuf_last[0] = cur
                        stats["rcvbuf_errors"] = cur - rcvbuf_base
                with self._viewers_lock:
                    targets = list(self.viewers)
                # HPG fork: the Mac dropped the connection under us (a
                # Remote Management settings change does that, and so does
                # the person at the Mac ending the sharing); say so instead of
                # showing the last picture forever.
                if (sess is not None and not sess.is_connected and targets
                        and not getattr(self, "_reconnect_pending", False)
                        and not getattr(self, "_mac_lost", False)):
                    self._on_mac_connection_lost()
                # HPG fork: tell the Mac what the slowest viewer can take.
                self._update_rctl_cap(targets)
                stats["bwe_kbps"] = getattr(self._session, "rctl_bwe_kbps", 0) \
                    if self._session is not None else 0
                for v in targets:
                    # Keep resyncs moving on a still screen (no frames arrive
                    # to drive them), and give each viewer its own counts.
                    v.resync_tick()
                    v.send_control({
                        "type": "server_stats", **stats,
                        "frames_dropped": v.frames_dropped,
                        "resyncs": v.resyncs,
                        "resyncing": bool(v.resync_since),
                        "path_kbps": round(v.path_kbps()),
                        "behind_ms": round(min(v.behind_s(), 60.0) * 1000),
                    })
        asyncio.create_task(_stats_push())

        # Two listeners:
        #   port (UDP)  — WebTransport / HTTP/3 over QUIC. Browsers use
        #     `serverCertificateHashes` here to trust the self-signed
        #     cert without CA validation.
        #   port (TCP)  — plain HTTP for the bootstrap page. NO TLS —
        #     navigating to `https://host:port` in the URL bar would
        #     hit Chrome's CA wall and never load. Plain HTTP avoids
        #     the cert-warning dance.
        # Listen on BOTH UDPv4 and UDPv6. Chrome resolves `localhost`
        # to both ::1 and 127.0.0.1 and prefers ::1 — without an IPv6
        # listener it sees ICMP port-unreachable and reports the WT
        # connect as ERR_CONNECTION_REFUSED without trying IPv4.
        # HPG fork: listen only on the configured address. Upstream bound
        # `::` and `0.0.0.0` unconditionally (reachable from every network).
        # The loopback default keeps the local http://localhost flow: Chrome
        # resolves localhost to ::1 first, so loopback also listens on ::1.
        hosts = [self._bind]
        if self._bind in ("127.0.0.1", "localhost"):
            hosts = ["127.0.0.1", "::1"]
        for i, host in enumerate(hosts):
            try:
                await quic_serve(
                    host=host,
                    port=self._port,
                    configuration=config,
                    create_protocol=lambda *a, **kw: _BridgeProtocol(
                        *a, bridge=self, **kw,
                    ),
                )
            except OSError as e:
                if i == 0:
                    raise
                log.debug("listener on %s skipped: %s", host, e)
        if self.serve_page:
            await self._start_http_bootstrap(hosts)
        log.info("WebTransport bridge ready on udp %s:%d", self._bind, self._port)
        log.info("server cert sha256 = %s", self.cert_sha256)
        if isinstance(self._admission, TokenVerifier) and self.serve_page:
            # Local mode: the token rides in the URL fragment, which the
            # browser never sends to any server.
            host = "localhost" if self._bind in ("127.0.0.1", "localhost") else self._bind
            log.info("  open in Chrome/Edge/Firefox: http://%s:%d/#token=%s",
                     host, self._port, self._admission.token)
        self._events.emit(
            "ready", bind=self._bind, udp_port=self._port,
            cert_sha256=self.cert_sha256, source_url=self.source_url,
            **({"token": self._admission.token}
               if isinstance(self._admission, TokenVerifier) else {}),
        )
        if self._exit_on_stdin_close:
            threading.Thread(
                target=watch_stdin_close,
                args=(sys.stdin, lambda: self.stop("launcher closed")),
                name="stdin-watch", daemon=True,
            ).start()
        if self._app and isinstance(self._admission, TokenVerifier):
            from .app import open_app_window
            url = f"http://{self._bind}:{self._port}/#token={self._admission.token}"
            self._app_window = await asyncio.get_running_loop().run_in_executor(
                None, open_app_window, url, self._app_browser,
                lambda: self.stop("window closed"))
        await self._stop_event.wait()
        await asyncio.sleep(_GOODBYE_S + 0.1)      # see _end_after_message

    async def _start_http_bootstrap(self, hosts: list) -> None:
        """Tiny aiohttp server that delivers the viewer page + cert
        hash over plain HTTP on the same port number (different
        protocol — TCP vs UDP, so no conflict). Eliminates the
        Chrome self-signed-cert warning page.

        HPG fork: only in local mode (--no-page for the launcher, whose page
        comes from its own HTTPS origin), bound to the configured address,
        and without the unauthenticated POST /log and GET /stats (both now go
        over the viewer's authenticated WebTransport stream)."""
        nocache = {
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        }

        async def index(_req: web.Request) -> web.Response:
            html = (_STATIC_DIR / "index.html").read_bytes()
            return web.Response(
                body=html, content_type="text/html", headers=nocache,
            )

        async def cert_hash(_req: web.Request) -> web.Response:
            return web.Response(
                text=self.cert_sha256, headers=nocache,
            )

        async def wt_config(_req: web.Request) -> web.Response:
            """Client bootstrap config. `safariTrusted` tells the page
            whether our cert is installed in the keychain — if so, Safari
            connects WITHOUT serverCertificateHashes (which WebKit doesn't
            support) and validates via the system trust store instead."""
            return web.json_response(
                {"safariTrusted": self._safari_trusted,
                 "videoSingleStream": _VIDEO_SINGLE_STREAM,
                 # In dynamic ("Auto") mode the page reports its window size so
                 # the host re-encodes to match; a fixed --advertise is left
                 # untouched (respect the user's explicit resolution choice).
                 "dynamic": bool(self._config.dynamic_resolution),
                 "sourceUrl": self.source_url}, headers=nocache,
            )

        async def audio_worklet(_req: web.Request) -> web.Response:
            js = (_STATIC_DIR / "audio-worklet.js").read_bytes()
            return web.Response(
                body=js, content_type="application/javascript",
                headers=nocache,
            )

        app = web.Application()
        app.router.add_get("/", index)
        app.router.add_get("/cert-hash", cert_hash)
        app.router.add_get("/wt-config", wt_config)
        app.router.add_get("/audio-worklet.js", audio_worklet)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        for host in hosts:
            try:
                await web.TCPSite(runner, host, self._port).start()
            except OSError as e:
                log.debug("page listener on %s skipped: %s", host, e)
        self._http_runner = runner

    def run(self) -> int:
        try:
            asyncio.run(self.run_async())
        except KeyboardInterrupt:
            self._end_reason = self._end_reason or "interrupted"
        finally:
            self._teardown_session()
            if self._app_window is not None:
                # Window closed, page left, or the launcher/user stopped iss:
                # close it now. Otherwise (the Mac side ended) the page shows
                # why; close it when the user does (at most 10 minutes later).
                gone = self._end_reason in (
                    "window closed", "viewer left", "terminated", "interrupted",
                    "launcher closed")
                self._app_window.finish(wait_s=0 if gone else 600)
        if self._exit_code:
            import sys as _sys
            print(f"iss bridge: {self._end_reason}", file=_sys.stderr)
        return self._exit_code

    # -- HPG fork: admission, rights, lifecycle ------------------------

    def register_pending(self, viewer: _ViewerSession) -> bool:
        """A WebTransport session opened; it must authenticate before it
        counts. Refuse when too many are already waiting (cheap DoS guard)."""
        if self._stop_event is not None and self._stop_event.is_set():
            return False
        if len(self._pending) >= _MAX_PENDING:
            log.warning("too many unauthenticated viewers waiting; refusing one")
            return False
        self._pending.add(viewer)
        return True

    def _authenticate(self, viewer: _ViewerSession, msg: dict) -> None:
        self._pending.discard(viewer)
        try:
            if msg.get("type") != "auth":
                raise AdmissionError("first message must be the ticket")
            if "ticket" in msg and hasattr(self._admission, "_key"):
                adm = self._admission.check(str(msg["ticket"]))
            elif "token" in msg and isinstance(self._admission, TokenVerifier):
                adm = self._admission.check(str(msg["token"]))
            else:
                raise AdmissionError("wrong kind of credential")
        except AdmissionError as e:
            log.warning("viewer %d refused: %s", viewer.session_id, e)
            viewer.send_control({"type": "auth_failed", "reason": str(e)})
            self._end_after_message(viewer)
            return
        viewer.admission = adm
        viewer.joined_t = time.monotonic()
        # Rights: view-only if the ticket says so, the bridge is view-only, or
        # someone else already has control (at most one controlling viewer).
        ro = adm.read_only or self._view_only
        busy = False
        if not ro and self._controller is not None and self._controller in self.viewers:
            log.info("viewer %d asked for control but viewer %d has it; view-only",
                     viewer.session_id, self._controller.session_id)
            ro = busy = True
        viewer.read_only = ro
        if not ro:
            self._controller = viewer
        if self._owner is None and not adm.is_joiner:
            self._owner = viewer
        viewer.send_control({"type": "auth_ok", "read_only": ro,
                             "source_url": self.source_url,
                             "clipboard": self._clipboard and not ro,
                             **({"clipboard_on": self._clipboard_on}
                                if self._clipboard and not ro else {}),
                             **({"busy": True} if busy else {})})
        self._events.emit("viewer_joined", user=adm.user, sid=adm.sid,
                          read_only=ro, viewers=len(self.viewers) + 1)
        self._events.user_connected(adm.user)
        log.info("viewer %d admitted: user=%r sid=%r %s", viewer.session_id,
                 adm.user, adm.sid, "view-only" if ro else "control")
        self.add_viewer(viewer)

    def _end(self, viewer: _ViewerSession) -> None:
        """End one viewer's WebTransport session (and count it as gone)."""
        if viewer.close_cb is not None:
            viewer.close_cb()          # → protocol → remove_viewer
        else:
            self.remove_viewer(viewer)

    def _end_after_message(self, viewer: _ViewerSession) -> None:
        """HPG fork: count the viewer as gone now, but close its link a moment
        later. Closed at once, the browser sometimes dropped the message just
        sent (1 in 12 in the lab) and the page could only say that the
        connection was lost."""
        if self._loop is None or viewer.close_cb is None:
            self._end(viewer)
            return
        viewer.input_callback = lambda *_a, **_k: None     # nothing more from it
        self._loop.call_later(_GOODBYE_S, viewer.close_cb)
        self.remove_viewer(viewer)

    def stop(self, reason: str, exit_code: int = 0) -> None:
        """End the whole bridge: all viewers, the Mac session, the process."""
        loop = self._loop
        if loop is not None and threading.current_thread() is not threading.main_thread():
            loop.call_soon_threadsafe(self.stop, reason, exit_code)
            return
        if self._stop_event is None or self._stop_event.is_set():
            return
        self._end_reason = reason
        self._exit_code = exit_code
        # Set first: ending viewers below must not schedule a linger timer.
        self._stop_event.set()
        self._cancel_linger()
        log.info("bridge stopping: %s", reason)
        for v in list(self._pending) + list(self.viewers):
            v.send_control({"type": "ended", "reason": reason, "exit_code": exit_code,
                            "text": plain_reason(reason)})
            self._end_after_message(v)
        self._pending.clear()
        self._teardown_session()
        self._events.emit("ended", reason=reason, exit_code=exit_code)

    def _update_rctl_cap(self, viewers) -> None:
        """Smoothed ceiling = _RCTL_PATH_SHARE x the slowest viewer's path
        rate. Falls quickly when a path slows, rises slowly when it recovers
        (a congestion window that just grew can shrink again on the next
        loss). Kept while no viewer is connected (linger)."""
        session = self._session
        if session is None:
            return
        rates = [r for r in (v.path_kbps() for v in viewers) if r > 0]
        if not rates:
            return
        target = min(rates) * _RCTL_PATH_SHARE
        prev = getattr(self, "_rctl_cap_smooth", None)
        if prev is None:
            cap = target
        elif target < prev:
            cap = prev + 0.5 * (target - prev)
        else:
            cap = prev + 0.1 * (target - prev)
        self._rctl_cap_smooth = cap
        cap_i = int(min(_RCTL_MAX_KBPS, max(_RCTL_MIN_KBPS, cap)))
        session.set_rctl_cap(cap_i)
        now = time.monotonic()
        if now - getattr(self, "_rctl_log_t", 0.0) > 10.0:
            self._rctl_log_t = now
            log.info("rate control: slowest viewer path %.0f kbit/s -> asking the "
                     "Mac for at most %d kbit/s (sent %d)", min(rates), cap_i,
                     getattr(session, "rctl_bwe_kbps", 0))

    def _server_stats(self) -> dict:
        sess = self._session
        decoder, rcv, lost, last_age, silent = "?", 0, 0, -1.0, 0.0
        if sess is not None:
            try:
                decoder = sess.hw_accel or "software"
                rcv, lost = sess.packet_stats
                last_age = sess.last_publish_age_s
                silent = float(sess.media_silent_s)
            except Exception as e:
                log.debug("stats read failed: %s", e)
        return {
            "decoder": decoder,
            "loss_pct": round((lost / rcv * 100.0) if rcv > 0 else 0.0, 2),
            "stuck_s": round(max(0.0, last_age), 1),
            # HPG fork: a still screen keeps its reports coming, so this
            # tells "nothing changes" from "the Mac is gone".
            "mac_silent_s": round(silent, 1),
            "viewers": len(self.viewers),
            "encoder": "passthrough-h264",
        }

    def _cancel_linger(self) -> None:
        if self._linger_handle is not None:
            self._linger_handle.cancel()
            self._linger_handle = None

    def _linger_expired(self) -> None:
        self._linger_handle = None
        with self._viewers_lock:
            if self.viewers:
                return
        self._teardown_session()
        if self._exit_after_session:
            self.stop("viewer left")

    # -- viewer management --------------------------------------------

    def add_viewer(self, viewer: _ViewerSession) -> None:
        self._cancel_linger()
        with self._viewers_lock:
            self.viewers.append(viewer)
            if self._session is None and not self._session_starting:
                if self._needs_password():
                    self._ask_password(viewer)
                else:
                    self._start_session()
            elif self._session is not None:
                # Late joiner: resend the geometry/codec config, and FIR all
                # tiles so a fresh keyframe (with SPS/PPS prepended in
                # _on_video_au) follows for this viewer to start decoding.
                if self._last_config_env is not None:
                    self._send_to(viewer, self._last_config_env)
                # Replay the most-recent cached keyframe so the joiner can paint
                # right away. On an idle host (where the FIR below goes
                # unanswered) this is the ONLY way it gets a decodable frame;
                # on an active host the fresh IDR re-syncs immediately after.
                # HPG fork: both only to the joiner. A config empties the
                # canvas, so the people already watching saw black and then
                # this older picture.
                for kf_env in list(getattr(self, "_last_keyframe_env", {}).values()):
                    self._send_to(viewer, kf_env)
                if _FORCE_KEYFRAME_ON_JOIN:
                    try:
                        self._session.request_fir(None)
                    except Exception:
                        pass

    def remove_viewer(self, viewer: _ViewerSession) -> None:
        self._pending.discard(viewer)
        with self._viewers_lock:
            try:
                self.viewers.remove(viewer)
            except ValueError:
                return
            remaining = len(self.viewers)
        log.info("WT viewer %d disconnected (remaining=%d)",
                 viewer.session_id, remaining)
        adm = viewer.admission
        if adm is not None:
            dur_ms = int((time.monotonic() - viewer.joined_t) * 1000)
            reason = self._end_reason or "viewer left"
            self._events.emit("viewer_left", user=adm.user, sid=adm.sid,
                              duration_ms=dur_ms, viewers=remaining)
            self._events.user_disconnected(adm.user, dur_ms, reason)
        if viewer is self._controller:
            self._controller = None
        if viewer is self._owner:
            # HPG fork (relay semantics): when the session owner leaves, the
            # joiners go too.
            self._owner = None
            for v in list(self.viewers):
                if v.admission is not None and v.admission.is_joiner:
                    v.send_control({"type": "ended", "reason": "session owner left",
                                    "text": plain_reason("session owner left")})
                    self._end_after_message(v)
        if remaining == 0 and not self.viewers:
            # Keep the Mac session briefly so a page reload doesn't force a
            # fresh Mac login (and, for an own-session login, re-trigger the
            # alt-session reconnect path).
            if self._linger_s and self._loop is not None and \
                    (self._stop_event is None or not self._stop_event.is_set()):
                self._cancel_linger()
                self._linger_handle = self._loop.call_later(
                    self._linger_s, self._linger_expired)
            else:
                self._linger_expired()

    def request_keyframe(self, force: bool = False) -> None:
        """Rate-limited FIR request, shared by recovery paths (decoder reset,
        single-stream reset-on-backlog). Suppress a redundant request while one
        is still in flight (_kf_req_fir_t is cleared in _on_video_au when the
        IDR arrives). HPG fork: `force` (a viewer's own resync retry, already
        paced at _KEYFRAME_RETRY_S) bypasses the in-flight check: the Mac
        answers about 1 s later and may ignore a request, so an old in-flight
        marker must not block the retry."""
        now = time.monotonic()
        pending = getattr(self, "_kf_req_fir_t", 0.0)
        if not force and pending and (now - pending) <= 0.3:
            return
        try:
            if self._session is not None:
                self._session.request_fir(None)
                self._kf_req_fir_t = now
        except Exception:  # noqa: BLE001
            pass

    # -- session + encoder lifecycle ----------------------------------

    def _start_session(self) -> None:
        """Start the Mac session off the event loop (call with the viewers
        lock held). session.connect() does sync SRP+RFB+burst gather (5-10s);
        on the asyncio loop this would freeze QUIC event processing and
        Chrome times out the WT keepalive."""
        self._session_starting = True
        threading.Thread(
            target=self._start_session_thread,
            name="wt-session-start", daemon=True,
        ).start()

    # HPG fork: Mac password typed in the page (--app without --password-stdin).
    def _needs_password(self) -> bool:
        return self._password_from_page and not self._config.password

    def _ask_password(self, viewer, error: str = "") -> None:
        viewer.send_control({"type": "need_password", "user": self._config.username,
                             "name": self._mac_name, "error": error,
                             "tries_left": self._pw_tries_left})

    def _take_password(self, value) -> None:
        if not isinstance(value, str) or not value or len(value) > 256:
            return
        with self._viewers_lock:
            if self._session is not None or self._session_starting \
                    or not self._needs_password():
                return
            self._config = dataclasses.replace(self._config, password=value)
            self._start_session()

    def _password_refused(self, reason: str) -> None:
        """On the loop: the Mac refused the typed password; ask again."""
        self._config = dataclasses.replace(self._config, password="")
        for v in list(self.viewers):
            self._ask_password(v, error=reason)

    def _start_session_thread(self, auto: bool = False) -> None:
        """Off-loop: do the slow SRP+RFB+burst dance, then install
        encoder + start the pump thread. Runs once per bridge
        lifecycle (cleared in _teardown_session). `auto`: one try of the
        automatic return after a lost connection (shares nothing when
        somebody is signed in at the Mac)."""
        try:
            if getattr(self, "_sign_in_stop", False):
                # HPG fork: a page reload, another viewer or a new resolution
                # must not bring the picture back; only the click does.
                self._session_starting = False
                for v in list(self.viewers):
                    v.send_control(self._sign_in_msg)
                return
            log.info("starting iss session (%s)", self._config.host)
            stop_on_sign_in = getattr(self, "_stop_on_sign_in", False)
            # HPG fork: a restart (new resolution, another viewer) shows only
            # the person shown before; the Mac may have a new one by now.
            shown = getattr(self, "_shown_user", None)
            restart = stop_on_sign_in and shown is not None
            cfg = self._config
            if auto or stop_on_sign_in:
                cfg = dataclasses.replace(
                    cfg, refuse_occupied=auto or restart, stop_on_sign_in=stop_on_sign_in,
                    expect_user=shown if restart and not auto else "")
            session = Session(cfg)
            # HPG fork: before connecting, or a copy made on the Mac right then
            # would still be fetched.
            session.clipboard_paused = not self._clipboard_on
            try:
                session.connect()
            except Exception:
                # The next try must not join somebody who signs in meanwhile.
                if stop_on_sign_in and self._shown_user is None:
                    self._shown_user = getattr(session, "shown_user", None)
                raise
            if stop_on_sign_in:
                session.set_sign_in_callback(self._sign_in_seen)
                self._prompt_seen = session.prompt_seen
                self._shown_user = session.shown_user
                if session.sign_in_held:
                    session.close()
                    self._session_starting = False
                    self._sign_in_seen(session.sign_in_why)
                    return
            # Pass-through: forward Apple's H.264 access units straight to
            # viewers — NO compose, NO re-encode. The native decoder still runs
            # inside Session (it drives FIR/keyframe recovery, which the browser
            # rides via the same forwarded keyframes); we just tap the
            # reassembled per-tile AUs in _on_video_au.
            self._config_sent = False
            self._last_config_env = None
            # Most-recent keyframe envelope per tile — replayed to a late-joining
            # viewer so it can paint immediately even when the host is idle and
            # won't answer a FIR with a fresh IDR (see add_viewer).
            self._last_keyframe_env = {}
            self._au_seq = 0
            self._aus_lost_seen = 0
            # Reset dynamic-resolution dedup state so a reconnect at the SAME
            # window size still re-advertises (the new session starts at the
            # host's default canvas, not the previous re-advertised size).
            self._last_resize_wh = None
            self._last_config_wh = None
            session.set_video_au_callback(self._on_video_au)
            # Cursor (RFB enc 1104): forward pixmaps so the browser paints the
            # host cursor shape as the canvas CSS cursor — and, crucially, the
            # cursor is NOT baked into the framebuffer, so moving the mouse
            # doesn't dirty the frame / wake the encoder.
            session.set_cursor_callback(self._on_cursor)
            if self._clipboard:
                session.clipboard_paused = not self._clipboard_on
                session.set_clipboard_text_callback(self._on_mac_clipboard)
            # Audio: opus encoder + callback hook. Audio runs on its
            # own thread (the session's audio RX thread). Each Opus
            # packet is sent as a WebTransport DATAGRAM (RFC 9297) —
            # one UDP datagram per packet, no stream-credit cost.
            # Datagrams are unreliable but Opus tolerates single-
            # packet loss gracefully (PLC fills ~5 ms gaps).
            audio_enc = None
            try:
                audio_enc = OpusEncoder()
                session.set_audio_callback(self._on_audio)
            except Exception as e:
                log.warning("audio disabled: opus init failed (%s)", e)
            with self._viewers_lock:
                self._session = session
                self._audio_enc = audio_enc
                # Gate pump: the browser path forwards AUs via _on_video_au and
                # never calls get_frame(), but get_frame() is where the quality
                # gate marks clean/concealed and drives FIR/keyframe recovery —
                # without it the stream wedges after ~15s (decode loses refs, no
                # FIR, Apple stops sending). Pump get_frame() on a thread and
                # discard the frames purely to keep recovery alive.
                self._pump_stop = threading.Event()
                self._gate_thread = threading.Thread(
                    target=self._gate_pump_loop, name="wt-gate-pump", daemon=True)
                self._gate_thread.start()
            self._session_attempts = 0
            if self._held():
                # HPG fork: somebody signed in just now; _on_sign_in may have
                # looked for this session before it was there.
                self._teardown_session()
                return
            self._mac_connected_t = time.monotonic()
            # HPG fork: a session that came up any way (the Reconnect click, a
            # page reload, another viewer joining, a resolution change) ends
            # the "Mac closed the connection" wait for everyone.
            if ((getattr(self, "_mac_lost", False)
                    or getattr(self, "_mac_lost_reconnecting", False))
                    and self._loop is not None):
                self._loop.call_soon_threadsafe(self._mac_back)
            self._events.emit("mac_connected", host=self._config.host,
                              user=self._config.username,
                              udp_rcvbuf=getattr(session, "udp_rcvbuf", 0))
        except Exception as e:
            self._session_starting = False
            self._session_attempts += 1
            # HPG fork: never retry a refused login — upstream retried every
            # 1.5 s for as long as a viewer stayed, each try counting as more
            # failed logins on the Mac (account lockout). Session-select
            # refusals (no right to share without asking, popup unanswered)
            # don't heal on retry either. Other failures get bounded retries.
            from ...proxy.protocol.auth import AuthError as _AuthError
            from ...proxy.protocol.negotiation import SessionOccupied
            if isinstance(e, SessionOccupied) and not auto:
                self._session_attempts = 0
                self._sign_in_seen("found at a restart")
                return
            if isinstance(e, _AuthError):
                if auto and self._loop is not None:
                    log.error("automatic reconnect: login refused; no more tries")
                    self._loop.call_soon_threadsafe(self._auto_cancel)
                log.error("Mac login failed: %s", e)
                if self._password_from_page and not account_locked(e):
                    self._pw_tries_left -= 1
                    if self._pw_tries_left > 0 and self._loop is not None:
                        self._loop.call_soon_threadsafe(
                            self._password_refused, "wrong user name or password")
                        return
                self.stop(f"Mac login failed: {e}", exit_code=2)
                return
            if auto:
                # HPG fork: the automatic return counts its own tries.
                self._session_attempts -= 1
                if self._loop is not None:
                    self._loop.call_soon_threadsafe(
                        self._auto_try_failed, isinstance(e, SessionOccupied), str(e))
                return
            if "session-select" in str(e):
                log.error("session start refused: %s", e)
                self.stop(str(e), exit_code=3)
                return
            if self._session_attempts >= _MAX_SESSION_ATTEMPTS:
                log.error("session start failed %d times: %s",
                          self._session_attempts, e)
                self.stop(f"could not start the screen stream: {e}", exit_code=1)
                return
            log.error("session start failed: %s — retrying in 1.5 s", e)
            # Auto-retry: schedule another start attempt while we still
            # have at least one viewer connected. Apple's burst is
            # transient — VPS/SPS/PPS sometimes don't survive the first
            # window, and a fresh session gather usually succeeds.
            def _retry():
                with self._viewers_lock:
                    needs_retry = (
                        self._session is None
                        and not self._session_starting
                        and bool(self.viewers)
                    )
                    if not needs_retry:
                        return
                    self._session_starting = True
                threading.Thread(
                    target=self._start_session_thread,
                    name="wt-session-retry", daemon=True,
                ).start()
            threading.Timer(1.5, _retry).start()

    def _on_cursor(self, img) -> None:
        """Cursor RX thread → fan-out one enc-1104 pixmap (RGBA8888 + hotspot)
        to every viewer. The browser turns it into the canvas CSS cursor."""
        loop = self._loop
        if loop is None or img is None or not getattr(img, "rgba", None) or self._held():
            return
        try:
            env = _cursor_envelope(img.width, img.height,
                                   img.hotspot_x, img.hotspot_y, img.rgba)
        except Exception:
            return
        self._broadcast_frame(env)

    def _on_audio(self, pcm) -> None:
        """Audio RX thread → opus encode → fan-out. PCM is float32
        stereo at 48 kHz."""
        enc = self._audio_enc
        loop = self._loop
        if enc is None or loop is None or self._held():
            return
        # Skip Opus encode entirely if no viewer's AudioContext is in
        # the `running` state (browser autoplay-policy default = no
        # listener). Saves ~5% of one CPU core on a busy box. Re-armed
        # via the stats handler when any viewer reports audio_ctx=
        # `running` in the last 2 s.
        if (time.monotonic() - getattr(self, "_audio_listener_last_t", 0.0)) > 2.0:
            return
        # Log every-Nth-callback so we can verify audio is flowing.
        self._audio_calls = getattr(self, "_audio_calls", 0) + 1
        if self._audio_calls in (1, 100, 1000) or self._audio_calls % 5000 == 0:
            log.info("audio callback #%d: pcm shape=%s",
                     self._audio_calls, getattr(pcm, "shape", "?"))
        try:
            packets = enc.encode(pcm)
        except Exception as e:
            log.warning("audio encode error: %s", e)
            return
        if not packets:
            return
        self._audio_packets_sent = getattr(self, "_audio_packets_sent", 0) + len(packets)
        for opus_bytes, ts_us in packets:
            envelope = _audio_envelope(opus_bytes, ts_us)
            with self._viewers_lock:
                viewers = list(self.viewers)
            for viewer in viewers:
                loop.call_soon_threadsafe(viewer.send_datagram, envelope)

    def _log_browser_sps(self, sps: bytes) -> None:
        """HPG fork: the SPS the browsers get, once per distinct one, so a
        test can see which rewrite is in effect (e.g. refs= with
        ISS_BROWSER_SPS_REFS=keep)."""
        logged = self.__dict__.setdefault("_browser_sps_logged", set())
        if not _VIDEO_DIAG or sps in logged or len(logged) >= 8:
            return
        logged.add(sps)
        log.info("video diag: browser sps %s", sps_summary(sps))

    def _kf_line_due(self, who: str, seq: int) -> Optional[int]:
        """One keyframe byte-match line per new keyframe and side: a replay
        of the same keyframe (the cached one sent again after a decoder
        reset) is left out, and so is anything within 0.2 s of the last line
        (a safety net; the log filter keeps 40 lines / 10 s). Returns how
        many were left out since the last line, or None to leave this one
        out."""
        state = self.__dict__.setdefault("_kf_line_state", {})
        last_t, last_seq, skipped = state.get(who, (-1e9, None, 0))
        now = time.monotonic()
        if seq == last_seq or now - last_t < 0.2:
            state[who] = (last_t, last_seq, skipped + 1)
            return None
        state[who] = (now, seq, 0)
        return skipped

    def _log_kf_sent(self, seq: int, au_bytes: bytes) -> None:
        """HPG fork: length and CRC32 of each keyframe as sent (parameter
        sets included); the page reports the same for what it decodes."""
        if not _VIDEO_DIAG:
            return
        skipped = self._kf_line_due("sent", seq)
        if skipped is not None:
            log.info("video diag: kf sent seq=%d kf_bytes=%d crc=%08x skipped=%d",
                     seq, len(au_bytes), zlib.crc32(au_bytes), skipped)

    def _log_kf_received(self, viewer, msg: dict) -> None:
        if not _VIDEO_DIAG:
            return
        try:
            seq = int(msg.get("seq", -1))
            size = int(msg.get("bytes", -1))
            crc = int(msg.get("crc", 0)) & 0xFFFFFFFF
        except (TypeError, ValueError):
            return
        sid = getattr(viewer, "session_id", 0)
        skipped = self._kf_line_due("browser%s" % sid, seq)
        if skipped is not None:
            log.info("video diag: kf browser[%s] seq=%d kf_bytes=%d crc=%08x skipped=%d",
                     sid, seq, size, crc, skipped)

    @staticmethod
    def _codec_string(session) -> str:
        """WebCodecs codec id 'avc1.PPCCLL' from the SPS (profile/constraint/
        level bytes). Falls back to High@5.0 if the SPS isn't available yet."""
        sps, _ = session.video_params()
        if sps:
            sps = _browser_sps(sps)
        if len(sps) >= 4:
            return "avc1." + sps[1:4].hex()
        return "avc1.640032"

    def _on_video_au(self, tile_idx: int, ts: int, au_bytes: bytes) -> None:
        """Video-process thread → forward one tile's H.264 access unit to every
        viewer as a per-tile unidirectional stream. Keyframes get SPS/PPS
        prepended (Annex-B) so a WebCodecs decoder can start without a separate
        description. The first AU also pushes a one-time geometry/codec config."""
        loop = self._loop
        session = self._session
        if loop is None or session is None or self._held():
            return
        # HPG fork: stage timing (first packet received -> handed to viewers).
        fwd_t = time.monotonic()
        rx_t = getattr(session, "last_au_rx_t", 0.0)
        if rx_t:
            self._ft_rx_fwd.append(fwd_t - rx_t)
        is_key = au_is_keyframe(au_bytes)
        if _PROFILE:
            now = time.monotonic()
            last = getattr(self, "_prof_last_au", 0.0)
            if last:
                gap = (now - last) * 1000
                if gap > 80:
                    log.info("iss FORWARD GAP %.0fms (key=%s, tile=%d, bytes=%d)",
                             gap, is_key, tile_idx, len(au_bytes))
            self._prof_last_au = now
            if is_key:
                log.info("iss KEYFRAME (tile=%d, bytes=%d)", tile_idx, len(au_bytes))
        if is_key:
            # An IDR arrived — clear any in-flight FIR request (see the
            # keyframe-request gating in handle_input_event).
            if getattr(self, "_kf_req_fir_t", 0.0):
                self._kf_req_fir_t = 0.0
        if is_key and not au_has_sps(au_bytes):
            # Only inject SPS/PPS when the keyframe doesn't already carry them
            # in-band — otherwise duplicate parameter sets make WebCodecs throw
            # 'Decoding error' on every keyframe.
            sps, all_pps = session.video_params()
            if sps:
                sps = _browser_sps(sps)
                self._log_browser_sps(sps)
                pps = next(iter(all_pps.values()), b"")
                au_bytes = (b"\x00\x00\x00\x01" + sps
                            + b"\x00\x00\x00\x01" + pps + au_bytes)
        cw, ch = session.canvas_dims
        # Per-host-display rects within the combined canvas (0x451 layout). Lets
        # a viewer crop to a single host monitor (?display=N) so a multi-monitor
        # host isn't shown as one squished/black canvas, and drives the Displays
        # picker. The layout can arrive/change AFTER the first keyframe (the
        # 0x451 is async on the control channel), so re-send config when it
        # changes even if the canvas size didn't.
        drects = [
            {"id": r.display_id, "x": r.x, "y": r.y, "w": r.w, "h": r.h}
            for r in session.display_rects
        ]
        _content = session.display_content_rect
        content_rect = (
            {"x": _content.x, "y": _content.y, "w": _content.w, "h": _content.h}
            if _content is not None else None
        )
        # (Re)send config on the first frame, and again when the canvas size
        # changes mid-session (dynamic resolution) — but only on a keyframe, so
        # the browser re-inits its decoder at the new size on a clean IDR that
        # already carries the new SPS (a delta at the new size would fail).
        if (not self._config_sent
                or (is_key and (cw, ch) != getattr(self, "_last_config_wh", None))
                or (is_key and drects != getattr(self, "_last_config_drects", None))
                or (is_key and content_rect
                    != getattr(self, "_last_config_content_rect", None))):
            nt = max(1, session.num_tiles)
            self._last_config_wh = (cw, ch)
            self._last_config_drects = drects
            self._last_config_content_rect = content_rect
            cfg = json.dumps({
                "num_tiles": nt, "canvas_w": cw, "canvas_h": ch,
                "tile_h": ch // nt, "codec": self._codec_string(session),
                "display_rects": drects,
                "content_rect": content_rect,
                "hidpi_scale": self._display_scale(),
            }).encode()
            self._last_config_env = _config_envelope(cfg)
            self._config_sent = True
            self._broadcast_frame(self._last_config_env)
        # Monotonic per-AU sequence in forward order (= the native decode
        # order). The browser reorders by this before decoding.
        # HPG fork: a picture that got lost on the way from the Mac leaves a gap
        # in the numbers, so the page holds the last good picture instead of
        # drawing changes on one that is missing something.
        lost = getattr(session, "aus_lost", 0)
        if lost != self._aus_lost_seen:
            self._aus_lost_seen = lost
            self._au_seq = (self._au_seq + 1) & 0xFFFFFFFF
        seq = self._au_seq
        self._au_seq = (self._au_seq + 1) & 0xFFFFFFFF
        # Stamp iss's own monotonic send time in µs (the browser decodes with a
        # synthetic timestamp and ignores this field, so it's free to carry a
        # real-time send clock for end-to-end latency measurement — the source
        # RTP ts here ran at ~90kHz, which read as µs looked like 0.9s/s of fake
        # "latency growth").
        send_us = int(time.monotonic() * 1_000_000) & 0xFFFFFFFFFFFFFFFF
        env = _frame_envelope(au_bytes, is_key, send_us, tile_idx, seq)
        if is_key:
            self._log_kf_sent(seq, au_bytes)
            # Cache the latest keyframe (SPS/PPS already prepended above) to
            # bootstrap late joiners on an idle host — see add_viewer.
            self._last_keyframe_env[tile_idx] = env
        self._broadcast_frame(env, fwd_t)

    def _gate_pump_loop(self) -> None:
        """Drain get_frame() for every tile so the quality gate + FIR recovery
        run (the browser path consumes AUs directly, never get_frame). Frames
        are discarded — this exists only to keep the native recovery alive."""
        session = self._session
        if session is None:
            return
        nt = session.num_tiles
        stop = self._pump_stop
        while not stop.is_set():
            try:
                for ti in range(nt):
                    session.get_frame(ti)
            except Exception:
                pass
            stop.wait(0.016)  # ~60 Hz

    def _broadcast_frame(self, envelope: bytes, fwd_t: float = 0.0) -> None:
        loop = self._loop
        if loop is None:
            return
        with self._viewers_lock:
            viewers = list(self.viewers)
        for viewer in viewers:
            if fwd_t:
                loop.call_soon_threadsafe(self._timed_send, viewer, envelope, fwd_t)
            else:
                loop.call_soon_threadsafe(viewer.send_frame, envelope)

    def _send_to(self, viewer, envelope: bytes) -> None:
        """HPG fork: to one viewer, in order with _broadcast_frame."""
        if self._loop is not None and viewer is not None:
            self._loop.call_soon_threadsafe(viewer.send_frame, envelope)

    def _timed_send(self, viewer, envelope: bytes, fwd_t: float) -> None:
        """HPG fork: on the event loop — hand-off -> written to the stream."""
        self._ft_fwd_sent.append(time.monotonic() - fwd_t)
        viewer.send_frame(envelope)

    def _teardown_session(self) -> None:
        had_session = self._session is not None
        # HPG fork: this session's kernel drops on its video socket, read
        # before the socket closes (for the log and the launcher's event).
        video_drops = None
        if had_session:
            try:
                video_drops = self._session.video_socket_drops()
            except Exception:
                video_drops = None
        pump_stop = getattr(self, "_pump_stop", None)
        if pump_stop is not None:
            pump_stop.set()
        gt = getattr(self, "_gate_thread", None)
        if gt is not None:
            gt.join(timeout=1.0)
            self._gate_thread = None
        if self._session is not None:
            try:
                self._session.set_video_au_callback(None)
            except Exception:
                pass
            try:
                self._session.set_cursor_callback(None)
            except Exception:
                pass
            try:
                self._session.set_clipboard_text_callback(None)
            except Exception:
                pass
        if self._audio_enc is not None:
            self._audio_enc.close()
            self._audio_enc = None
        if self._session is not None:
            self._session.set_audio_callback(None)
            self._session.close()
            self._session = None
        self._session_starting = False
        self._video_drops_last = 0
        if had_session:
            self._torn_down_t = time.monotonic()
            self._events.emit("mac_disconnected", video_drops=video_drops)
            log.info("iss session torn down (video socket drops: %s)", video_drops)

    # -- input handling -----------------------------------------------

    def handle_input_datagram(self, viewer, data: bytes) -> None:
        """Mouse-move datagrams from the browser. Fixed 13-byte format:
        [type:1=0x10][buttons:u32 BE][x:i32 BE][y:i32 BE]"""
        viewer.last_seen_t = time.monotonic()
        if self._session is None or self._held():
            return
        # HPG fork: pointer input only from the one viewer with control.
        if viewer.admission is None or viewer.read_only:
            return
        self._note_input(viewer)
        if len(data) != 13 or data[0] != 0x10:
            log.debug("input datagram: bad len=%d type=%d", len(data), data[0] if data else -1)
            return
        buttons = int.from_bytes(data[1:5], "big")
        x = int.from_bytes(data[5:9], "big", signed=True)
        y = int.from_bytes(data[9:13], "big", signed=True)
        self._input_dgrams_rx = getattr(self, "_input_dgrams_rx", 0) + 1
        if self._input_dgrams_rx in (1, 50, 200, 1000):
            log.info(
                "input datagram #%d: buttons=%d xy=(%d,%d)",
                self._input_dgrams_rx, buttons, x, y,
            )
        try:
            self._session.input.pointer_event(buttons, x, y)
        except Exception as e:
            log.debug("mouse datagram dispatch error: %s", e)

    def _note_input(self, viewer: _ViewerSession) -> None:
        self._last_input_t = time.monotonic()
        if viewer.admission is not None:
            self._events.user_active(viewer.admission.user)

    def handle_input_event(self, msg: dict, viewer=None) -> None:
        """Dispatch one decoded JSON input event to the iss session."""
        # HPG fork: the first line from a viewer is its credential.
        if viewer is not None and viewer.admission is None:
            self._authenticate(viewer, msg)
            return
        kind = msg.get("type")
        if kind == "mac_password":
            # Allowed for view-only viewers too: it's the Mac login, not input.
            self._take_password(msg.get("password"))
            return
        if kind == "log":
            # Browser diagnostics, now over the authenticated stream (was an
            # open POST /log). One bounded line, at debug unless an error.
            logf = log.warning if msg.get("level") == "error" else log.debug
            logf("browser[%s]: %s", getattr(viewer, "session_id", "?"),
                 clean_log_text(msg.get("msg", "")))
            return
        if kind == "kfcheck":
            self._log_kf_received(viewer, msg)
            return
        if viewer is not None and viewer.read_only and kind not in (
                "keyframe", "stats"):
            return  # view-only: no mouse, keys, scroll, resize, resolution
        if kind not in ("keyframe", "stats") and viewer is not None:
            self._note_input(viewer)
        if kind == "keyframe":
            # A browser decoder reset and needs a fresh keyframe to restart.
            # macOS answers a FIR with an IDR in ~75ms, so send one per reset.
            # The ONLY thing we suppress is a redundant FIR while a previous
            # one's IDR is still in flight (gated by _kf_req_fir_t, which
            # _on_video_au clears when the IDR arrives). A stale in-flight FIR
            # (>300ms, IDR likely lost) is retried. The old fixed 0.5s rate
            # limit dropped the recovery FIR during rapid resets → the browser
            # then waited ~920ms for the next *natural* keyframe = the freeze.
            now = time.monotonic()
            pending_fir = getattr(self, "_kf_req_fir_t", 0.0)
            if not pending_fir or (now - pending_fir) > 0.3:
                try:
                    if self._session is not None:
                        self._session.request_fir(None)
                        self._session.ask_until_full()
                        self._kf_req_fir_t = now
                except Exception:
                    pass
                # Also replay the cached keyframe. The browser just reset its
                # decoder (nextSeq=-1) so it accepts this even though the seq is
                # older than what it had seen — letting it repaint immediately
                # instead of waiting on the FIR, which an IDLE host won't answer.
                # On an active host the fresh IDR follows and supersedes it.
                # HPG fork: not when the page asks for a fresh one; there the
                # stored picture is older than the one on the screen.
                for kf_env in ([] if msg.get("fresh") is True else
                               list(getattr(self, "_last_keyframe_env", {}).values())):
                    self._send_to(viewer, kf_env)     # only to who asked
            return
        if kind == "stats":
            # Track whether any viewer is actively listening to audio
            # so the audio thread can skip Opus encode otherwise.
            if msg.get("audio_ctx") == "running":
                self._audio_listener_last_t = time.monotonic()
            # The reliable "broken picture" signal is the CANVAS, not the frame
            # rate: a static/idle screen reads 0 fps but its last frame is real
            # and on-screen (high pixel variance, low grey). Only a genuinely
            # corrupt/concealed picture goes flat or grey. So classify by pixels
            # FIRST, and treat 0 fps with a healthy canvas as NO_FRAMES — purely
            # informational, not a freeze to storm IDRs at.
            verdict = "ok"
            if msg.get("decoder_errored"):
                verdict = "DECODER_ERROR"
            elif msg.get("decode_stalled"):
                # HPG fork: frames go into the browser's decoder and none comes
                # out. The canvas still looks fine, but it is an old picture.
                verdict = "DECODE_STALLED"
            elif msg.get("pixel_std", 0) < 5 and msg.get("decode_fps", 0) < 1:
                # FLAT canvas (low variance) AND frames stopped = a real freeze.
                # A flat canvas WITH frames still flowing is dark/low-contrast
                # CONTENT decoding fine — FIR-ing that every few seconds was the
                # stutter, so require frames to have stalled. (Concealment is
                # caught by MOSTLY_GREY below, not here — it's mid-gray, not flat.)
                verdict = "FROZEN/GREY"
            elif msg.get("gray_frac", 0) > 0.5:
                # >50% mid-gray-128 + desaturated = decoder concealment fill from
                # a broken reference chain — NOT dark content (near-black, not
                # mid-gray). Recover regardless of fps: WebCodecs can emit
                # concealed gray frames at full rate WITHOUT raising an error, so
                # this is the only signal for a frames-flowing gray corruption.
                verdict = "MOSTLY_GREY"
            elif msg.get("decode_fps", 0) < 1:
                verdict = "NO_FRAMES"
            elif msg.get("decoder_queue", 0) > 10:
                verdict = "DECODE_LAG"
            # The browser's own decoder is the authoritative picture. When it's
            # actively decoding a GOOD frame ("ok"), tell the session so it
            # suppresses the session-side libav gate's false-positive FIRs (the
            # "recovering via FIR" spam on a healthy stream). Keyed STRICTLY on
            # "ok" — never on gray/frozen, which may be a silent d3d11va wedge
            # that genuinely needs the gate's FIR to recover.
            # HPG fork: a STILL picture (NO_FRAMES: healthy canvas, 0 fps) and
            # a browser that is merely behind (DECODE_LAG) are healthy too.
            # Upstream only counted "ok", so on any static screen (a login
            # window) the gate's false-positive "gray-out" FIRs ran unchecked:
            # a ~250 KB keyframe about every second, which on a slow path
            # filled the line by itself and the viewer could never catch up.
            if verdict in ("ok", "NO_FRAMES", "DECODE_LAG") \
                    and self._session is not None:
                self._session.note_browser_healthy()
            # Throttle the routine "ok" heartbeat to once per 30s — a per-second
            # stats line is log spam. Anything NOT "ok" (a real problem) logs
            # immediately so issues stay visible.
            now = time.monotonic()
            if verdict == "ok" and (now - getattr(self, "_last_stats_log_t", 0.0)) < 30.0:
                pass
            else:
                self._last_stats_log_t = now
                log.info(
                    "browser[%s]: decode=%.1f fps streams=%.1f/s %.1f Mbit/s "
                    "queue=%d canvas=%dx%d pixel(mean=%.1f std=%.1f gray=%.0f%%) "
                    "audio[%s/ctx=%s pkts=%d frames=%d derr=%d serr=%d] "
                    "total=%.1f MB raw_dy=%s verr=%d",
                    verdict,
                    msg.get("decode_fps", 0), msg.get("stream_fps", 0),
                    msg.get("mbps", 0), msg.get("decoder_queue", 0),
                    msg.get("canvas_w", 0), msg.get("canvas_h", 0),
                    msg.get("pixel_mean", 0), msg.get("pixel_std", 0),
                    msg.get("gray_frac", 0) * 100,
                    msg.get("audio_state", "?"),
                    msg.get("audio_ctx", "?"),
                    msg.get("audio_packets", 0),
                    msg.get("audio_frames", 0),
                    msg.get("audio_decode_err", 0),
                    msg.get("audio_submit_err", 0),
                    msg.get("total_mb", 0),
                    # HPG fork: largest Y gap (Mac px) between Chrome's raw and
                    # frame-aligned pointer positions in the last second.
                    _int_or_dash(msg.get("raw_dy")),
                    # HPG fork: video decode errors so far (a number only, so
                    # the gateway launcher's log filter keeps it).
                    _int_or_zero(msg.get("video_decode_err")),
                )
            # HPG fork: once per new error; the page repeats its last one
            # every second for as long as it is open.
            err = msg.get("decoder_error")
            if err and viewer is not None:
                n_err = _int_or_zero(msg.get("video_decode_err"))
                if n_err != viewer.decode_err_logged:
                    viewer.decode_err_logged = n_err
                    log.warning("browser decoder error: %s", err)
            # FIR-storm ONLY when the canvas is actually broken (flat/grey = lost
            # references) — not on 0 fps alone. A healthy static frame reads 0 fps
            # and is perfectly fine; storming IDRs there is futile and noisy.
            # Partial-tile concealment that leaves whole-tile std looking healthy
            # is caught by the grey-fraction check. Rate-limited to ≥3 s.
            now = time.monotonic()
            # A gray/frozen CANVAS and gray/frozen CONTENT are identical pixels,
            # so the pixel verdict alone can never be trusted to FIR — a gray
            # desktop would loop forever. Concealment gray only happens for a
            # REASON: a broken reference chain, which comes from packet loss, or a
            # real browser decode error. So require a reliable signal — the
            # source->iss loss counter grew recently, or the browser flagged a
            # decode error — before treating the verdict as recoverable. On a
            # clean stream (no loss, no error) gray is just content: never FIR.
            cur_loss = getattr(self._session, "_lost_pkts", 0) if self._session else 0
            if cur_loss > getattr(self, "_last_seen_loss", cur_loss):
                self._last_browser_loss_t = now
            self._last_seen_loss = cur_loss
            recent_loss = (now - getattr(self, "_last_browser_loss_t", 0.0)) < 5.0
            reliable = recent_loss or bool(msg.get("decoder_errored"))
            stuck = reliable and verdict in ("MOSTLY_GREY", "FROZEN/GREY")
            if stuck:
                self._stuck_streak = getattr(self, "_stuck_streak", 0) + 1
            else:
                self._stuck_streak = 0
            # The FIR-storm is needed at startup too: a viewer that connects after
            # the burst missed its IDR and needs a fresh one to begin decoding. It
            # just must be rate-limited to >=3s. The bug: the timestamp was only
            # stamped on request_fir() SUCCESS, which raises before the stream is
            # up, so the limit never engaged and it re-fired every tick (11 IDRs in
            # 12s). Stamp it BEFORE the request so >=3s holds regardless.
            last_fir_t = getattr(self, "_last_browser_fir_t", 0.0)
            if (
                self._session is not None
                and self._stuck_streak >= 2
                and (now - last_fir_t) >= 3.0
            ):
                self._last_browser_fir_t = now
                log.warning(
                    "browser reports %s for %ds with recent packet loss — "
                    "forcing IDR on all tiles", verdict, self._stuck_streak,
                )
                try:
                    self._session.request_fir()
                except Exception as e:
                    log.debug("request_fir from browser-stuck path failed: %s", e)
            return
        if kind == "set_resolution":
            # Browser-side runtime resolution control: changes the
            # virtual-display geometry advertised to the host so Apple
            # encodes at a smaller size before the wire. width=height=0
            # = clear advertise (host's panel default).
            try:
                target_w = max(0, int(msg.get("width", 0)))
                target_h = max(0, int(msg.get("height", 0)))
            except Exception:
                return
            from ...proxy.session import AdvertiseDims
            if target_w == 0 or target_h == 0:
                new_advertise = None
            else:
                new_advertise = AdvertiseDims(
                    width=target_w, height=target_h, hidpi_scale=1,
                )
            # No-op if it matches what we're already running with —
            # avoids the page-load applyRes() triggering a useless
            # reconnect cycle.
            if self._config.advertise == new_advertise:
                return
            self._config.advertise = new_advertise
            log.info("viewer requested resolution → advertise=%s", new_advertise)
            # Schedule the hot-reconnect on the asyncio loop. Use a
            # one-shot guard so concurrent set_resolution events
            # collapse into a single restart cycle.
            self._restart_session("wt-session-resreconnect")
            return
        if kind == "clipboard_switch":
            self._switch_clipboard(bool(msg.get("on")))
            return
        if kind == "reconnect":
            self._reconnect_after_mac_lost(stuck=bool(msg.get("stuck")))
            return
        if self._session is None or self._held():
            return
        try:
            if kind == "mouse":
                self._session.input.pointer_event(
                    int(msg.get("buttons", 0)),
                    int(msg["x"]), int(msg["y"]),
                )
            elif kind == "scroll":
                self._session.input.scroll_event(
                    int(msg["x"]), int(msg["y"]),
                    int(msg.get("dx", 0)), int(msg.get("dy", 0)),
                )
            elif kind == "key":
                self._session.input.key_event(
                    bool(msg.get("down")), int(msg["keysym"]),
                )
            elif kind == "resize":
                self._handle_resize(int(msg["w"]), int(msg["h"]))
            elif kind == "clipboard":
                self._clipboard_to_mac(msg.get("text"))
        except Exception as e:
            # HPG fork: the first one is a warning, input is being lost.
            first = not getattr(self, "_input_error_logged", False)
            self._input_error_logged = True
            (log.warning if first else log.debug)(
                # Kind and error type only: an error text can quote its input.
                "input not sent to the Mac (%s): %s", kind, type(e).__name__)

    # HPG fork: clipboard text between the Mac and the controlling viewer.
    # Lengths are logged, never the text.

    # The page's on/off button; starts on, and stays as set when the page is
    # loaded again or the Mac is connected again.
    _clipboard_on = True

    def _switch_clipboard(self, on: bool) -> None:
        """The page's "Copy & paste" button. Off: no text either way, and the
        Mac's isn't fetched, so nothing copied meanwhile comes over later."""
        if not self._clipboard or on == self._clipboard_on:
            return
        self._clipboard_on = on
        self._clip_to_viewer = self._clip_to_mac = None
        if self._session is not None:
            self._session.clipboard_paused = not on
        log.info("clipboard switched %s by the viewer", "on" if on else "off")

    def _clipboard_to_mac(self, text) -> None:
        if not self._clipboard or not self._clipboard_on or self._session is None:
            return
        if not isinstance(text, str) or not text:
            return
        if len(text) > _CLIPBOARD_MAX_CHARS:
            log.info("clipboard to Mac: %d chars, over the %d limit; not sent",
                     len(text), _CLIPBOARD_MAX_CHARS)
            return
        self._clip_to_mac = text
        self._session.input.cut_text(text)
        log.info("clipboard to Mac: %d chars", len(text))

    def _on_mac_clipboard(self, text: str) -> None:
        """Session TCP thread: text was copied on the Mac."""
        if not text or not self._clipboard_on or self._held():
            return
        # Our own paste coming back from the Mac is skipped once; any other
        # text ends that, so a later real copy of the same text still arrives.
        echo = text == getattr(self, "_clip_to_mac", None)
        self._clip_to_mac = None
        if echo:
            return
        if len(text) > _CLIPBOARD_MAX_CHARS:
            log.info("clipboard from Mac: %d chars, over the %d limit; not sent",
                     len(text), _CLIPBOARD_MAX_CHARS)
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self._clipboard_too_long)
            return
        loop = self._loop
        if loop is not None:
            loop.call_soon_threadsafe(self._queue_clipboard_to_viewer, text)

    def _clipboard_too_long(self) -> None:
        """HPG fork: say so, or the person pastes their old text here."""
        self._clip_to_viewer = None
        v = self._controller
        if v is not None and v in self.viewers and not v.read_only:
            v.send_control({"type": "clipboard_too_long"})

    def _queue_clipboard_to_viewer(self, text: str) -> None:
        # Coalesce: a Mac rewriting its clipboard in a loop sends the viewer
        # only the newest text, a few times a second at most.
        if not self._clipboard_on:
            return
        self._clip_to_viewer = text
        if getattr(self, "_clip_handle", None) is None:
            self._clip_handle = self._loop.call_later(0.3, self._flush_clipboard_to_viewer)

    def _flush_clipboard_to_viewer(self) -> None:
        self._clip_handle = None
        text, self._clip_to_viewer = getattr(self, "_clip_to_viewer", None), None
        if text:
            self._clipboard_to_viewer(text)

    def _clipboard_to_viewer(self, text: str) -> None:
        v = self._controller
        if v is None or v not in self.viewers or v.read_only:
            return
        v.send_control({"type": "clipboard", "text": text})
        log.info("clipboard from Mac: %d chars to viewer %d", len(text), v.session_id)

    _torn_down_t = -1e9             # HPG fork: when the last connection was closed

    def _restart_session(self, thread_name: str) -> None:
        """Tear the Mac session down and start a fresh one for the viewers
        still here, off the event loop. Concurrent requests collapse into one
        restart cycle."""
        if getattr(self, "_reconnect_pending", False):
            return
        self._reconnect_pending = True

        def _do_reconnect():
            try:
                self._teardown_session()
                # Wait briefly for teardown to settle before fresh start.
                # HPG fork: only what is left of it; after a stop the old
                # connection was closed long before the Reconnect click.
                left = self._torn_down_t + 0.5 - time.monotonic()
                if left > 0:
                    time.sleep(min(left, 0.5))
                with self._viewers_lock:
                    should_start = (
                        self._session is None
                        and not self._session_starting
                        and bool(self.viewers)
                    )
                    if should_start:
                        self._session_starting = True
                if should_start:
                    self._start_session_thread()
            finally:
                self._reconnect_pending = False
        threading.Thread(target=_do_reconnect, name=thread_name, daemon=True).start()

    def _on_mac_connection_lost(self) -> None:
        """HPG fork: the Mac closed the RFB connection while viewers watch.
        That happens when the Screen Sharing / Remote Management settings
        change, but also when the person at the Mac ends the sharing, and the
        bridge cannot tell which, so it does not log in again by itself: the
        viewers are told, and the controlling viewer can reconnect with one
        click (the same login). Nobody reconnecting for 10 minutes ends it.

        With --reconnect-after-logout (a sign-out also drops the connection)
        it tries by itself, but only into the sign-in window or the login
        account's own session: see _auto_try."""
        self._mac_lost = True
        threading.Thread(target=self._teardown_session,
                         name="wt-session-lost", daemon=True).start()
        msg = {"type": "mac_lost"}
        auto = getattr(self, "_auto_reconnect", False) and self._has_controller()
        now = time.monotonic()
        if auto and not getattr(self, "_prompt_seen", False):
            # "Nobody is signed in" is only the Mac staying silent. That counts
            # when this Mac did ask its question at the start of the connection
            # just lost; a macOS that no longer asks looks the same.
            log.info("automatic reconnect: not trying, the Mac had not asked its "
                     "session question on this connection")
            auto = False
        if auto and now - getattr(self, "_auto_back_t", -1e9) < _AUTO_RECONNECT_QUIET_S:
            # The login account's own session gives no prompt, so a second
            # drop this soon may be the sharing ended by hand: ask instead.
            log.warning("automatic reconnect: not trying, the Mac closed the "
                        "connection again within %d s of an automatic return",
                        _AUTO_RECONNECT_QUIET_S)
            auto = False
        if auto:
            tries = len(_AUTO_RECONNECT_AT_S)
            log.warning("the Mac closed the screen sharing connection; "
                        "connecting again by itself (%d tries)", tries)
            self._auto = {"try": 0, "lost_t": now, "handle": None,
                          "occupied": False, "manual": False}
            self._auto_schedule_next()
            msg = {"type": "mac_lost", "auto": True, "try": 1, "tries": tries}
        else:
            log.warning("the Mac closed the screen sharing connection; waiting "
                        "for the viewer to reconnect")
        for v in list(self.viewers):
            v.send_control(msg)
        loop = self._loop
        if loop is not None:
            self._mac_lost_handle = loop.call_later(_MAC_LOST_WAIT_S, self._mac_lost_expired)

    def _mac_lost_expired(self) -> None:
        if getattr(self, "_mac_lost", False):
            self.stop("the Mac closed the screen sharing connection", exit_code=1)

    def _clear_mac_lost(self) -> bool:
        """End the wait after a lost Mac connection (and its 10-minute
        expiry). True if there was one."""
        if not getattr(self, "_mac_lost", False):
            return False
        self._mac_lost = False
        handle = getattr(self, "_mac_lost_handle", None)
        if handle is not None:
            handle.cancel()
            self._mac_lost_handle = None
        return True

    def _mac_back(self) -> None:
        """On the loop: a new Mac session is up while the bridge was waiting
        after a lost connection; every viewer's page drops its notice."""
        if getattr(self, "_sign_in_stop", False):
            return
        self._mac_lost_reconnecting = False
        if getattr(self, "_auto", None) is not None:
            log.info("automatic reconnect: the Mac is back (try %d)", self._auto["try"])
            self._auto_back_t = time.monotonic()
            self._auto_cancel()
        if self._clear_mac_lost():
            log.info("Mac session is back; the reconnect wait is over")
        for v in list(self.viewers):
            v.send_control({"type": "mac_back"})

    def _reconnect_after_mac_lost(self, stuck: bool = False) -> None:
        if not self._clear_mac_lost():
            if stuck and self._session is not None:
                # The page got no full picture for 10 s. An ordinary restart:
                # it shows only the person shown before.
                log.info("viewer asked to reconnect: the picture is stuck")
                self._mac_lost_reconnecting = True
                self._restart_session("wt-session-stuck")
            return
        log.info("viewer asked to reconnect to the Mac")
        # The other viewers' pages are told by _mac_back once it is up.
        self._mac_lost_reconnecting = True
        self._sign_in_stop = False
        self._shown_user = None           # asked for by hand: share what is there
        a = getattr(self, "_auto", None)
        if a is not None and a["handle"] is None:
            # An automatic try is running: it either brings the Mac back, or
            # _auto_try_failed starts this ordinary reconnect after it.
            a["manual"] = True
            return
        self._auto_cancel()
        self._restart_session("wt-session-macreconnect")

    # -- HPG fork: somebody signs in, or the Mac is switched to another user

    def _held(self) -> bool:
        return getattr(self._session, "sign_in_held", False) is True

    def _sign_in_seen(self, why: str) -> None:
        """Any thread."""
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._on_sign_in, why)

    def _on_sign_in(self, why: str) -> None:
        """On the loop. The person who signed in never agreed to be watched,
        and macOS shows them no sign of it until the viewer uses the mouse. So
        the connection ends, whoever it was (the Mac does not say when it is
        the login account), and only the Reconnect click brings it back."""
        if self._sign_in_stop or (self._stop_event is not None
                                  and self._stop_event.is_set()):
            return
        self._sign_in_stop = True
        self._auto_cancel()
        waiting = getattr(self, "_mac_lost", False)
        self._mac_lost = True
        log.warning("sign-in at the Mac: picture stopped (%s); waiting for the "
                    "viewer to reconnect", why)
        self._last_keyframe_env, self._last_config_env = {}, None
        threading.Thread(target=self._teardown_session,
                         name="wt-session-signin", daemon=True).start()
        self._sign_in_msg = {"type": "mac_lost", "signed_in": True}
        if why in SIGN_IN_OR_OUT:
            self._sign_in_msg["or_out"] = True
        elif why == MAC_WAS_SILENT:
            self._sign_in_msg["silent"] = True
        for v in list(self.viewers):
            v.send_control(self._sign_in_msg)
        if not waiting and self._loop is not None:
            self._mac_lost_handle = self._loop.call_later(
                _MAC_LOST_WAIT_S, self._mac_lost_expired)

    # -- HPG fork: automatic return after a sign-out (--reconnect-after-logout)

    def _has_controller(self) -> bool:
        v = getattr(self, "_controller", None)
        return v is not None and v in self.viewers and not v.read_only

    def _auto_cancel(self) -> None:
        a, self._auto = getattr(self, "_auto", None), None
        if a is not None and a["handle"] is not None:
            a["handle"].cancel()

    def _auto_schedule_next(self) -> None:
        """On the loop: the next try at its time after the loss (at once if
        that has passed while the last try ran), or give up."""
        a = self._auto
        done = a["try"]
        if done >= len(_AUTO_RECONNECT_AT_S):
            self._auto_give_up()
            return
        delay = max(0.0, a["lost_t"] + _AUTO_RECONNECT_AT_S[done] - time.monotonic())
        a["handle"] = self._loop.call_later(delay, self._auto_try)

    def _auto_try(self) -> None:
        """On the loop: one try, with the same login. If somebody is signed
        in at the Mac, it offers a session choice; the try leaves it
        unanswered and shares nothing (SessionOccupied)."""
        a = self._auto
        if a is None:
            return
        a["handle"] = None
        if (not getattr(self, "_mac_lost", False) or self._stop_event is None
                or self._stop_event.is_set()):
            self._auto = None
            return
        if not self._has_controller():
            log.info("automatic reconnect: stopped, no controlling viewer")
            self._auto = None
            for v in list(self.viewers):
                v.send_control({"type": "mac_lost"})
            return
        with self._viewers_lock:
            busy = self._session is not None or self._session_starting
            if not busy:
                self._session_starting = True
        if busy:                  # the old session is still being torn down
            a["handle"] = self._loop.call_later(1.0, self._auto_try)
            return
        a["try"] += 1
        tries = len(_AUTO_RECONNECT_AT_S)
        log.info("automatic reconnect: try %d of %d", a["try"], tries)
        for v in list(self.viewers):
            v.send_control({"type": "mac_lost", "auto": True,
                            "try": a["try"], "tries": tries})
        threading.Thread(target=self._start_session_thread, kwargs={"auto": True},
                         name="wt-session-auto", daemon=True).start()

    def _auto_try_failed(self, occupied: bool, err: str) -> None:
        a = self._auto
        if a is None:
            return
        if a["manual"]:
            self._auto = None
            self._restart_session("wt-session-macreconnect")
            return
        if not getattr(self, "_mac_lost", False):
            self._auto = None
            return
        a["occupied"] = occupied
        if occupied:
            log.info("automatic reconnect: try %d: somebody is signed in at "
                     "the Mac; not sharing", a["try"])
        else:
            log.warning("automatic reconnect: try %d failed: %s", a["try"], err)
        self._auto_schedule_next()

    def _auto_give_up(self) -> None:
        a, self._auto = self._auto, None
        log.warning("automatic reconnect: gave up after %d tries (%s)", a["try"],
                    "somebody is signed in at the Mac" if a["occupied"]
                    else "the Mac's screen did not come back")
        for v in list(self.viewers):
            v.send_control({"type": "mac_lost", "auto": True, "gave_up": True,
                            "occupied": a["occupied"]})

    def _display_scale(self) -> float:
        """Numeric display scale from --hidpi: auto/on → 2×, off → 1×, or a
        custom float like 2.5. The browser advertises its window at
        logical = physical/scale so the host draws the UI at `scale` while the
        backing stays = the window's physical pixels (WYSIWYG bandwidth)."""
        h = str(getattr(self._config, "hidpi", "auto") or "auto").strip().lower()
        if h == "off":
            return 1.0
        if h in ("on", "auto"):
            return 2.0
        try:
            return min(4.0, max(1.0, float(h)))
        except ValueError:
            return 2.0

    def _handle_resize(self, w: int, h: int) -> None:
        """The browser reported a new viewport size — re-advertise the host
        display to match, so the stream is encoded at the window's resolution
        instead of the host's full canvas (dynamic-resolution parity with the
        desktop frontend; this is what makes the connect form's "Auto" actually
        track the browser window). Clamp to sane bounds and de-dup: the client
        debounces so it only sends the settled size once per resize gesture, so
        no server-side throttle is needed beyond ignoring an unchanged size."""
        if not self._config.dynamic_resolution:
            return  # fixed --advertise: respect the user's explicit resolution
        w = max(MIN_DISPLAY_W, min(3840, w & ~1))
        h = max(MIN_DISPLAY_H, min(2160, h & ~1))
        if (w, h) == getattr(self, "_last_resize_wh", None):
            return
        self._last_resize_wh = (w, h)
        if self._session is not None:
            try:
                # The host makes the backing canvas w*scale; the browser already
                # reported w = physical/scale (see index.html), so backing =
                # the window's physical pixels (crisp 1:1). `scale` is the user's
                # Display-scale (--hidpi); it sets the host UI size, and both ends
                # MUST use the same value or the UI size / bandwidth are wrong.
                self._session.send_dynamic_resolution(
                    w, h, hidpi_scale=self._display_scale())
                log.info("browser resize → re-advertising host display %dx%d", w, h)
            except Exception as e:
                log.debug("send_dynamic_resolution failed: %s", e)


# ── wire envelope ────────────────────────────────────────────────────

# Per-stream wire payload: 9-byte header + payload.
# Video/audio envelope wire format:
#   byte 0:    type (0=video delta, 1=video keyframe, 2=audio opus, 3=config)
#   byte 1:    tile_id (video only; 0 for audio/config)
#   bytes 2-9: presentation timestamp (microseconds, big-endian u64)
#   bytes 10+: payload (Annex-B H.264 AU / Opus packet / JSON config)
# Pass-through: the payload is Apple's H.264 access unit verbatim (no re-encode);
# SPS/PPS are prepended to keyframe AUs so the browser feeds plain Annex-B.
# Envelope: [tag(1)][tile_id(1)][seq(4,BE)][ts(8,BE)][payload]. The per-frame
# QUIC streams have NO cross-stream ordering guarantee, so the browser reorders
# video by `seq` (the order the AUs were forwarded = the native decode order)
# before feeding its single shared decoder — out-of-order feeding makes Apple's
# tiled stream conceal/drift ("fleas").
_HEADER_LEN = 14
_TYPE_VIDEO_DELTA = 0
_TYPE_VIDEO_KEY = 1
_TYPE_AUDIO_OPUS = 2
_TYPE_CONFIG = 3
_TYPE_CURSOR = 4


def _frame_envelope(au_bytes: bytes, is_key: bool, ts_us: int, tile_id: int,
                    seq: int) -> bytes:
    t = _TYPE_VIDEO_KEY if is_key else _TYPE_VIDEO_DELTA
    return (bytes([t, tile_id & 0xFF]) + (seq & 0xFFFFFFFF).to_bytes(4, "big")
            + ts_us.to_bytes(8, "big") + au_bytes)


def _audio_envelope(opus_bytes: bytes, ts_us: int) -> bytes:
    return (bytes([_TYPE_AUDIO_OPUS, 0]) + (0).to_bytes(4, "big")
            + ts_us.to_bytes(8, "big") + opus_bytes)


def _config_envelope(config_json: bytes) -> bytes:
    return (bytes([_TYPE_CONFIG, 0]) + (0).to_bytes(4, "big")
            + (0).to_bytes(8, "big") + config_json)


def _cursor_envelope(width: int, height: int, hx: int, hy: int, rgba: bytes) -> bytes:
    # 14-byte common header (type, then unused) + cursor metadata + RGBA8888.
    # The cursor is NOT baked into the framebuffer (RFB enc 1104); the browser
    # paints it as the canvas CSS cursor, positioned by the local pointer.
    return (bytes([_TYPE_CURSOR, 0]) + (0).to_bytes(4, "big") + (0).to_bytes(8, "big")
            + width.to_bytes(2, "big") + height.to_bytes(2, "big")
            + hx.to_bytes(2, "big") + hy.to_bytes(2, "big") + rgba)


# ── module entry ─────────────────────────────────────────────────────

def run(config: SessionConfig, *, port: int = 4433,
        trust_cert_for_safari: bool = False, **bridge_opts: object) -> int:
    """`bridge_opts` (HPG fork): bind, admission, events, serve_page,
    view_only, linger_s, idle_timeout_s, exit_after_session, source_url."""
    return WebTransportBridge(
        config, port=port, trust_cert_for_safari=trust_cert_for_safari,
        **bridge_opts,
    ).run()


__all__ = ["WebTransportBridge", "run"]
