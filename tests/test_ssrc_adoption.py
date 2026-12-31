"""Decoder lifecycle rules for fresh RTP SSRC generations."""
from __future__ import annotations

import collections
import time
import types

from isharescreen.proxy.session import (
    Session,
    _DYNAMIC_SSRC_PACKET_THRESHOLD,
    _SSRC_ADOPT_STALL_S,
    _START_ADOPT_WINDOW_S,
)


class _Decoder:
    def __init__(self) -> None:
        self.restart_calls = 0

    def restart(self) -> None:
        self.restart_calls += 1


def _session(codec: str) -> Session:
    now = time.monotonic()
    session = Session.__new__(Session)
    session._video_codec = codec
    session._ssrc_to_tile = {0x1000: 0}
    session._ssrc_blacklist = set()
    session._video_decryptor = types.SimpleNamespace(
        ssrc_counts=collections.Counter({
            0x1000: 100,
            0x2000: _DYNAMIC_SSRC_PACKET_THRESHOLD,
        }),
    )
    session._last_publish_t = now - _SSRC_ADOPT_STALL_S - 0.1
    session._last_ssrc_adopt_ts = 0.0
    session._last_decoder_restart_t = now - 1.0
    session._needs_param_harvest = False
    session._dpb_error_window = collections.deque([now])
    session._decoder = _Decoder()
    session._observed_tile_count = 1
    session.fir_calls = 0
    session.request_fir = lambda tile=None: setattr(
        session, "fir_calls", session.fir_calls + 1,
    )
    return session


def test_avc_fresh_ssrc_always_resets_dpb_inside_restart_guard(monkeypatch):
    monkeypatch.setenv("ISS_TILES_PER_FRAME", "1")
    session = _session("avc")

    session._note_unknown_ssrc(0x2000)

    assert session._ssrc_to_tile == {0x2000: 0}
    assert session._decoder.restart_calls == 1
    assert session.fir_calls == 1


def test_hevc_fresh_ssrc_keeps_rapid_restart_guard(monkeypatch):
    monkeypatch.setenv("ISS_TILES_PER_FRAME", "1")
    session = _session("hevc")

    session._note_unknown_ssrc(0x2000)

    assert session._ssrc_to_tile == {0x2000: 0}
    assert session._decoder.restart_calls == 0
    assert session.fir_calls == 1


# ── HPG fork: the short wait at the start of a connection ────────────

def _starting(codec="avc", publish_age=0.1):
    """Just connected: the burst's source 0x1000 is in use, 0x2000 arrives."""
    session = _session(codec)
    t0 = time.monotonic()
    session._last_publish_t = t0 - publish_age      # the burst's own picture
    session._group_pkt_t = t0
    session._start_adopt_until = t0 + _START_ADOPT_WINDOW_S
    return session, t0


def test_at_the_start_the_second_source_is_taken_after_a_short_silence(monkeypatch):
    monkeypatch.setenv("ISS_TILES_PER_FRAME", "1")
    session, t0 = _starting()
    session._note_unknown_ssrc(0x2000, t0 + 0.2)
    assert session._ssrc_to_tile == {0x1000: 0} and session.fir_calls == 0
    session._note_unknown_ssrc(0x2000, t0 + 0.31)
    assert session._ssrc_to_tile == {0x2000: 0}
    assert session._decoder.restart_calls == 1 and session.fir_calls == 1


def test_a_first_source_that_still_sends_is_kept(monkeypatch):
    monkeypatch.setenv("ISS_TILES_PER_FRAME", "1")
    session, t0 = _starting()
    for i in range(1, 40):
        session._group_pkt_t = t0 + i * 0.1
        session._note_unknown_ssrc(0x2000, t0 + i * 0.1 + 0.05)
    assert session._ssrc_to_tile == {0x1000: 0}


def test_a_new_source_in_the_middle_of_a_session_waits_as_before(monkeypatch):
    monkeypatch.setenv("ISS_TILES_PER_FRAME", "1")
    session, t0 = _starting()
    session._note_unknown_ssrc(0x2000, t0 + _START_ADOPT_WINDOW_S + 1)
    assert session._ssrc_to_tile == {0x1000: 0}     # a picture 0.1 s ago
    session._last_publish_t = time.monotonic() - _SSRC_ADOPT_STALL_S - 0.1
    session._note_unknown_ssrc(0x2000, t0 + _START_ADOPT_WINDOW_S + 1)
    assert session._ssrc_to_tile == {0x2000: 0}


def test_the_short_wait_is_used_once(monkeypatch):
    monkeypatch.setenv("ISS_TILES_PER_FRAME", "1")
    session, t0 = _starting()
    session._note_unknown_ssrc(0x2000, t0 + 0.4)
    session._video_decryptor.ssrc_counts[0x3000] = _DYNAMIC_SSRC_PACKET_THRESHOLD
    session._note_unknown_ssrc(0x3000, t0 + 1.5)    # still in the first seconds
    assert session._ssrc_to_tile == {0x2000: 0}
