"""HPG fork: the notice after a sign-in, and the Reconnect button in the middle
of the empty screen: Return presses it, but not the Return of a password that
was still being typed (runs the page's own JS in node)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = (Path(__file__).resolve().parents[1]
        / "src/isharescreen/frontend/wt/static/index.html").read_text()
NODE = shutil.which("node")


def _run(steps: str) -> list:
    block = re.search(r"// AGAIN-BEGIN.*?// AGAIN-END", PAGE, re.S).group(0)
    script = block + """
const out = [], A = makeAgain();
const key = (name, t, repeat = false) => out.push(A.key(name, repeat, t));
""" + steps + "\nprocess.stdout.write(JSON.stringify(out));"
    return json.loads(subprocess.run([NODE, "-e", script], capture_output=True,
                                     text=True, check=True).stdout)


node = pytest.mark.skipif(NODE is None, reason="node not installed")


@node
def test_return_counts_only_after_the_first_second():
    assert _run("A.show(5000); key('Enter', 5000); key('Enter', 5999); key('Enter', 6000);"
                ) == [False, False, True]


@node
def test_a_password_still_being_typed_does_not_press_it():
    # Each letter starts the second again; its Return comes right after.
    assert _run("A.show(0); key('a', 900); key('b', 1700); key('Enter', 1900);"
                "key('Enter', 2700);") == [False, False, False, True]


@node
def test_letters_after_the_button_was_ready_make_it_wait_again():
    assert _run("A.show(0); key('a', 3000); key('Enter', 3300); key('Enter', 4000);"
                ) == [False, False, True]


@node
def test_a_return_held_down_never_presses_it():
    assert _run("A.show(0); for (let t = 100; t < 5000; t += 50) key('Enter', t, true);"
                "out.length = 0; key('Enter', 5400); key('Enter', 5950);") == [False, True]


@node
def test_a_click_in_the_first_second_does_not_count_and_starts_it_again():
    assert _run("A.show(0); A.mouse(600); out.push(A.ready(1200), A.ready(1600));"
                "A.mouse(1700); out.push(A.ready(1700));") == [False, True, True]


@node
def test_nothing_happens_while_it_is_not_shown():
    assert _run("key('Enter', 9000); A.show(0); A.hide(); key('Enter', 9000);"
                "out.push(A.shown());") == [False, False, False]


def test_the_sentence_is_a_notice_and_faults_stay_red():
    lost = PAGE.split('m.type === "mac_lost"')[1].split('m.type === "mac_back"')[0]
    assert "\"The Mac's screen changed after a sign-in or sign-out.\"" in lost
    assert '" Click Reconnect to go on."' in lost
    assert '"Somebody signed in at this Mac."' in lost          # a certain other person
    assert 'm.signed_in && !m.silent ? "note" : "err"' in lost
    assert "showReconnect(!(readOnly || trying));" in lost       # not for somebody who only watches
    red, note = (re.search(rf"#topbar\.{k} {{ background: rgba\((\d+),(\d+),(\d+)", PAGE)
                 for k in ("err", "note"))
    assert int(red[1]) > int(red[3]) and int(note[1]) < int(note[3])


def test_the_button_goes_whenever_there_is_nothing_to_reconnect():
    for text in ('holdStatus("The connection was lost.', 'holdStatus(m.text || "The session has ended."',
                 'holdStatus("The Mac is back.', 'holdStatus("This viewer link'):
        for before in PAGE.split(text)[:-1]:
            assert "showReconnect(false);" in before[-160:], text
