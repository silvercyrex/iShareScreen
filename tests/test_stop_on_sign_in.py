"""HPG fork: --stop-on-sign-in. When somebody signs in at the Mac while the
viewer is at its sign-in window, nothing more is shown until the viewer's
Reconnect click, whoever signed in. Two independent signs, and a silent Mac is
never asked for its picture again."""
from __future__ import annotations

import struct
import threading
from types import SimpleNamespace

import pytest

from isharescreen.frontend.wt import server
from isharescreen.frontend.wt.server import WebTransportBridge
from isharescreen.proxy import session as session_mod
from isharescreen.proxy.protocol.negotiation import SessionOccupied, is_sign_in_msg
from isharescreen.proxy.session import Session, SessionConfig

from test_auto_reconnect import _last, _StopEvent, _Viewer, bridge  # noqa: F401

SIGN_IN = bytes.fromhex("1400000400010011")
TYPING = bytes.fromhex("140000040001000b")


# ── the session: noticing it ─────────────────────────────────────────

@pytest.fixture
def mac(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(session_mod.time, "monotonic", lambda: now[0])
    s = Session(SessionConfig(host="m", username="u", password="p", stop_on_sign_in=True))
    sent = []
    s._negotiation = SimpleNamespace(
        prompt_seen=False, prompt_user="", keys=None, sock=None,
        cipher=SimpleNamespace(encrypt_and_send=lambda sock, m: sent.append(m)))
    monkeypatch.setattr("isharescreen.proxy.protocol.negotiation.build_0x1c",
                        lambda *a, **k: b"offer")
    s._video_offer = s._audio_offer = b"x"
    s._sign_in_armed = True
    s._setup_done_t = now[0] - 60
    s._last_video_pkt_t = s._last_host_rtcp_t = s._last_tcp_rx_t = now[0]
    why = []
    s.set_sign_in_callback(why.append)
    return SimpleNamespace(s=s, now=now, sent=sent, why=why)


def _tick(mac, secs, media=False, control=False):
    for _ in range(int(secs * 2)):
        mac.now[0] += 0.5
        if media:
            mac.s._last_host_rtcp_t = mac.now[0]
        if control:
            mac.s._last_tcp_rx_t = mac.now[0]
        mac.s._check_sign_in_silence()


def test_the_message():
    assert is_sign_in_msg(SIGN_IN)
    assert not is_sign_in_msg(TYPING) and not is_sign_in_msg(b"\x14") and not is_sign_in_msg(b"")
    assert struct.unpack(">H", SIGN_IN[6:8])[0] == 17


def test_the_macs_message_stops_it_at_once(mac):
    mac.s._handle_tcp_msg(TYPING)
    assert not mac.s.sign_in_held
    mac.s._handle_tcp_msg(SIGN_IN)
    mac.s._handle_tcp_msg(SIGN_IN)
    assert mac.s.sign_in_held and mac.why == ["the Mac said so"]


def test_without_the_message_the_stopped_video_does_it(mac):
    _tick(mac, 6, control=True)
    assert mac.s.sign_in_held and mac.why == ["the video stopped"]


def test_a_still_screen_is_no_sign_in(mac):
    _tick(mac, 120, media=True, control=True)      # no pictures, but reports
    assert not mac.s.sign_in_held


def test_a_network_pause_is_no_sign_in_but_asks_for_nothing(mac):
    _tick(mac, 30)                                 # everything silent
    assert not mac.s.sign_in_held
    mac.s._last_tcp_rx_t = mac.now[0]              # control first, media 0.5 s later
    mac.s._check_sign_in_silence()
    _tick(mac, 2, media=True, control=True)
    assert not mac.s.sign_in_held


def test_a_silent_mac_is_never_asked_for_its_picture(mac):
    mac.now[0] += 1.0
    mac.s._schedule_post_layout_arm()              # a resize with the media alive
    assert mac.sent == [b"offer"] and not mac.s.sign_in_held
    mac.now[0] += 1.0
    mac.s._schedule_post_layout_arm()
    assert mac.sent == [b"offer"] and mac.s.sign_in_held


def test_a_user_switch_shows_nothing_of_the_new_screen(mac):
    mac.s._setup_done_t = 0.0
    mac.s._on_media_stream_reinit()                # setup may bring several
    mac.s._setup_done_t = mac.now[0]
    mac.s._on_media_stream_reinit()
    assert not mac.s.sign_in_held and mac.sent == []
    mac.now[0] += 60
    mac.s._on_media_stream_reinit()
    assert mac.sent == [] and mac.why == ["the Mac restarted its video"]


def test_setup_of_a_joined_session_still_gets_its_offer(mac):
    mac.s._negotiation.prompt_seen = True
    mac.s._setup_done_t = 0.0
    mac.s._on_media_stream_reinit()
    mac.s._setup_done_t = mac.now[0]
    mac.s._on_media_stream_reinit()
    assert mac.sent[-1] == b"offer" and not mac.s.sign_in_held


def test_not_armed_changes_nothing(mac):
    mac.s._sign_in_armed = False
    mac.s._sign_in_suspected("x")
    _tick(mac, 30, control=True)
    mac.s._schedule_post_layout_arm()
    assert not mac.s.sign_in_held and mac.sent == [b"offer"]


# ── the bridge: nothing more is shown ────────────────────────────────

class _Mac:
    """Stand-in session; `occupied`/`held` choose what the Mac does."""
    made: list = []
    occupied = held = False
    user = ""

    def __init__(self, cfg):
        self.cfg, self.closed, self.cb = cfg, False, None
        _Mac.made.append(self)

    def connect(self):
        if self.cfg.refuse_occupied and _Mac.occupied and self.cfg.expect_user != _Mac.user:
            raise SessionOccupied("somebody is signed in at the Mac's screen")
        self.prompt_seen = _Mac.occupied
        self.shown_user = _Mac.user if _Mac.occupied else ""
        self.sign_in_held = _Mac.held

    def set_sign_in_callback(self, cb):
        self.cb = cb

    def close(self):
        self.closed = True

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *a, **k: None


@pytest.fixture
def b(bridge, monkeypatch):                        # noqa: F811
    _Mac.made, _Mac.occupied, _Mac.held, _Mac.user = [], False, False, "Ann"
    monkeypatch.setattr(server, "Session", _Mac)
    monkeypatch.setattr(server, "OpusEncoder", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(bridge, "_gate_pump_loop", lambda: None)

    def teardown():
        bridge.calls.append("teardown")
        if bridge._session is not None:
            bridge._session.close()
        bridge._session = None
        bridge._session_starting = False
    monkeypatch.setattr(bridge, "_teardown_session", teardown)
    bridge._auto_reconnect = False
    bridge._stop_on_sign_in = True
    bridge._sign_in_stop = bridge._prompt_seen = False
    bridge._shown_user = None
    bridge._clipboard = False
    bridge._events = SimpleNamespace(emit=lambda *a, **k: None)
    bridge._start_session_thread()
    return bridge


NOTICE = {"type": "mac_lost", "signed_in": True}
IN_OR_OUT = dict(NOTICE, or_out=True)


def test_every_viewer_is_stopped(b):
    b.viewers.append(_Viewer(read_only=True))
    first = b._session
    first.sign_in_held = True
    first.cb("the Mac said so")
    assert first.closed and b._session is None
    assert all(v.controls[-1] == IN_OR_OUT for v in b.viewers)
    assert len(_Mac.made) == 1                     # nothing connects by itself


@pytest.mark.parametrize("why, or_out", [
    ("the Mac said so", True), ("the Mac said so while connecting", True),
    ("while connecting", False), ("found at a restart", False),
    ("the video stopped", True), ("the Mac restarted its video", True),
    ("no certain answer who is signed in", True), ("signed out while connecting", True)])
def test_the_page_only_names_a_sign_in_that_is_certain(b, why, or_out):
    want = IN_OR_OUT if or_out else NOTICE
    b._on_sign_in(why)
    assert _last(b) == want
    b.viewers.append(_Viewer())                    # a page that comes later
    b._start_session_thread()
    assert b.viewers[-1].controls[-1] == want


def test_the_reason_found_while_connecting_reaches_the_page(b, monkeypatch):
    b._teardown_session()
    _Mac.held = True
    monkeypatch.setattr(_Mac, "sign_in_why", "signed out while connecting", raising=False)
    b._start_session_thread()
    assert _last(b) == IN_OR_OUT


def test_nothing_leaves_a_held_session(b, monkeypatch):
    sent = []
    monkeypatch.setattr(b, "_broadcast_frame", lambda *a: sent.append(a))
    b._session.sign_in_held = True
    b._on_video_au(0, 0, b"\x00\x00\x00\x01\x65abc")
    b._on_cursor(SimpleNamespace(rgba=b"x", width=1, height=1, hotspot_x=0, hotspot_y=0))
    assert sent == []


def test_only_the_click_brings_it_back(b):
    b._on_sign_in("test")
    b.viewers.append(_Viewer())                    # any other way in ends here
    b._start_session_thread()
    assert len(_Mac.made) == 1 and b.viewers[-1].controls[-1] == NOTICE
    b._reconnect_after_mac_lost()
    assert ("restart", "wt-session-macreconnect") in b.calls
    _Mac.occupied = True                           # somebody else, by hand: shared
    b._start_session_thread()
    assert len(_Mac.made) == 2 and not _Mac.made[1].cfg.refuse_occupied
    assert b._session is not None and _last(b) == {"type": "mac_back"}


def test_a_restart_at_the_sign_in_window_does_not_join_somebody(b):
    b._teardown_session()                          # a new resolution, say
    _Mac.occupied = True
    b._start_session_thread()
    assert _Mac.made[1].cfg.refuse_occupied and b._session is None
    assert _last(b) == NOTICE and b._sign_in_stop


def test_a_sign_in_while_connecting(b):
    b._teardown_session()
    _Mac.held = True
    b._start_session_thread()
    assert b._session is None and _Mac.made[1].closed and _last(b) == NOTICE


def _join(b):
    """The viewer chose to see Ann."""
    b._teardown_session()
    b._shown_user = None
    _Mac.occupied = True
    b._start_session_thread()
    assert b._session is not None and b._prompt_seen and b._shown_user == "Ann"


def test_a_restart_may_show_the_same_person_again(b):
    _join(b)
    b._teardown_session()
    b._start_session_thread()
    assert b._session is not None and not b._sign_in_stop


def test_a_restart_does_not_show_the_next_person(b):
    _join(b)
    b._teardown_session()
    _Mac.user = "Bob"
    b._start_session_thread()
    assert b._session is None and _last(b) == NOTICE


def test_a_viewer_that_joined_is_stopped_at_a_user_switch(b):
    _join(b)
    s = b._session
    s.sign_in_held = True
    s.cb("the Mac said so")
    assert s.closed and b._session is None and _last(b) == IN_OR_OUT


def test_ends_after_ten_minutes_like_any_lost_mac(b):
    b._on_sign_in("test")
    assert [h.fn.__name__ for _t, h in b._loop.later] == ["_mac_lost_expired"]


# ── options, and the limit of the automatic return ───────────────────

@pytest.mark.parametrize("opts,alt,want", [
    ({}, False, False), ({"stop_on_sign_in": True}, False, True),
    ({"reconnect_after_logout": True}, False, True), ({"stop_on_sign_in": True}, True, False)])
def test_when_it_is_on(opts, alt, want):
    cfg = SessionConfig(host="m", username="u", password="p", alt_session=alt)
    assert WebTransportBridge(cfg, **opts)._stop_on_sign_in is want


def test_no_automatic_return_unless_this_mac_asked_its_question(bridge):  # noqa: F811
    bridge._prompt_seen = False
    bridge._on_mac_connection_lost()
    assert _last(bridge) == {"type": "mac_lost"} and not bridge._loop.live()


# ── the seconds while connecting ─────────────────────────────────────

@pytest.mark.parametrize("first,second,held", [
    ("", "", False), ("Ann", "Ann", False),
    ("", "Ann", True), ("Ann", "", True), ("Ann", "Bob", True),
    ("", ConnectionError("closed"), True)])
def test_a_second_look_before_the_first_picture(mac, monkeypatch, first, second, held):
    def look(*a):
        if isinstance(second, Exception):
            raise second
        return second
    monkeypatch.setattr(session_mod, "look_who_is_signed_in", look)
    mac.s._dest_host = "m"

    def connected():
        mac.s._first_user = first
        mac.s._start_second_look()
    monkeypatch.setattr(mac.s, "_connect_internal", connected)
    mac.s._connected = False
    mac.s.connect()
    assert mac.s.sign_in_held is held
    # Only another name is certainly a sign-in.
    assert (mac.s.sign_in_why in session_mod.SIGN_IN_OR_OUT) is (held and second not in ("Ann", "Bob"))


def test_a_repeated_handshake_sticks_to_the_first_answer(mac, monkeypatch):
    """The lab case: nobody at first, then somebody signs in, and the media
    setup fails and is tried again."""
    asked = []

    class Stop(Exception):
        pass

    def negotiate(*a, refuse_occupied, expect_user, on_user, **k):
        asked.append((refuse_occupied, expect_user))
        on_user("")                                # the Mac's answer, then it breaks off
        raise Stop
    monkeypatch.setattr(session_mod, "connect_and_negotiate", negotiate)
    mac.s._dest_host = "m"
    name = next(n for n in dir(Session) if n.startswith("_") and callable(getattr(Session, n))
                and "connect_and_negotiate" in getattr(getattr(Session, n), "__code__", _E).co_names)
    args = [mac.s._config] if getattr(Session, name).__code__.co_argcount > 1 else []
    for _ in range(2):
        with pytest.raises(Stop):
            getattr(mac.s, name)(*args)
    assert asked == [(False, ""), (True, "")]
    assert mac.s.shown_user == ""                  # for the bridge's own next try


class _E:
    co_names = ()


def test_a_new_try_after_a_failed_one_does_not_join_somebody(b, monkeypatch):
    monkeypatch.setattr(server.threading, "Timer",
                        lambda *a: SimpleNamespace(start=lambda: None))
    b._teardown_session()
    b._shown_user = None
    ok = _Mac.connect

    def fails(self):
        self.shown_user = ""
        raise OSError("no video")
    _Mac.connect = fails
    try:
        b._session_attempts = -9
        b._start_session_thread()
    finally:
        _Mac.connect = ok
    _Mac.occupied = True
    b._start_session_thread()
    assert b._session is None and _last(b) == NOTICE
