"""HPG fork: a failure is said in plain words, and nothing broken looks fine."""
from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from isharescreen.frontend.wt.server import WebTransportBridge
from isharescreen.gui.connect import _viewer_url
from isharescreen.proxy.session import Session, SessionConfig
from isharescreen.util.plain import ACCOUNT_LOCKED, LOGIN_REFUSED, plain_reason

SRC = Path(__file__).resolve().parents[1] / "src/isharescreen"
PAGE = (SRC / "frontend/wt/static/index.html").read_text()
SERVER = (SRC / "frontend/wt/server.py").read_text()


@pytest.mark.parametrize("reason, start", [
    ("Mac login failed: non-SRP auth rejected: result=1", LOGIN_REFUSED),
    ("Mac login failed: non-SRP auth rejected: result=2", ACCOUNT_LOCKED),
    ("Mac login failed: SRP auth rejected: result=2", ACCOUNT_LOCKED),
    ("Mac login failed: non-SRP auth rejected: result=20", LOGIN_REFUSED),
    ("could not start the screen stream: 10.0.0.9:5900 did not respond. The host may "
     "be off, on a different network", "The Mac doesn't answer."),
    ("could not start the screen stream: 10.0.0.9:5900 actively rejected the connection",
     "The Mac answers, but Screen Sharing is off"),
    ("could not start the screen stream: can't connect to 10.0.0.9:5900: [Errno 113] "
     "No route to host", "The Mac can't be reached."),
    ("could not start the screen stream: HP stream never started: 0 video packets",
     "The login worked, but the Mac sent no picture."),
    ("session-select: this Mac does not offer sharing without asking (flags=0x1)",
     "This account may not share"),
    ("session-select: the Mac did not offer a separate session (it is showing",
     "The Mac offered no session of your own"),
    ("session-select: timed out after 60s waiting for server ack", "The Mac did not open"),
    ("connection to the Mac lost", "The connection to the Mac was lost."),
    ("idle", "The session was closed because nobody used it"),
])
def test_known_failures_have_a_plain_sentence(reason, start):
    text = plain_reason(reason)
    assert text.startswith(start)
    assert not re.search(r"iss\b|RTP|burst|enc1103|5900|session-select", text)


def test_the_status_page_recognises_a_locked_account():
    assert "locked this account" in ACCOUNT_LOCKED
    assert "locked this account" not in LOGIN_REFUSED


@pytest.mark.parametrize("reason", ["terminated", "viewer left", "launcher closed", "", None])
def test_an_ordinary_end_adds_nothing(reason):
    assert plain_reason(reason) == ""


def test_our_own_errors_are_all_known():
    # The texts raised by the code itself, so a reworded one is noticed here.
    code = "".join((SRC / f).read_text() for f in ("proxy/session.py", "proxy/protocol/negotiation.py"))
    code = re.sub(r'"\s*\n\s*f?"', "", code)
    for key in ("did not respond", "actively rejected", "can't connect to", "stream never started",
                "does not offer sharing without asking", "did not offer a separate session",
                "did not advertise enc1103", "IPv4 address"):
        assert key in code, key


def test_connect_form_finds_the_viewer_address():
    # The form waited for wording the bridge no longer logs, so its browser
    # tab said "Connecting" for ever.
    fmt = re.search(r'log\.info\("(  open in [^"]+)"', SERVER).group(1)
    line = "12:00:00 INFO server | " + fmt % ("localhost", 4433, "abc")
    assert _viewer_url(line) == "http://localhost:4433/#token=abc"
    assert _viewer_url("INFO WebTransport bridge ready on udp 127.0.0.1:4433") == ""


def _session():
    return Session(SessionConfig(host="mac", username="u", password="p"))


def test_a_still_screen_is_not_a_silent_mac():
    s, now = _session(), time.monotonic()
    assert s.media_silent_s == 0.0                       # no report yet: unknown
    s._last_video_pkt_t, s._last_host_rtcp_t = now - 60, now - 1
    assert s.media_silent_s < 2                          # reports still come
    s._last_host_rtcp_t = now - 40
    assert 39 < s.media_silent_s < 42


def test_the_bridge_tells_the_page_how_long_the_mac_is_silent():
    b = WebTransportBridge.__new__(WebTransportBridge)
    b.viewers, b._session = [], None
    assert b._server_stats()["mac_silent_s"] == 0.0
    s = b._session = _session()
    s._last_video_pkt_t = s._last_host_rtcp_t = time.monotonic() - 12
    assert 11 < b._server_stats()["mac_silent_s"] < 13


class _Viewer:
    read_only = False
    decode_err_logged = 0

    def __init__(self):
        self.controls, self.last_seen_t, self.session_id = [], 0.0, 1
        self.admission = type("A", (), {"user": "u"})()

    def send_control(self, obj):
        self.controls.append(obj)


class _Loop:
    def call_soon_threadsafe(self, fn, *a):
        fn(*a)


