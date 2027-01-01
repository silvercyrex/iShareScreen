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
    s._full_picture_forwarded(0)
    _run(s, 5)
    assert len(s.sent) == 4


def test_losses_do_not_add_up_over_a_session(s, monkeypatch):
    from types import SimpleNamespace as NS
    monkeypatch.setattr(session_mod, "_PASSTHROUGH_LOCAL_DECODE", False)
    st = NS(bad_streak=29)
    s._decoder = NS(_gate=NS(_states=[st]))
    s._full_picture_forwarded(0)
    assert st.bad_streak == 0


def test_a_mac_that_never_answers_is_left_alone_after_some_seconds(s):
    s.ask_until_full()
    _run(s, 60)
    assert 10 <= len(s.sent) <= 14 and s.sent[-1] <= Session._ASK_FOR_S
    s.ask_until_full()                  # the next loss, or the page
    _run(s, 1)
    assert s.sent[-1] > 59


def test_a_forwarded_full_picture_ends_it_and_a_loss_starts_it():
    src = Path(session_mod.__file__).read_text()
    # Only after the browsers really got it.
    fwd = src.split("au_cb(ti, key[1]")[1].split("except Exception:\n                    if self._count_stall")[0]
    assert "self._full_picture_forwarded(ti)" in fwd
    assert "self.ask_until_full()" in src.split("def _drop_incomplete_group")[1][:2600]


def test_a_picture_lost_from_the_mac_leaves_a_gap_in_the_numbers():
    from isharescreen.frontend.wt import server as srv
    src = Path(srv.__file__).read_text()
    part = src.split('lost = getattr(session, "aus_lost", 0)')[1].split("send_us")[0]
    assert "self._au_seq = (self._au_seq + 1)" in part.split("seq = self._au_seq\n")[0]
    sess = Path(session_mod.__file__).read_text()
    assert sess.count("self.aus_lost += 1") == 2     # both places that drop one
    for part in sess.split("self.aus_lost += 1")[1:]:
        assert "self.ask_until_full()" in part[:120]
    assert src.count("self._aus_lost_seen = 0") == 2  # start, and a new session


def test_stored_config_and_picture_go_only_to_who_needs_them():
    import threading
    from isharescreen.frontend.wt import server as srv

    class V:
        def __init__(self): self.got, self.admission, self.session_id = [], object(), 1
        def send_frame(self, env): self.got.append(env)

    class Loop:
        def call_soon_threadsafe(self, fn, *a): fn(*a)

    class S:
        def request_fir(self, _): pass
        def ask_until_full(self): pass

    b = srv.WebTransportBridge.__new__(srv.WebTransportBridge)
    b._viewers_lock, b._loop, b._session = threading.RLock(), Loop(), S()
    b._session_starting, b._linger_handle = False, None
    b._last_config_env, b._last_keyframe_env = b"cfg", {0: b"kf"}
    first, second = V(), V()
    b.viewers = [first]
    b.add_viewer(second)
    assert second.got == [b"cfg", b"kf"] and first.got == []
    src = Path(srv.__file__).read_text()
    part = src.split('if kind == "keyframe":')[1].split('if kind == "stats":')[0]
    assert "self._send_to(viewer, kf_env)" in part and "_broadcast_frame" not in part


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
def test_one_missing_picture_goes_on_for_a_second_then_holds():
    assert _js("key(1); F.drawn(); chg(2, 0); chg(4, 100); chg(5, 1000); say(F.late(1000));"
               "chg(6, 1150); say(F.late(1150)); chg(7, 1200); key(8, 1300); chg(9, 1350);"
               "say(F.late(1350));"
               ) == [True, True, True, True, False, False, True, False, True, True, False]


@node
def test_the_page_asks_at_the_gap_itself_also_if_nothing_comes_after_it():
    feed = re.search(r"  function feedAU\(au\) \{.*?\n  \}\n", PAGE, re.S).group(0)
    assert _js("""let now = 5000, asked = [], lastAuT = 0, decoder = {decodeQueueSize: 0, decode() {}},
        DECODE_BACKLOG_MAX = 20, lastBacklogKfT = 0, dropped = 0, frames = 0, PROF = false,
        routeFifo = [], videoTs = 0, fedSinceOut = 0, fedSinceT = 0, stuckShown = false;
      const full = F, performance = {now: () => now}, srvLog = () => {}, reportKf = () => {};
      const askForPicture = () => asked.push(now);
      globalThis.EncodedVideoChunk = function () {};
      """ + feed + """
      const au = (seq, isKey, t) => { now = t; feedAU({seq, isKey, tileId: 0, payload: null}); };
      au(1, true, 5000); F.drawn(); au(2, false, 5030); au(3, false, 5060); say(asked.length);
      au(5, false, 5090); say(asked.length, asked[0]);            // the gap: once, at once
      au(6, false, 5120); au(7, false, 5150); say(asked.length, frames);
      """) == [0, 1, 5090, 1, 6]


@node
def test_changes_behind_a_gap_are_used_also_if_nothing_comes_after_them():
    drain = re.search(r"  let drainTimer = 0;.*?\n  \}\n", PAGE, re.S).group(0)
    assert _js("""let now = 0, nextSeq = 5, gapSince = 0, fed = [], timers = [];
      const pending = new Map(), REORDER_GAP_MAX = 24, REORDER_GAP_MAX_MS = 45;
      const performance = {now: () => now}, feedAU = (a) => fed.push(a);
      const setTimeout = (f, ms) => timers.push([f, now + ms]);
      """ + drain + """
      const got = (n, t) => { now = t; pending.set(n, n); drainReorder(); };
      got(5, 1000); got(7, 1030); say(fed.length, timers.length);   // 6 is missing
      now = timers[0][1]; timers[0][0](); say(...fed, pending.size, timers.length);
      """) == [1, 1, 5, 7, 0, 1]


@node
def test_an_error_during_that_second_holds_at_once():
    assert _js("key(1); F.drawn(); chg(2, 0); chg(4, 100); F.begin(); chg(5, 130);"
               "key(1, 140); chg(6, 160); key(7, 200);"
               ) == [True, True, True, False, False, False, True]


@node
def test_losses_that_are_repaired_each_time_are_never_late_or_stuck():
    # 30 pictures a second for 20 s. A loss every second, whole again after
    # 0.2 s; then every 2 s, whole again after 0.6 s. (web's find: "stuck".)
    for every, hole in ((30, 6), (60, 18)):
        assert _js(f"""key(0); F.drawn(); out.length = 0; let bad = 0, held = 0;
            for (let i = 1, seq = 1; i < 600; i++, seq++) {{
              const t = i * 33, k = i % {every};
              if (k === 2) seq++;                       // the gap
              if (!F.take({{seq, isKey: k === {hole}}}, t)) held++;
              if (F.late(t) || F.stuck(t)) bad++;
            }}
            say(bad, held);""") == [0, 0]


@node
def test_a_late_old_picture_is_dropped_and_nothing_waits():
    # One stream per picture: 11 comes after the full one that replaced it.
    assert _js("key(10); F.drawn(); chg(12); key(13); chg(11); chg(14); say(F.waiting());"
               ) == [True, False, True, False, True, False]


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
