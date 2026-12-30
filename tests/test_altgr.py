"""HPG fork: characters typed with AltGr (@ and € on German, French and
Canadian French keyboards) reach the Mac as that character, with no Ctrl or
Option around it. Windows sends AltGr as a made-up left Ctrl plus right Alt."""
from __future__ import annotations

import glfw

from isharescreen.frontend.desktop import keyboard_grab as grab
from isharescreen.frontend.desktop.keys import WindowKeys

CTRL, LALT, RALT, LWIN, Q = 0xA2, 0xA4, 0xA5, 0x5B, 0x51
SC_CTRL, SC_FAKE, SC_ALT, SC_Q = 0x1D, 0x21D, 0x38, 0x10


def hook():
    sent = []
    return grab.HookKeys(lambda d, ks: sent.append((d, ks))), sent


def test_altgr_and_its_character_are_left_to_glfw():
    h, sent = hook()
    for vk, sc, down in ((CTRL, SC_FAKE, True), (RALT, SC_ALT, True),
                         (Q, SC_Q, True), (Q, SC_Q, False),
                         (CTRL, SC_FAKE, False), (RALT, SC_ALT, False)):
        assert h.handle(vk, sc, down) is False
    assert sent == [] and not h.mods_held


def test_real_ctrl_and_left_alt_still_go_to_the_mac():
    for vk, sc, ks in ((CTRL, SC_CTRL, 0xffe3), (LALT, SC_ALT, 0xffe7),
                       (LWIN, 0x5B, 0xffeb)):
        h, sent = hook()
        assert h.handle(vk, sc, True) and h.handle(Q, SC_Q, True)
        assert h.handle(Q, SC_Q, False) and h.handle(vk, sc, False)
        assert sent == [(True, ks), (True, ord("q")), (False, ord("q")), (False, ks)]


def test_altgr_with_a_real_modifier_is_option():
    h, sent = hook()
    h.handle(LWIN, 0x5B, True)
    assert h.handle(CTRL, SC_FAKE, True) and h.handle(RALT, SC_ALT, True)
    h.handle(LWIN, 0x5B, False)               # released first
    assert h.handle(CTRL, SC_FAKE, False) and h.handle(RALT, SC_ALT, False)
    assert sent == [(True, 0xffeb), (True, 0xffe8), (False, 0xffeb), (False, 0xffe8)]


def test_altgr_release_reaches_windows_when_its_press_did():
    h, _ = hook()
    assert not h.handle(CTRL, SC_FAKE, True) and not h.handle(RALT, SC_ALT, True)
    h.handle(LWIN, 0x5B, True)
    assert not h.handle(CTRL, SC_FAKE, False) and not h.handle(RALT, SC_ALT, False)


def test_release_all_lets_go_of_everything_held():
    h, sent = hook()
    h.handle(LWIN, 0x5B, True)
    h.handle(RALT, SC_ALT, True)
    sent.clear()
    h.release_all()
    assert sorted(sent) == [(False, 0xffe8), (False, 0xffeb)]


def window(windows=True, **kw):
    sent = []
    return WindowKeys(lambda d, ks: sent.append((d, ks)), windows=windows, **kw), sent


ALTGR = glfw.MOD_CONTROL | glfw.MOD_ALT


def test_window_sends_only_the_character():
    w, sent = window()
    w.on_key(None, glfw.KEY_RIGHT_ALT, 0, glfw.PRESS, ALTGR)
    w.on_key(None, glfw.KEY_RIGHT_ALT, 0, glfw.REPEAT, ALTGR)
    w.on_key(None, glfw.KEY_Q, 0, glfw.PRESS, ALTGR)
    w.on_char(None, ord("@"))
    w.on_key(None, glfw.KEY_Q, 0, glfw.RELEASE, ALTGR)
    w.on_key(None, glfw.KEY_RIGHT_ALT, 0, glfw.RELEASE, 0)
    w.on_key(None, glfw.KEY_E, 0, glfw.PRESS, 0)
    w.on_char(None, 0x20ac)
    assert sent == [(True, 64), (False, 64), (True, 0x010020ac), (False, 0x010020ac)]


def test_right_alt_without_altgr_is_option():
    for windows in (True, False):
        w, sent = window(windows)
        w.on_key(None, glfw.KEY_RIGHT_ALT, 0, glfw.PRESS, glfw.MOD_ALT)
        w.on_key(None, glfw.KEY_Q, 0, glfw.PRESS, glfw.MOD_ALT)
        w.on_key(None, glfw.KEY_RIGHT_ALT, 0, glfw.RELEASE, 0)
        assert sent == [(True, 0xffe8), (True, ord("q")), (False, 0xffe8)]


def test_ctrl_as_cmd_still_works():
    w, sent = window(ctrl_as_cmd=True)
    w.on_key(None, glfw.KEY_LEFT_CONTROL, 0, glfw.PRESS, glfw.MOD_CONTROL)
    w.on_key(None, glfw.KEY_C, 0, glfw.PRESS, glfw.MOD_CONTROL)
    assert sent == [(True, 0xffeb), (True, ord("c"))]
