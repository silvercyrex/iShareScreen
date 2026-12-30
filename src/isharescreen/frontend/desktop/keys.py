"""HPG fork: the native window's keyboard callbacks, shared by the main and
the secondary windows.

GLFW reports a printable key twice: as a physical key and, unless a modifier
is held, as the character the user's layout makes of it. Characters go to the
Mac from the character callback; the physical key is used for special keys and
for letters, digits and space held with Ctrl, Alt or Win.

AltGr on Windows: GLFW reports the right Alt key with Ctrl and Alt held, and
still gives the character. So AltGr itself is not sent and the physical key is
left alone, or the Mac would get Option+Ctrl+q next to the "@".
"""
from __future__ import annotations

import sys

import glfw

from .keymap import GLFW_KEY_TO_X11

_KEYSYM_SUPER_L = 0xFFEB
_KEYSYM_SUPER_R = 0xFFEC


class WindowKeys:
    """`send(is_down, keysym)` puts one key event on the wire."""

    def __init__(self, send, *, ctrl_as_cmd: bool = False,
                 windows: bool = sys.platform == "win32") -> None:
        self._send = send
        self._ctrl_as_cmd = ctrl_as_cmd
        self._windows = windows
        self._altgr = False

    def on_key(self, _w, key, _scancode, action, mods) -> None:
        if action not in (glfw.PRESS, glfw.RELEASE, glfw.REPEAT):
            return
        down = action != glfw.RELEASE
        if self._windows and key == glfw.KEY_RIGHT_ALT:
            if action == glfw.PRESS:
                self._altgr = bool(mods & glfw.MOD_CONTROL)
            if self._altgr:
                self._altgr = down
                return
        if self._ctrl_as_cmd and key in (glfw.KEY_LEFT_CONTROL,
                                         glfw.KEY_RIGHT_CONTROL):
            self._send(down, _KEYSYM_SUPER_L if key == glfw.KEY_LEFT_CONTROL
                       else _KEYSYM_SUPER_R)
            return
        keysym = GLFW_KEY_TO_X11.get(key, 0)
        if keysym == 0:
            held = mods & (glfw.MOD_CONTROL | glfw.MOD_SUPER | glfw.MOD_ALT)
            if not held or self._altgr:
                return
            if glfw.KEY_A <= key <= glfw.KEY_Z:
                keysym = ord("a") + (key - glfw.KEY_A)
            elif glfw.KEY_0 <= key <= glfw.KEY_9:
                keysym = ord("0") + (key - glfw.KEY_0)
            elif key == glfw.KEY_SPACE:
                keysym = ord(" ")
            else:
                return
        self._send(down, keysym)

    def on_char(self, _w, codepoint) -> None:
        # Beyond Latin-1 (€, œ, ł): X11's Unicode keysym; the Mac ignores the
        # bare code point.
        keysym = codepoint | 0x01000000 if codepoint > 0xFF else codepoint
        self._send(True, keysym)
        self._send(False, keysym)

    def focus_lost(self) -> None:
        self._altgr = False


__all__ = ["WindowKeys"]
