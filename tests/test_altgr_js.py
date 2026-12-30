"""HPG fork: the viewer page keeps Windows' made-up Ctrl of AltGr away from
the Mac (runs the page's own JS in node)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[1] / "src/isharescreen/frontend/wt/static/index.html"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _run(steps: str) -> list:
    m = re.search(r"// ALTGR-BEGIN.*?// ALTGR-END", PAGE.read_text(), re.S)
    assert m, "ALTGR block not found in index.html"
    script = m.group(0) + """
const ev = [];
const A = makeAltGr(() => ev.push("ctrl down"));
const ask = (up) => (code, t, repeat) => {
  if (!A[up ? "keyup" : "keydown"]({code, timeStamp: t, repeat: !!repeat})) ev.push(code + (up ? " up" : ""));
};
const down = ask(false), up = ask(true);
(async () => {""" + steps + """
process.stdout.write(JSON.stringify(ev)); process.exit(0); })();"""
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_altgr_sends_no_ctrl_and_no_alt():
    assert _run("""down("ControlLeft", 0); down("AltRight", 1); down("KeyQ", 90); up("KeyQ", 120);
        down("ControlLeft", 130, true); down("AltRight", 130, true);
        up("ControlLeft", 150); up("AltRight", 151); down("KeyE", 200);""") == ["KeyQ", "KeyQ up", "KeyE"]


def test_real_ctrl_goes_out_before_the_next_key():
    assert _run("""down("ControlLeft", 0); down("KeyC", 10); up("KeyC", 20); up("ControlLeft", 30);""") == [
        "ctrl down", "KeyC", "KeyC up", "ControlLeft up"]


def test_real_ctrl_alone_goes_out_after_a_moment():
    assert _run("""down("ControlLeft", 0); await new Promise(r => setTimeout(r, 90)); up("ControlLeft", 90);""") == [
        "ctrl down", "ControlLeft up"]


def test_a_short_ctrl_tap_is_not_lost():
    assert _run("""down("ControlLeft", 0); up("ControlLeft", 20);""") == ["ctrl down", "ControlLeft up"]


def test_ctrl_then_right_alt_by_hand_stays_both():
    assert _run("""down("ControlLeft", 0); down("AltRight", 80);""") == ["ctrl down", "AltRight"]


def test_a_click_sends_the_waiting_ctrl():
    assert _run("""down("ControlLeft", 0); A.flush(); ev.push("click");""") == ["ctrl down", "click"]


def test_characters_beyond_latin_1_use_unicode_keysyms():
    m = re.search(r"const IS_MAC_VIEWER = .*?\nfunction keysymFromEvent\(e\) \{.*?\n\}\n", PAGE.read_text(), re.S)
    assert m
    script = ("Object.defineProperty(globalThis, 'navigator', {value: {platform: 'Win32'}});" + m.group(0)
              + "process.stdout.write(JSON.stringify(['@','é','€','œ','F1','AltGraph','Dead']"
              ".map(key => keysymFromEvent({key, code: 'KeyQ'}))));")
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == [0x40, 0xe9, 0x010020ac, 0x01000153, 0xffbe, 0, 0]
