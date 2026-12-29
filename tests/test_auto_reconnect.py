"""HPG fork: --reconnect-after-logout. When the Mac drops the connection (a
sign-out does), the bridge comes back by itself to its sign-in window, in up
to 3 tries, but never into somebody's signed-in session, never after a
refused login, and not twice within a minute (that may be somebody ending
the sharing by hand)."""
from __future__ import annotations

import socket
import threading

import pytest

from isharescreen.frontend.wt import server
from isharescreen.frontend.wt.server import WebTransportBridge
from isharescreen.proxy.protocol import negotiation
from isharescreen.proxy.protocol.auth import AuthError
from isharescreen.proxy.protocol.negotiation import SessionOccupied
from isharescreen.proxy.session import SessionConfig


class _Viewer:
    def __init__(self, read_only=False):
        self.controls = []
        self.read_only = read_only

    def send_control(self, obj):
        self.controls.append(obj)


class _Handle:
    def __init__(self, fn, args):
        self.fn, self.args, self.cancelled = fn, args, False

    def cancel(self):
        self.cancelled = True


class _Loop:
    """call_later keeps the timers; `run_next` fires the earliest live one."""

    def __init__(self, clock):
        self.clock = clock
        self.later = []

    def call_later(self, delay, fn, *args):
        h = _Handle(fn, args)
        self.later.append((self.clock[0] + delay, h))
        return h

    def call_soon_threadsafe(self, fn, *args):
        fn(*args)

    def live(self):
        return sorted((t, h) for t, h in self.later
                      if not h.cancelled and h.fn.__name__ != "_mac_lost_expired")

    def run_next(self):
        t, h = self.live()[0]
        self.later = [x for x in self.later if x[1] is not h]
        self.clock[0] = max(self.clock[0], t)
        h.fn(*h.args)


class _StopEvent:
    def __init__(self):
        self.flag = False

    def is_set(self):
        return self.flag


class _SyncThread:
    def __init__(self, target=None, kwargs=None, name="", daemon=None, args=()):
        self.target, self.kwargs, self.args = target, kwargs or {}, args

    def start(self):
        self.target(*self.args, **self.kwargs)