def test_a_long_text_from_the_mac_is_reported_not_swallowed():
    b, v = WebTransportBridge.__new__(WebTransportBridge), _Viewer()
    b._loop, b.viewers, b._controller, b._session = _Loop(), [v], v, None
    b._on_mac_clipboard("x" * (256 * 1024 + 1))
    assert v.controls == [{"type": "clipboard_too_long"}]


def test_a_decode_error_is_logged_once(caplog):
    b, v = WebTransportBridge.__new__(WebTransportBridge), _Viewer()
    b._session = None
    caplog.set_level("WARNING")
    for n in (1, 1, 1, 2):
        b.handle_input_event({"type": "stats", "decoder_error": "bad", "video_decode_err": n}, v)
    assert sum("browser decoder error" in r.getMessage() for r in caplog.records) == 2


def test_the_page_shows_the_reason_and_the_silence():
    assert 'holdStatus(m.text || "The session has ended."' in PAGE
    assert "No answer from the Mac for" in PAGE
    assert PAGE.count("slow: STILL_WAITING") == 3


def test_the_window_title_says_so_too():
    pytest.importorskip("wgpu")
    from isharescreen.frontend.desktop.app import _silent_seconds, _silent_title
    assert _silent_seconds(3.0) == 0
    assert _silent_title("Mac", _silent_seconds(3.0)) == "Mac"
    assert _silent_title("Mac", _silent_seconds(12.7)).endswith("no answer from the Mac for 12 s")


def test_the_link_closes_only_after_the_last_message():
    order = []

    class Loop:
        def call_later(self, delay, fn, *a):
            order.append(("close in", delay > 0.2))

    b, v = WebTransportBridge.__new__(WebTransportBridge), _Viewer()
    b._loop, v.close_cb = Loop(), lambda: order.append("closed at once")
    b.remove_viewer = lambda viewer: order.append("counted as gone")
    v.input_callback = None
    b._end_after_message(v)
    assert order == [("close in", True), "counted as gone"]
    v.input_callback({"type": "auth"}, viewer=v)          # ignored by now


def test_what_was_typed_never_reaches_the_log(caplog):
    # int("secret") quotes its input in the error text.
    class Input:
        def key_event(self, *a): raise ValueError("secret")
        cut_text = key_event

    b, v = WebTransportBridge.__new__(WebTransportBridge), _Viewer()
    b._session = type("S", (), {"input": Input(), "sign_in_held": False})()
    b._events, b._clipboard = type("E", (), {"user_active": lambda *a: None})(), True
    caplog.set_level("DEBUG")
    b.handle_input_event({"type": "key", "keysym": "secret"}, v)
    b.handle_input_event({"type": "key", "keysym": 97}, v)
    b.handle_input_event({"type": "clipboard", "text": "secret"}, v)
    assert "input not sent to the Mac (key): ValueError" in caplog.text
    assert "secret" not in caplog.text


def test_every_end_tells_the_embedding_page_why():
    # One message per end, to the page's own origin only.
    assert PAGE.count("final: true") == 4
    assert len(re.findall(r'cause: (?:"link_lost"|"not_valid"|m\.exit_code)', PAGE)) == 4
    assert PAGE.count("window.parent.postMessage({type: \"iss-ended\", cause, text}, origin)") == 1
    assert 'setStatus("The Fast viewer could not start' not in PAGE


@pytest.mark.parametrize("errors", ["strict", "surrogateescape"])
def test_a_password_with_bad_bytes_is_not_quoted(monkeypatch, errors):
    import io
    from isharescreen.cli import _build_session_config, _make_parser
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"secret\xff\n"), "utf-8", errors))
    args = _make_parser().parse_args(["--host", "mac", "-u", "u", "--password-stdin"])
    with pytest.raises(SystemExit) as e:
        _build_session_config(args)
    assert str(e.value) == "--password-stdin: the password is not valid UTF-8"


@pytest.mark.parametrize("control_age, why", [
    (20.0, "no answer from the Mac for a while"),       # the network was gone
    (1.0, "the video had stopped"),                     # the Mac still talked
])
def test_a_network_break_is_not_called_a_sign_in(control_age, why):
    s, now = _session(), time.monotonic()
    s._negotiation, s._sign_in_armed, s._setup_done_t = object(), True, now - 60
    s._last_video_pkt_t = s._last_host_rtcp_t = now - 20.5
    s._last_tcp_rx_t = now - control_age
    s._schedule_post_layout_arm()
    assert s.sign_in_held and s.sign_in_why == why      # stopped either way


def test_page_and_window_say_the_mac_was_silent():
    from isharescreen.proxy.session import MAC_WAS_SILENT
    assert plain_reason(MAC_WAS_SILENT).startswith("The Mac didn't answer for a while")
    assert 'm.silent ? "The Mac didn\'t answer for a while."' in PAGE
    assert '"silent"' in SERVER
