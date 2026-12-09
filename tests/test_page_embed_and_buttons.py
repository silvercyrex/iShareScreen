"""HPG fork: inside the status page (?embed=1) the page offers no Displays
picker (new tabs get no settings and the sandbox blocks popups), and the back
and forward mouse buttons are not sent to the Mac (upstream sent a middle click)."""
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


def _handler(event: str) -> str:
    m = re.search(r'canvas\.addEventListener\("%s", \(e\) => \{(.*?)\n  \}\);' % event,
                  PAGE, re.S)
    assert m, event
    return m.group(1)


def test_embedded_page_never_shows_the_displays_picker():
    assert 'const EMBEDDED = new URLSearchParams(location.search).get("embed") === "1";' in PAGE
    m = re.search(r"function setupDisplayPicker\(rects\) \{\n(.*?)\n  \}", PAGE, re.S)
    assert m
    first = m.group(1)
    assert first.startswith("  if (EMBEDDED || DISPLAY_IDX != null")
    assert 'dispSel.style.display = "none";' in first
    assert 'openAllBtn.style.display = "none";' in first


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_button_bits():
    m = re.search(r"// BUTTONBIT-BEGIN(.*?)// BUTTONBIT-END", PAGE, re.S)
    assert m
    script = m.group(1) + "\nprocess.stdout.write(JSON.stringify([0,1,2,3,4,5].map(buttonBit)));"
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True)
    # left, middle, right in Apple's order; back, forward and beyond send nothing.
    assert json.loads(out.stdout) == [1, 4, 2, 0, 0, 0]


def test_side_buttons_are_dropped_before_anything_is_sent():
    for event in ("mousedown", "mouseup"):
        body = _handler(event)
        guard = body.index("if (!buttonBit(e.button)) return;")
        assert body.index("e.preventDefault();") < guard   # no back navigation either
        assert guard < body.index("send(")
        if event == "mouseup":
            assert guard < body.index("latch.mouseUp()")
