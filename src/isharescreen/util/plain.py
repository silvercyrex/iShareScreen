# New file, HPG fork (https://github.com/silvercyrex/iShareScreen), 2026-12.
"""Plain sentences for the person at the viewer.

iss's own reasons are written for the log ("HP stream never started: 0 video
packets ..."). The log, the launcher's events and the exit codes keep them;
the page and the native window show what `plain_reason` returns."""
from __future__ import annotations

import re

LOGIN_REFUSED = ("The Mac refused the login: wrong name or password, or this "
                 "account may not share its screen.")
# The Mac's answer 2, also given to the right password while the account is
# locked (compared with the Mac's own log, Dec 30, 2026). Answer 1 is any
# other refusal.
# The status page looks for the words "locked this account".
ACCOUNT_LOCKED = ("The Mac has locked this account for a while after wrong "
                  "passwords. Wait before you try again, even if the password "
                  "is right.")
_LOCKED = re.compile(r"auth rejected: result=2\b")


def account_locked(reason: object) -> bool:
    return bool(_LOCKED.search(str(reason or "")))


# First match wins; compared in lower case.
_SENTENCES = (
    ("mac login failed", LOGIN_REFUSED),
    ("does not offer sharing without asking",
     "This account may not share this Mac's screen without asking there."),
    ("did not offer a separate session",
     "The Mac offered no session of your own: its sign-in window is showing, "
     "or you are the user at its screen."),
    ("session-select", "The Mac did not open its screen: nobody allowed it "
                       "there, or the Mac refused."),
    ("stream never started",
     "The login worked, but the Mac sent no picture. Its screen sharing "
     "permission may be off, or the network blocks the picture."),
    ("actively rejected", "The Mac answers, but Screen Sharing is off on it."),
    ("did not advertise enc1103",
     "The Mac is still busy with an earlier connection. Wait 15 seconds and "
     "try again."),
    ("ipv4 address", "This Mac's name was not found on the network."),
    ("did not respond", "The Mac doesn't answer. It may be asleep, switched "
                        "off or on another network."),
    ("can't connect to", "The Mac can't be reached. It may be asleep, switched "
                         "off or on another network."),
    ("timed out", "The Mac stopped answering while connecting."),
    ("no usable decoder", "This computer can't show the Mac's picture."),
    ("connection to the mac lost", "The connection to the Mac was lost."),
    ("no answer from the mac for a while",
     "The Mac didn't answer for a while, so the picture was stopped."),
    ("signed in or out at the mac",
     "Somebody signed in or out at this Mac, so the picture was stopped."),
    ("signed in at the mac",
     "Somebody signed in at this Mac, so the picture was stopped."),
    ("graphics device lost", "This computer's graphics driver restarted. "
                             "Connect again."),
    ("the mac closed the screen sharing connection",
     "The Mac closed the screen sharing connection."),
    ("session owner left", "The person who opened this session has left."),
)


def plain_reason(reason: object) -> str:
    """The sentence for an iss reason or exception text; "" if there is
    nothing to add (somebody ended the session on purpose)."""
    text = str(reason or "").strip()
    if text.lower() == "idle":
        return "The session was closed because nobody used it for a while."
    if account_locked(text):
        return ACCOUNT_LOCKED
    low = text.lower()
    return next((s for key, s in _SENTENCES if key in low), "")


__all__ = ["ACCOUNT_LOCKED", "LOGIN_REFUSED", "account_locked", "plain_reason"]
