"""HPG fork: the native window stops at a sign-in, says why it ends, and can
connect again."""
from __future__ import annotations

import sys

import pytest

from isharescreen import cli
from isharescreen.frontend.desktop import ended
from isharescreen.util.plain import plain_reason

ARGS = ["--frontend", "desktop", "--host", "mac", "-u", "u", "--auth", "nonsrp"]


@pytest.fixture
def started(monkeypatch):
    """What `iss ARGS` hands to the window, without opening one."""
    app = pytest.importorskip("isharescreen.frontend.desktop.app")
    got = {}
    monkeypatch.setattr(app, "run", lambda config, **kw: got.update(kw, config=config) or 0)

    def start(*extra):
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO("pw\n"))
        assert cli.main(ARGS + ["--password-stdin", *extra]) == 0
        return got
    return start


def test_a_shared_screen_always_stops_at_a_sign_in(started):
    assert started()["config"].stop_on_sign_in
    assert not started("--alt-session")["config"].stop_on_sign_in


def test_connect_again_is_not_offered_under_a_launcher(started):
    assert callable(started()["again"])
    assert started("--events")["again"] is None
    assert started("--control-socket", "/tmp/x.sock")["again"] is None


def test_connect_again_keeps_the_password_off_the_command_line(monkeypatch):
    seen = {}

    class P:
        def __init__(self, cmd, stdin):
            seen["cmd"], self.stdin = cmd, self

        def write(self, b): seen["stdin"] = b
        def close(self): pass
        def wait(self): return 7

    monkeypatch.setattr(ended.subprocess, "Popen", P)
    assert ended.run_again(ARGS + ["--ask-password"], "secret") == 7
    assert seen["stdin"] == b"secret\n" and "secret" not in " ".join(seen["cmd"])
    assert seen["cmd"][0] == sys.executable
    assert seen["cmd"].count("--ask-password") == 1 and "--password-stdin" in seen["cmd"]


def test_both_sign_in_reasons_have_a_sentence():
    app = pytest.importorskip("isharescreen.frontend.desktop.app")
    assert plain_reason(app._sign_in_reason("while connecting")).startswith("Somebody signed in at")
    assert plain_reason(app._sign_in_reason("the video stopped")).startswith("Somebody signed in or out")


def _prompt(monkeypatch, clicks, connect, **kw):
    tk = pytest.importorskip("tkinter")
    from isharescreen.frontend.desktop import password
    real = tk.Tk

    class Driven(real):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.after(50, self.step)

        def step(self):
            def walk(w):
                for c in w.winfo_children():
                    yield c
                    yield from walk(c)
            for b in walk(self):
                if clicks and isinstance(b, tk.Button) and b.cget("text") == clicks[0]:
                    clicks.pop(0)
                    b.invoke()
                    break
            if self.winfo_exists_safe():
                self.after(50, self.step)

        def winfo_exists_safe(self):
            try:
                return bool(self.winfo_exists())
            except tk.TclError:
                return False
    try:
        real().destroy()
    except tk.TclError as e:
        pytest.skip(f"no display: {e}")
    monkeypatch.setattr(tk, "Tk", Driven)
    return password.connect_with_prompt("u", "Mac", connect, **kw)


def test_a_given_password_is_used_at_once_and_again_after_a_failure(monkeypatch):
    tries = []

    def connect(pw):
        tries.append(pw)
        if len(tries) == 1:
            raise ConnectionError("mac:5900 did not respond.")
        return "session"

    session, code, _ = _prompt(monkeypatch, ["Connect again"], connect,
                               password="pw", offer_again=True)
    assert (session, code, tries) == ("session", 0, ["pw", "pw"])


def test_a_refused_password_is_never_sent_twice_by_itself(monkeypatch):
    from isharescreen.proxy.protocol.auth import AuthError
    tries = []

    def connect(pw):
        tries.append(pw)
        raise AuthError("result=1")

    session, code, _ = _prompt(monkeypatch, ["Close"], connect,
                               password="pw", offer_again=True, max_tries=1)
    assert session is None and code == 2 and tries == ["pw"]
