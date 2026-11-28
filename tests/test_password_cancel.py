"""HPG fork: Cancel (or closing the window) while "Connecting to …" ends the
prompt at once; a login that still finishes later is closed, not used."""
from __future__ import annotations

import threading
import time

import pytest

tk = pytest.importorskip("tkinter")

from isharescreen.frontend.desktop import password


def _widgets(w):
    for c in w.winfo_children():
        yield c
        yield from _widgets(c)


def _drive(monkeypatch, actions):
    """Run the real prompt; `actions(root)` is called once it is on screen."""
    real_tk = tk.Tk

    class DrivenTk(real_tk):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.after(50, lambda: actions(self))

    monkeypatch.setattr(tk, "Tk", DrivenTk)
    try:
        real_tk().destroy()
    except tk.TclError as e:
        pytest.skip(f"no display: {e}")


def _button(root, text):
    return next(w for w in _widgets(root)
                if isinstance(w, tk.Button) and w.cget("text") == text)


def _type_and_connect(root):
    entry = next(w for w in _widgets(root) if isinstance(w, tk.Entry))
    entry.insert(0, "pw")
    _button(root, "Connect").invoke()


class _FakeSession:
    def __init__(self):
        self.closed = threading.Event()

    def close(self):
        self.closed.set()


@pytest.mark.parametrize("how", ["button", "window"])
def test_cancel_while_connecting_returns_at_once(monkeypatch, how):
    started, release = threading.Event(), threading.Event()
    session = _FakeSession()

    def connect(pw):
        started.set()
        release.wait(10)          # a login stuck until its own timeout
        return session

    def actions(root):
        _type_and_connect(root)

        def cancel_when_started():
            if not started.is_set():
                root.after(20, cancel_when_started)
                return
            if how == "button":
                _button(root, "Cancel").invoke()
            else:
                root.tk.eval(root.protocol("WM_DELETE_WINDOW"))  # the window's X
        root.after(20, cancel_when_started)

    _drive(monkeypatch, actions)
    t0 = time.monotonic()
    out = password.connect_with_prompt("u", "Mac", connect)
    assert out == (None, 0, "cancelled")
    assert time.monotonic() - t0 < 3
    assert not session.closed.is_set()
    release.set()                 # the stuck login finishes after all
    assert session.closed.wait(3), "a late session must be closed, not leaked"


def test_session_finished_just_before_cancel_is_closed(monkeypatch):
    session = _FakeSession()
    done = threading.Event()

    def connect(pw):
        done.set()
        return session

    def actions(root):
        _type_and_connect(root)

        def cancel_after_login():
            # The login has returned but poll() has not picked it up yet.
            if not done.is_set():
                root.after(5, cancel_after_login)
                return
            time.sleep(0.05)
            _button(root, "Cancel").invoke()
        root.after(1, cancel_after_login)

    _drive(monkeypatch, actions)
    out = password.connect_with_prompt("u", "Mac", connect)
    if out[2] == "connected":     # poll() won the race: an ordinary login
        assert out[0] is session
        return
    assert out == (None, 0, "cancelled")
    assert session.closed.wait(3)


def test_wrong_password_still_counts_tries(monkeypatch):
    from isharescreen.proxy.protocol.auth import AuthError
    calls = []

    def connect(pw):
        calls.append(pw)
        raise AuthError("bad")

    def actions(root):
        def again():
            if len(calls) >= 3:
                close = [w for w in _widgets(root) if isinstance(w, tk.Button)
                         and w.cget("text") == "Close"]
                if close:
                    close[0].invoke()
                else:
                    root.after(20, again)
                return
            if _button(root, "Connect").cget("state") == "disabled":
                root.after(20, again)
                return
            _type_and_connect(root)
            root.after(50, again)
        _type_and_connect(root)
        root.after(50, again)

    _drive(monkeypatch, actions)
    sess, code, reason = password.connect_with_prompt("u", "Mac", connect)
    assert (sess, code, len(calls)) == (None, 2, 3)
    assert "No tries left" in reason
