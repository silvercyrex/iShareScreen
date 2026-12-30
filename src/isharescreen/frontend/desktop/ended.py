# New file, HPG fork (https://github.com/silvercyrex/iShareScreen), 2026-12.
"""What the native viewer says when it ends by itself, and "Connect again"."""
from __future__ import annotations

import gc
import logging
import subprocess
import sys

log = logging.getLogger(__name__)


def ask_again(title: str, text: str, can_again: bool) -> bool:
    """Show `text` until it is read. True if "Connect again" was clicked.
    Main thread only (Tk). Without a screen it only logs."""
    try:
        import tkinter as tk
        root = tk.Tk()
    except Exception as e:  # noqa: BLE001 - no toolkit or no screen
        log.warning("%s (no window for it: %s)", text, e)
        return False
    answer = {"again": False}

    def again() -> None:
        answer["again"] = True
        root.destroy()

    root.title(title)
    root.resizable(False, False)
    root.attributes("-topmost", True)
    frame = tk.Frame(root, padx=18, pady=14)
    frame.pack()
    tk.Label(frame, text=text, anchor="w", justify="left", wraplength=360).pack(fill="x")
    buttons = tk.Frame(frame)
    buttons.pack(fill="x", pady=(14, 0))
    close = tk.Button(buttons, text="Close", width=10, command=root.destroy)
    close.pack(side="right")
    if can_again:
        tk.Button(buttons, text="Connect again", width=14, command=again).pack(
            side="right", padx=(0, 6))
    # No Return key: whoever was typing into the Mac must not reconnect to a
    # person who just signed in.
    root.bind("<Escape>", lambda _e: root.destroy())
    root.update_idletasks()
    w, h = root.winfo_reqwidth(), root.winfo_reqheight()
    root.geometry(f"+{(root.winfo_screenwidth() - w) // 2}+{(root.winfo_screenheight() - h) // 3}")
    root.focus_force()
    root.mainloop()
    del close, buttons, frame, root
    gc.collect()          # Tk objects must die on this thread, see password.py
    return answer["again"]


def again_command(argv: "list[str]") -> "list[str]":
    """The same viewer once more. The password goes in by stdin, and the small
    window shows "Connecting" and any failure."""
    args = [a for a in argv if a not in ("--ask-password", "--password-stdin")]
    start = [sys.executable] + ([] if getattr(sys, "frozen", False)
                                else ["-m", "isharescreen.cli"])
    return start + args + ["--ask-password", "--password-stdin"]


def run_again(argv: "list[str]", password: str) -> int:
    """A new process: this one's graphics can't be opened a second time."""
    log.info("connecting again")
    try:
        p = subprocess.Popen(again_command(argv), stdin=subprocess.PIPE)
        p.stdin.write((password + "\n").encode())
        p.stdin.close()
        return p.wait()
    except KeyboardInterrupt:
        return 130
    except OSError as e:
        log.error("could not start the viewer again: %s", e)
        return 1


__all__ = ["again_command", "ask_again", "run_again"]