@pytest.fixture
def bridge(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(server.threading, "Thread", _SyncThread)
    b = WebTransportBridge.__new__(WebTransportBridge)
    b.clock = clock
    b.calls = []
    b.cfgs = []
    b.outcome = SessionOccupied("somebody is signed in at the Mac's screen")

    class FakeSession:
        def __init__(self, cfg):
            b.cfgs.append(cfg)

        def connect(self):
            raise b.outcome

    monkeypatch.setattr(server, "Session", FakeSession)
    monkeypatch.setattr(b, "_teardown_session", lambda: b.calls.append("teardown"))
    monkeypatch.setattr(b, "_restart_session", lambda name: b.calls.append(("restart", name)))
    monkeypatch.setattr(b, "stop", lambda reason, exit_code=0: b.calls.append(("stop", exit_code)))
    b._loop = _Loop(clock)
    b._viewers_lock = threading.Lock()
    b._session = None
    b._session_starting = False
    b._session_attempts = 0
    b._password_from_page = False
    b._stop_event = _StopEvent()
    b._config = SessionConfig(host="mac", username="it", password="pw")
    b._auto_reconnect = True
    b._prompt_seen = True
    b._auto = None
    b._auto_back_t = -1e9
    b._controller = _Viewer()
    b.viewers = [b._controller]
    return b


def _last(b):
    return b.viewers[0].controls[-1]


def _run_all(b):
    while b._loop.live():
        b._loop.run_next()


# rule 1: off by default, console sharing only
def test_off_unless_asked_for(bridge):
    bridge._auto_reconnect = False
    bridge._on_mac_connection_lost()
    assert _last(bridge) == {"type": "mac_lost"} and not bridge._loop.live()


def test_alt_session_keeps_the_button(monkeypatch):
    def flag(alt):
        cfg = SessionConfig(host="m", username="u", password="p", alt_session=alt)
        b = WebTransportBridge(cfg, reconnect_after_logout=True)
        return b._auto_reconnect
    assert flag(False) and not flag(True)


# rule 2: up to 3 tries, 3, 8 and 15 s after the loss, same login
def test_three_tries_at_their_times_with_the_same_login(bridge):
    bridge._on_mac_connection_lost()
    assert _last(bridge) == {"type": "mac_lost", "auto": True, "try": 1, "tries": 3}
    times = []
    while bridge._loop.live():
        bridge._loop.run_next()
        times.append(bridge.clock[0] - 1000.0)
    assert times == [3.0, 8.0, 15.0]
    assert len(bridge.cfgs) == 3
    for cfg in bridge.cfgs:
        assert cfg.refuse_occupied
        assert (cfg.host, cfg.username, cfg.password) == ("mac", "it", "pw")


def test_a_late_try_starts_at_once(bridge):
    bridge._on_mac_connection_lost()
    slow = bridge._start_session_thread

    def takes_seven_seconds(auto=False):
        bridge.clock[0] += 7.0
        slow(auto=auto)
    bridge._start_session_thread = takes_seven_seconds
    bridge._loop.run_next()                       # try 1 at 3 s, fails at 10 s
    t, _h = bridge._loop.live()[0]
    assert t == 1010.0                            # try 2 was due at 8 s


def test_no_try_without_a_controlling_viewer(bridge):
    bridge._controller = None
    bridge.viewers = [_Viewer(read_only=True)]
    bridge._on_mac_connection_lost()
    assert _last(bridge) == {"type": "mac_lost"} and not bridge._loop.live()


def test_controller_leaving_stops_the_tries(bridge):
    other = _Viewer(read_only=True)
    bridge.viewers = [bridge._controller, other]
    bridge._on_mac_connection_lost()
    bridge.viewers = [other]
    bridge._controller = None
    bridge._loop.run_next()
    assert bridge.cfgs == [] and not bridge._loop.live()
    assert other.controls[-1] == {"type": "mac_lost"}


def test_waits_for_the_old_session_to_be_torn_down(bridge):
    bridge._on_mac_connection_lost()
    bridge._session = object()
    bridge._loop.run_next()
    assert bridge.cfgs == [] and bridge._auto["try"] == 0
    bridge._session = None
    bridge._loop.run_next()
    assert len(bridge.cfgs) == 1 and bridge.clock[0] == 1004.0


# rule 3: somebody signed in -> nothing shared; at the last try the button
def test_somebody_signed_in_ends_with_the_button(bridge):
    bridge._on_mac_connection_lost()
    _run_all(bridge)
    assert _last(bridge) == {"type": "mac_lost", "auto": True, "gave_up": True,
                             "occupied": True}
    assert bridge._mac_lost and bridge._auto is None
    assert not any(c[0] == "stop" for c in bridge.calls if isinstance(c, tuple))
    assert bridge._session_attempts == 0


def test_the_mac_back_on_a_try_tells_everyone(bridge):
    bridge._on_mac_connection_lost()
    bridge._start_session_thread = lambda auto=False: bridge._mac_back()
    bridge._loop.run_next()
    assert _last(bridge) == {"type": "mac_back"}
    assert bridge._auto is None and not bridge._mac_lost and not bridge._loop.live()


def test_negotiation_leaves_the_prompt_unanswered(monkeypatch):
    class Sock:
        closed = False

        def settimeout(self, t):
            pass

        def recv(self, n, flags=0):
            return b""

        def close(self):
            self.closed = True

    sock, answered = Sock(), []
    monkeypatch.setattr(negotiation, "_phase_auth", lambda *a, **k: (sock, b"k" * 16))
    monkeypatch.setattr(negotiation, "_phase_client_init", lambda s: (1920, 1080))
    monkeypatch.setattr(negotiation, "_peek_ss_prompt", lambda s, wait=2.0: True)
    monkeypatch.setattr(negotiation, "_ss_prompt_certain", lambda s: True)

    def select(*a, **k):
        answered.append(k.get("mode"))
        raise RuntimeError("stop here")
    monkeypatch.setattr(negotiation, "_phase_session_select", select)
    kw = dict(audio_offer=b"a", video_offer=b"v", share_without_asking=True)
    with pytest.raises(SessionOccupied):
        negotiation.connect_and_negotiate("m", 5900, "u", "p", refuse_occupied=True, **kw)
    assert sock.closed and answered == []
    with pytest.raises(RuntimeError, match="stop here"):   # as today without it
        negotiation.connect_and_negotiate("m", 5900, "u", "p", **kw)
    assert answered == ["share_console_no_ask"]


# only an open, silent connection counts as "nobody is signed in"
MAGIC = negotiation._SS_MAGIC


@pytest.mark.parametrize("sent,close,expect", [
    (b"", False, False), (MAGIC + b"rest", False, True), (b"\x00\x00\x00\x01", False, False),
    (b"", True, ConnectionError), (MAGIC[:2], False, ConnectionError)])
def test_what_counts_as_an_empty_screen(sent, close, expect):
    ours, mac = socket.socketpair()
    if sent:
        mac.sendall(sent)
    if close:
        mac.close()
    if expect is ConnectionError:
        with pytest.raises(ConnectionError):
            negotiation._ss_prompt_certain(ours, wait=0.3)
    else:
        assert negotiation._ss_prompt_certain(ours, wait=0.3) is expect
        if sent:
            assert ours.recv(64) == sent           # nothing was consumed


def test_a_late_prompt_is_still_seen():
    ours, mac = socket.socketpair()
    t = threading.Timer(0.4, lambda: (mac.sendall(MAGIC[:2]), mac.sendall(MAGIC[2:])))
    t.start()
    assert negotiation._ss_prompt_certain(ours, wait=3.0) is True


# rule 4: a refused login ends it at once; a failed connection is a try
def test_a_refused_login_ends_everything_at_once(bridge):
    bridge.outcome = AuthError("non-SRP auth rejected: result=1")
    bridge._on_mac_connection_lost()
    bridge._loop.run_next()
    assert ("stop", 2) in bridge.calls
    assert bridge._auto is None and not bridge._loop.live()
    assert len(bridge.cfgs) == 1


def test_a_connection_that_cannot_be_opened_counts_as_a_try(bridge):
    bridge.outcome = OSError("connection refused")
    bridge._on_mac_connection_lost()
    _run_all(bridge)
    assert len(bridge.cfgs) == 3
    assert _last(bridge) == {"type": "mac_lost", "auto": True, "gave_up": True,
                             "occupied": False}
    assert not any(isinstance(c, tuple) and c[0] == "stop" for c in bridge.calls)


# rule 5: dropped again within a minute of an automatic return -> ask
@pytest.mark.parametrize("after,auto", [(59.0, False), (61.0, True)])
def test_a_second_drop_soon_after_an_automatic_return(bridge, after, auto):
    bridge._on_mac_connection_lost()
    bridge._start_session_thread = lambda auto=False: bridge._mac_back()
    bridge._loop.run_next()
    bridge.clock[0] += after
    bridge._on_mac_connection_lost()
    assert bool(bridge._loop.live()) is auto
    assert _last(bridge).get("auto", False) is auto


def test_a_return_by_hand_does_not_start_the_quiet_minute(bridge):
    bridge._on_mac_connection_lost()
    bridge._reconnect_after_mac_lost()            # the click, before try 1
    assert ("restart", "wt-session-macreconnect") in bridge.calls
    assert not bridge._loop.live()
    bridge._mac_back()
    bridge._on_mac_connection_lost()
    assert _last(bridge).get("auto")


# the Reconnect click while a try is running
def test_a_click_during_a_try_reconnects_after_it(bridge):
    bridge._on_mac_connection_lost()

    def clicked_meanwhile():
        bridge._reconnect_after_mac_lost()
        raise bridge.outcome
    server.Session.connect = lambda self: clicked_meanwhile()
    bridge._loop.run_next()
    assert bridge.calls.count(("restart", "wt-session-macreconnect")) == 1
    assert bridge._auto is None and not bridge._loop.live()


def test_nothing_starts_after_the_bridge_stopped(bridge):
    bridge._on_mac_connection_lost()
    bridge._stop_event.flag = True
    bridge._loop.run_next()
    assert bridge.cfgs == [] and bridge._auto is None
