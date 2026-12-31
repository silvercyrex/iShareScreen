"""HPG fork: --clipboard text swaps clipboard text between the Mac and the
controlling viewer's browser; never view-only, never logged."""
from __future__ import annotations

import logging

from isharescreen.frontend.wt import server as srv
from isharescreen.frontend.wt.server import WebTransportBridge
from isharescreen.proxy.session import SessionConfig


class _Input:
    def __init__(self):
        self.sent = []

    def cut_text(self, text):
        self.sent.append(text)


class _Session:
    clipboard_paused = False

    def __init__(self):
        self.input = _Input()


class _Viewer:
    def __init__(self, read_only=False):
        self.read_only = read_only
        self.session_id = 7
        self.controls = []

    def send_control(self, obj):
        self.controls.append(obj)


class _Loop:
    def call_soon_threadsafe(self, fn, *args):
        fn(*args)

    def call_later(self, delay, fn, *args):
        fn(*args)          # run the coalescing flush at once


def _bridge(clipboard=True):
    b = WebTransportBridge.__new__(WebTransportBridge)
    b._clipboard, b._clipboard_on = clipboard, True
    b._session = _Session()
    b._loop = _Loop()
    b._controller = _Viewer()
    b.viewers = {b._controller}
    return b


def test_flag_reaches_the_session_config_and_not_for_view_only():
    cfg = SessionConfig(host="mac", username="u", password="p")
    on = WebTransportBridge(cfg, clipboard=True)
    assert on._clipboard and on._config.clipboard_sync
    ro = WebTransportBridge(cfg, clipboard=True, view_only=True)
    assert not ro._clipboard and not ro._config.clipboard_sync
    off = WebTransportBridge(cfg)
    assert not off._clipboard and not off._config.clipboard_sync


def test_viewer_text_goes_to_the_mac_and_is_not_logged(caplog):
    b = _bridge()
    caplog.set_level(logging.INFO)
    b._clipboard_to_mac("secret 123")
    assert b._session.input.sent == ["secret 123"]
    assert "secret" not in caplog.text and "10 chars" in caplog.text


def test_nothing_goes_to_the_mac_when_off_or_too_long():
    b = _bridge(clipboard=False)
    b._clipboard_to_mac("x")
    assert b._session.input.sent == []
    b = _bridge()
    b._clipboard_to_mac("x" * (srv._CLIPBOARD_MAX_CHARS + 1))
    b._clipboard_to_mac("")
    b._clipboard_to_mac(123)
    assert b._session.input.sent == []


def test_mac_text_goes_to_the_controller_only():
    b = _bridge()
    b._on_mac_clipboard("from the mac")
    assert b._controller.controls == [{"type": "clipboard", "text": "from the mac"}]
    b._controller.read_only = True
    b._on_mac_clipboard("again")
    assert len(b._controller.controls) == 1


def test_a_copy_spamming_mac_sends_only_the_newest_text():
    b = _bridge()

    class _Held(_Loop):
        def __init__(self):
            self.pending = []

        def call_later(self, delay, fn, *args):
            self.pending.append(fn)
            return object()
    b._loop = _Held()
    for i in range(50):
        b._on_mac_clipboard(f"copy {i}")
    assert len(b._loop.pending) == 1
    b._loop.pending[0]()
    assert b._controller.controls == [{"type": "clipboard", "text": "copy 49"}]


def test_our_own_paste_coming_back_is_not_echoed():
    b = _bridge()
    b._clipboard_to_mac("pasted")
    b._on_mac_clipboard("pasted")
    assert b._controller.controls == []


def test_view_only_viewers_cannot_send_clipboard_text():
    b = _bridge()
    b._view_only = False
    b._events = srv.EventSink(False)
    v = _Viewer(read_only=True)
    v.admission = object()
    b.handle_input_event({"type": "clipboard", "text": "x"}, v)
    assert b._session.input.sent == []


def test_session_hands_mac_text_to_the_page_not_the_gateway_clipboard(monkeypatch):
    from isharescreen.proxy import local_clipboard
    from isharescreen.proxy.protocol.clipboard import build_clipboard_send
    from isharescreen.proxy.session import Session
    pushed = []
    monkeypatch.setattr(local_clipboard, "push_text", pushed.append)
    monkeypatch.delenv("ISS_CLIP", raising=False)
    s = Session(SessionConfig(host="mac", username="u", password="p", clipboard_sync=True))
    got = []
    s.set_clipboard_text_callback(got.append)
    s._handle_clipboard_send(build_clipboard_send("hello"))
    assert got == ["hello"] and pushed == []
    monkeypatch.setenv("ISS_CLIP", "1")
    s._handle_clipboard_send(build_clipboard_send("again"))
    assert pushed == ["again"]


