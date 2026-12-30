# New file, HPG fork (https://github.com/silvercyrex/iShareScreen), 2026-12.
"""Clipboard text between this computer and the Mac in the native viewer, by
the page's rules (`--clipboard text`, off by default):

- This computer's text goes to the Mac only when paste is pressed in the
  window, right before the V, never because something was copied here.
- Text copied on the Mac during the session goes to this computer's clipboard.
  What was on the Mac's clipboard before stays there.
- Text only, up to 256 K characters. Logs hold lengths, never the text.

All keys pass through `key`, so Ctrl+A/C/V/X/Z also become Command there: with
Control the Mac would neither copy nor paste."""
from __future__ import annotations

import logging
import sys
import threading
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)

MAX_CHARS = 256 * 1024
_CTRL = frozenset((0xFFE3, 0xFFE4))
_CMD = frozenset((0xFFEB, 0xFFEC))
_OPTION = frozenset((0xFFE7, 0xFFE8, 0xFFE9, 0xFFEA))
_CMD_LETTERS = frozenset(map(ord, "acvxzACVXZ"))
_V = frozenset(map(ord, "vV"))
_POLL_S = 0.5
_NOTICE_S = 6.0


def _lf(text: Optional[str]) -> str:
    return (text or "").replace("\r\n", "\n")


class Pasteboard:
    """`send_key(is_down, keysym)` and `send_text(text)` go to the Mac; `read`
    and `write` are this computer's clipboard."""

    def __init__(self, send_key: Callable[[bool, int], None],
                 send_text: Callable[[str], None],
                 read: Callable[[], Optional[str]],
                 write: Callable[[str], object], *,
                 ctrl_to_cmd: bool = sys.platform != "darwin") -> None:
        self._send_key, self._send_text = send_key, send_text
        self._read, self._write = read, write
        self._ctrl_to_cmd = ctrl_to_cmd
        self._lock = threading.Lock()
        self._here = ""             # this computer's text, as last read
        self._newer_here = False    # ... and the Mac doesn't have it
        self._echo: Optional[str] = None
        self._down: set = set()     # modifiers held
        self._as_cmd: set = set()   # letters that went down with Command
        self._skipped: set = set()  # a V left out, so its release is too
        self._note, self._note_until = "", 0.0
        self._focused = threading.Event()
        self._stop = threading.Event()

    # -- this computer's clipboard, read on a thread: the keyboard hook that
    #    calls `key` must be quick, and another program may hold the clipboard.

    def start(self) -> None:
        threading.Thread(target=self._loop, name="iss-clipboard", daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        self._focused.set()

    def focus(self, focused: bool) -> None:
        if focused:
            self._focused.set()
        else:
            self._focused.clear()
            self._down.clear()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._focused.wait()        # not read while another window is used
            if self._stop.is_set():
                return
            self.look()
            self._stop.wait(_POLL_S)

    def look(self) -> None:
        text = _lf(self._read())
        with self._lock:
            if text != self._here:
                self._here, self._newer_here = text, bool(text)

    # -- keys on their way to the Mac

    def key(self, is_down: bool, ks: int) -> None:
        for mods in (_CTRL, _CMD, _OPTION):
            if ks in mods:
                (self._down.add if is_down else self._down.discard)(ks)
                self._send_key(is_down, ks)
                return
        if is_down:
            ctrl = self._down & _CTRL
            if (ctrl and self._ctrl_to_cmd and ks in _CMD_LETTERS
                    and not self._down & (_CMD | _OPTION) and ks not in self._as_cmd):
                for c in ctrl:
                    self._send_key(False, c)
                self._send_key(True, 0xFFEB)
                self._as_cmd.add(ks)
            if ks in _V and (ks in self._as_cmd or self._down & _CMD):
                if not self._paste():
                    self._skipped.add(ks)
                    return
            self._send_key(True, ks)
            return
        if ks in self._skipped:
            self._skipped.discard(ks)
        else:
            self._send_key(False, ks)
        if ks in self._as_cmd:
            self._as_cmd.discard(ks)
            if not self._as_cmd:
                if not self._down & _CMD:
                    self._send_key(False, 0xFFEB)
                for c in self._down & _CTRL:       # still held: Control again
                    self._send_key(True, c)

    def _paste(self) -> bool:
        """This computer's text to the Mac, if newer there than the Mac's.
        False: don't paste, or the Mac would paste its old text."""
        with self._lock:
            text, newer = self._here, self._newer_here
            if not newer:
                return True
            if len(text) > MAX_CHARS:
                log.info("clipboard to Mac: %d chars, over the %d limit; not sent",
                         len(text), MAX_CHARS)
                self._say("the copied text is too long to send to the Mac")
                return False
            self._newer_here, self._echo = False, text
        self._send_text(text)
        log.info("clipboard to Mac: %d chars", len(text))
        return True

    # -- copied on the Mac (its control thread)

    def from_mac(self, text: str) -> None:
        text = _lf(text)
        with self._lock:
            echo, self._echo = self._echo, None
            if not text or text == echo:         # our own paste coming back
                return
            self._newer_here = False             # the Mac's copy is the newest
            if len(text) > MAX_CHARS:
                log.info("clipboard from Mac: %d chars, over the %d limit; not sent",
                         len(text), MAX_CHARS)
                self._say("the text copied on the Mac is too long to bring here")
                return
            self._here = text                    # so `look` doesn't take it as new
        out = text.replace("\n", "\r\n") if sys.platform == "win32" else text
        if self._write(out) is False:
            self._say("the text copied on the Mac could not be put on this clipboard")
        log.info("clipboard from Mac: %d chars", len(text))

    def _say(self, text: str) -> None:
        self._note, self._note_until = text, time.monotonic() + _NOTICE_S

    def note(self) -> str:
        """What the window title should say for a moment, or ""."""
        return self._note if time.monotonic() < self._note_until else ""


__all__ = ["MAX_CHARS", "Pasteboard"]
