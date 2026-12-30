"""HPG fork: `--clipboard text` in the native viewer, by the page's rules."""
from __future__ import annotations

import pytest

from isharescreen.frontend.desktop.pasteboard import MAX_CHARS, Pasteboard

CTRL, CMD, C, V, W = 0xFFE3, 0xFFEB, ord("c"), ord("v"), ord("w")


@pytest.fixture
def pb():
    sent = []
    here = {"text": "old", "written": []}
    p = Pasteboard(lambda d, k: sent.append((d, k)), lambda t: sent.append(t),
                   lambda: here["text"], here["written"].append, ctrl_to_cmd=True)
    p.sent, p.pc = sent, here
    return p


def _press(p, *keys):
    for k in keys:
        p.key(True, k)
    for k in reversed(keys):
        p.key(False, k)


def test_copying_here_sends_nothing_by_itself(pb):
    pb.look()
    pb.pc["text"] = "a password"
    pb.look()
    _press(pb, ord("x"))
    assert "a password" not in pb.sent and pb.sent == [(True, ord("x")), (False, ord("x"))]


@pytest.mark.parametrize("mod", [CTRL, CMD])
def test_paste_sends_the_text_just_before_the_v(pb, mod):
    pb.look()
    _press(pb, mod, V)
    i = pb.sent.index("old")
    assert pb.sent[i + 1] == (True, V)
    assert (True, CMD) in pb.sent[:i]
    held = set()
    for e in pb.sent:
        if e != "old":
            (held.add if e[0] else held.discard)(e[1])
    assert not held                                   # nothing stays down


def test_the_same_text_goes_once(pb):
    pb.look()
    _press(pb, CMD, V)
    _press(pb, CMD, V)
    assert pb.sent.count("old") == 1


def test_control_is_control_again_for_other_keys(pb):
    pb.key(True, CTRL)
    _press(pb, C)
    pb.sent.clear()
    _press(pb, W)
    assert pb.sent == [(True, W), (False, W)]
    pb.key(False, CTRL)
    assert pb.sent[-1] == (False, CTRL)


def test_text_from_the_mac_lands_here_and_is_not_sent_back(pb):
    pb.look()
    pb.from_mac("from the mac")
    assert pb.pc["written"] == ["from the mac"]
    pb.pc["text"] = "from the mac"
    pb.look()
    _press(pb, CMD, V)
    assert "from the mac" not in pb.sent and "old" not in pb.sent


def test_our_paste_coming_back_is_ignored_once(pb):
    pb.look()
    _press(pb, CMD, V)
    pb.from_mac("old")
    assert pb.pc["written"] == []
    pb.from_mac("old")
    assert pb.pc["written"] == ["old"]


def test_too_long_is_said_and_no_old_text_is_pasted(pb, caplog):
    caplog.set_level("INFO")
    pb.pc["text"] = "s" * (MAX_CHARS + 1)
    pb.look()
    _press(pb, CMD, V)
    assert pb.sent == [(True, CMD), (False, CMD)]
    assert "too long" in pb.note()
    pb.from_mac("t" * (MAX_CHARS + 1))
    assert pb.pc["written"] == [] and "bring here" in pb.note()
    assert "sss" not in caplog.text and "ttt" not in caplog.text


def test_off_unless_asked_for(monkeypatch):
    import io
    from isharescreen import cli
    app = pytest.importorskip("isharescreen.frontend.desktop.app")
    got = {}
    monkeypatch.setattr(app, "run", lambda config, **kw: got.update(c=config) or 0)
    args = ["--frontend", "desktop", "--host", "mac", "-u", "u", "--password-stdin"]
    for extra, want in ([], False), (["--clipboard", "text"], True):
        monkeypatch.setattr("sys.stdin", io.StringIO("pw\n"))
        cli.main(args + extra)
        assert got["c"].clipboard_sync is want
