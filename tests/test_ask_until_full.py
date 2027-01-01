"""HPG fork: a full picture is asked for until it is there, and changes are
drawn only on the picture they belong to. Seen on Dec 31, 2026: one request
stayed unanswered and nobody asked again (broken blocks for 4.6 s); after a
decoder error the bridge's stored, older picture got the newest changes on top
(all green for 2.3 s)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from isharescreen.proxy import session as session_mod
from isharescreen.proxy.session import Session

PAGE = (Path(__file__).resolve().parents[1]
        / "src/isharescreen/frontend/wt/static/index.html").read_text()
NODE = shutil.which("node")


# ── the bridge: asks again ───────────────────────────────────────────

@pytest.fixture
def s(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(session_mod.time, "monotonic", lambda: now[0])
    s = Session.__new__(Session)
    s._last_fir_per_tile, s.sent, s.now = {}, [], now

    def send(tile):
        s._last_fir_per_tile[tile] = now[0]
        s.sent.append(round(now[0] - 1000.0, 2))
        return True
    s._send_fir_for_tile = send
    return s


def _run(s, secs, step=0.1):
    for _ in range(round(secs / step)):
        s._ask_again()
        s.now[0] += step


def test_nothing_is_asked_without_a_loss(s):
    _run(s, 5)
    assert s.sent == []


def test_asks_twice_a_second_until_the_picture_is_there(s):
    s.ask_until_full()
    _run(s, 1.6)
    assert len(s.sent) == 4 and all(b - a >= 0.45 for a, b in zip(s.sent, s.sent[1:]))
    s._ask_since = 0.0                  # what a forwarded full picture does
    _run(s, 5)
    assert len(s.sent) == 4


def test_a_mac_that_never_answers_is_left_alone_after_some_seconds(s):
    s.ask_until_full()
    _run(s, 60)
    assert 10 <= len(s.sent) <= 14 and s.sent[-1] <= Session._ASK_FOR_S
    s.ask_until_full()                  # the next loss, or the page
    _run(s, 1)
    assert s.sent[-1] > 59


def test_a_forwarded_full_picture_ends_it_and_a_loss_starts_it():
    src = Path(session_mod.__file__).read_text()
    assert "if self._ask_since and _au_has_keyframe(nalus):" in src
    assert "self.ask_until_full()" in src.split("def _drop_incomplete_group")[1][:2600]


def test_a_picture_lost_from_the_mac_leaves_a_gap_in_the_numbers():
    from isharescreen.frontend.wt import server as srv
    src = Path(srv.__file__).read_text()
    part = src.split('lost = getattr(session, "aus_lost", 0)')[1].split("send_us")[0]
    assert "self._au_seq = (self._au_seq + 1)" in part.split("seq = self._au_seq\n")[0]
    sess = Path(session_mod.__file__).read_text()
    assert sess.count("self.aus_lost += 1") == 2     # both places that drop one
    assert src.count("self._aus_lost_seen = 0") == 2  # start, and a new session


# ── the page: which pictures reach the decoder ───────────────────────

def _js(steps: str) -> list:
    block = re.search(r"// FULLWAIT-BEGIN.*?// FULLWAIT-END", PAGE, re.S).group(0)
    script = block + """
const out = [], F = makeFullWait();
const key = (seq, t = 0) => out.push(F.take({seq, isKey: true}, t));
const chg = (seq, t = 0) => out.push(F.take({seq, isKey: false}, t));
const say = (...v) => out.push(...v);
""" + steps + "\nprocess.stdout.write(JSON.stringify(out));"
    return json.loads(subprocess.run([NODE, "-e", script], capture_output=True,
                                     text=True, check=True).stdout)


node = pytest.mark.skipif(NODE is None, reason="node not installed")


@node
def test_changes_wait_for_the_first_full_picture_then_all_pass():
    assert _js("chg(5); key(6); chg(7); chg(8); say(F.waiting())"
               ) == [False, True, True, True, False]


@node
def test_after_an_error_only_a_fresh_full_picture_counts():
    # The stored one (seq 10) is older than what was on the screen.
    assert _js("key(10); chg(11); F.drawn(); chg(12); F.begin();"
               "key(10, 110); chg(13, 120); key(14, 130); chg(15, 140);"
               ) == [True, True, True, False, False, True, True]


@node
def test_somebody_who_joins_gets_the_stored_picture_but_no_later_changes_on_it():
    assert _js("key(10); F.drawn(); chg(40); chg(41); key(42); chg(43);"
               ) == [True, False, False, True, True]


@node
def test_a_gap_in_the_numbers_holds_the_picture_until_a_full_one():
    assert _js("key(1); F.drawn(); chg(2); chg(3); chg(5); chg(6); key(7); chg(8);"
               ) == [True, True, True, False, False, True, True]


@node
def test_numbers_that_start_again_after_4_billion():
    assert _js("key(4294967295); chg(0); F.drawn(); chg(1); key(4294967290); key(2);"
               ) == [True, True, True, False, True]


@node
def test_late_only_while_the_screen_moves():
    # t in ms. Still screen: nothing to catch up with, keys stay on.
    assert _js("key(1); F.drawn(); F.begin(); say(F.late(5000));"
               "chg(2, 5100); say(F.late(5200)); chg(3, 5600); chg(4, 6200); say(F.late(6200));"
               "say(F.late(9000));"
               ) == [True, False, False, False, False, False, True, False]


@node
def test_stuck_after_ten_seconds_of_unusable_changes():
    assert _js("key(1); F.drawn(); F.begin();"
               "for (let t = 1100; t < 10900; t += 100) F.take({seq: t, isKey: false}, t);"
               "say(F.stuck(10900)); F.take({seq: 99999, isKey: false}, 11200); say(F.stuck(11200));"
               "key(100000, 11300); say(F.stuck(11400), F.late(11400));"
               ) == [True, False, True, True, False, False]


def test_the_page_never_asks_for_the_stored_picture_over_a_good_one():
    assert PAGE.count('type: "keyframe"') == 2       # askForPicture and the first picture
    assert "fresh: ++freshAsks <= 3 || full.shown()" in PAGE
    assert ("if (full.shown()) { setStalled(); resetDecoder(askForPicture); } "
            "else resetDecoder();") in PAGE


def test_a_still_screen_does_not_stay_in_catching_up():
    assert ("if (stalled && full.shown() && now - Math.max(stalledT, lastAuT) > 5000) "
            "stalled = false;") in PAGE


def test_stuck_offers_reconnect_and_goes_away_by_itself():
    assert '"The picture is stuck. Click Reconnect to go on."' in PAGE
    assert "if (stuckShown) { stuckShown = false; showReconnect(false); }" in PAGE
    # After the click "Connecting to the Mac again…" stays, not "stuck" again.
    assert "if (stuckShown) stuckNotBefore = performance.now() + 20000;" in PAGE
    assert "now < stuckNotBefore || !full.stuck(now)" in PAGE
