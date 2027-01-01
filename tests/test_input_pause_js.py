"""HPG fork: no key and no click reaches the Mac while its picture stands still
(runs the page's own JS in node)."""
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
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SHIFT, CTRL, CMD, A, Q = 0xFFE1, 0xFFE3, 0xFFEB, ord("a"), ord("q")


def _run(steps: str) -> list:
    block = re.search(r"// INPUTPAUSE-BEGIN.*?// INPUTPAUSE-END", PAGE, re.S).group(0)
    script = block + """
const out = [];
function put(m) { m = P.pass(m); if (m) out.push(m.type === "key" ? [m.down, m.keysym]
                                  : m.type === "mouse" ? ["m", m.buttons] : [m.type]); }
const P = makeInputPause(put);
const key = (down, keysym) => put({type: "key", down, keysym});
const mouse = (buttons) => put({type: "mouse", buttons, x: 1, y: 2});
""" + steps + "\nprocess.stdout.write(JSON.stringify(out));"
    return json.loads(subprocess.run([NODE, "-e", script], capture_output=True,
                                     text=True, check=True).stdout)


def test_everything_passes_unchanged_while_the_picture_moves():
    assert _run(f"key(true,{A}); key(false,{A}); mouse(1); mouse(0); put({{type:'scroll'}})"
                ) == [[True, A], [False, A], ["m", 1], ["m", 0], ["scroll"]]


def test_what_is_held_is_let_go_once_and_nothing_is_kept_for_later():
    r = _run(f"""key(true,{SHIFT}); mouse(1); P.set(true);
                 key(true,{A}); key(false,{A}); mouse(1); mouse(0); mouse(1); mouse(0);
                 put({{type:'scroll'}}); put({{type:'clipboard'}}); P.set(false);""")
    assert r == [[True, SHIFT], ["m", 1], [False, SHIFT], ["m", 0], [False, A]]


def test_a_button_or_key_held_across_the_end_must_be_pressed_again():
    r = _run(f"""P.set(true); mouse(1); key(true,{A}); P.set(false);
                 mouse(1); key(true,{A}); mouse(0); key(false,{A}); mouse(1); key(true,{A});""")
    assert r == [["m", 0], ["m", 0], [False, A], ["m", 1], [True, A]]


def test_a_letter_does_not_arrive_without_its_command_key():
    r = _run(f"P.set(true); key(true,{CMD}); P.set(false); key(true,{Q}); key(false,{Q}); "
             f"key(false,{CMD}); key(true,{Q});")
    assert r == [[False, Q], [False, CMD], [True, Q]]


def test_the_page_pauses_only_when_the_picture_is_known_to_stand():
    stop = PAGE.split("const stop = ")[1].split(";")[0]
    assert stop == ("stalled || full.late(now) || decodeStalled() || "
                    "(resyncSince && now - resyncSince > 1000)")
    assert "obj = inputPause.pass(obj);" in PAGE.split("async function send(obj)")[1][:300]
    move = PAGE.split("function sendPendingMove()")[1][:900]
    assert "inputPause.pass(" in move            # moves go around send()