def test_a_later_mac_copy_of_text_we_pasted_still_arrives():
    b = _bridge()
    b._clipboard_to_mac("A")
    b._on_mac_clipboard("A")                      # our echo: skipped
    b._on_mac_clipboard("B")
    b._on_mac_clipboard("A")                      # a real copy on the Mac
    assert b._controller.controls == [{"type": "clipboard", "text": "B"},
                                      {"type": "clipboard", "text": "A"}]


def test_other_mac_text_ends_the_echo_wait():
    b = _bridge()
    b._clipboard_to_mac("A")
    b._on_mac_clipboard("B")                      # the echo never came
    b._on_mac_clipboard("A")
    assert [c["text"] for c in b._controller.controls] == ["B", "A"]


def test_switched_off_nothing_goes_either_way_and_the_mac_is_not_asked(caplog):
    caplog.set_level(logging.INFO)
    b = _bridge()
    b._view_only = False
    b._note_input = lambda v: None
    b._controller.admission = object()
    switch = lambda on: b.handle_input_event({"type": "clipboard_switch", "on": on}, b._controller)
    switch(False)
    b._clipboard_to_mac("secret here")
    b._on_mac_clipboard("secret there")
    assert b._session.input.sent == [] and b._controller.controls == []
    assert b._session.clipboard_paused
    switch(True)
    b._clipboard_to_mac("new")
    b._on_mac_clipboard("newer")
    assert b._session.input.sent == ["new"] and not b._session.clipboard_paused
    assert b._controller.controls == [{"type": "clipboard", "text": "newer"}]
    assert "switched off" in caplog.text and "secret" not in caplog.text


def test_switching_off_drops_text_still_waiting_for_the_page():
    b = _bridge()

    class _Wait(_Loop):
        def call_later(self, delay, fn, *args):
            self.fn = fn
            return object()
    b._loop = _Wait()
    b._on_mac_clipboard("waiting")
    b._switch_clipboard(False)
    b._loop.fn()
    assert b._controller.controls == []


def test_the_page_cannot_switch_on_what_the_launcher_left_off():
    b = _bridge(clipboard=False)
    b._clipboard_on = False
    b._switch_clipboard(True)
    b._clipboard_to_mac("x")
    b._on_mac_clipboard("y")
    assert not b._clipboard_on and b._session.input.sent == []


def _mac_session():
    from isharescreen.proxy.session import Session
    s = Session(SessionConfig(host="mac", username="u", password="p", clipboard_sync=True))
    s.fetched = []

    class _In:
        def send_clipboard_fetch(self):
            s.fetched.append(1)
    s._input = _In()
    return s


CHANGED = bytes([0x14, 0, 0, 4, 0, 1, 0, 2])


def test_a_copy_made_while_off_is_never_fetched():
    from isharescreen.proxy.protocol.clipboard import build_clipboard_send
    s = _mac_session()
    got = []
    s.set_clipboard_text_callback(got.append)
    s.clipboard_paused = True
    s._handle_tcp_msg(CHANGED)
    s._handle_clipboard_send(build_clipboard_send("on its way"))
    s.clipboard_paused = False
    assert s.fetched == [] and got == []
    s._handle_tcp_msg(CHANGED)
    assert s.fetched == [1]


def test_debug_dumps_never_hold_copied_text_or_keys(monkeypatch, caplog):
    from isharescreen.proxy.input import InputController
    from isharescreen.proxy.protocol.clipboard import build_clipboard_send
    monkeypatch.setenv("ISS_LOG_RFB_IN", "1")
    monkeypatch.setenv("ISS_LOG_RFB_OUT", "1")
    caplog.set_level(logging.DEBUG)
    clip = build_clipboard_send("secret " * 400)
    s = _mac_session()
    for piece in (clip[:40], clip[40:]):          # the second has no type byte
        s._handle_tcp_msg(piece)
        assert piece[:8].hex() not in caplog.text and piece[-8:].hex() not in caplog.text

    class _Sock:
        def sendall(self, data):
            pass
    out = InputController(_Sock(), None, server_width=9, server_height=9)
    out.cut_text("secret")
    out.key_event(True, ord("s"))
    assert build_clipboard_send("secret").hex() not in caplog.text
    assert caplog.text.count("(not logged)") == 2 and "00000073" not in caplog.text


def test_off_is_known_before_a_new_connection_to_the_mac():
    import inspect
    start = inspect.getsource(srv).split("session = Session(cfg)")[1]
    assert start.index("session.clipboard_paused = not self._clipboard_on") < start.index("session.connect()")
