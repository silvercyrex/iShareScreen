"""HPG fork: a late second click on the same spot is not a double-click."""
from __future__ import annotations

import pytest

from isharescreen.proxy import input as inp


@pytest.fixture
def mac(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(inp.time, "monotonic", lambda: now[0])
    c = inp.InputController(None, None, server_width=100, server_height=100)
    c.sent = []
    monkeypatch.setattr(inp, "build_pointer_event",
                        lambda buttons, x, y: (buttons, x, y))
    c._send = c.sent.append

    def click(x, y, after=0.0, button=1):
        now[0] += after
        c.pointer_event(button, x, y)
        now[0] += 0.05
        c.pointer_event(0, x, y)
    c.click = click
    return c


def test_a_late_second_click_leaves_the_spot_first(mac):
    mac.click(10, 10)
    mac.click(10, 10, after=3)
    assert mac.sent == [(1, 10, 10), (0, 10, 10),
                        (0, 9, 10), (0, 10, 10), (1, 10, 10), (0, 10, 10)]


def test_a_double_and_a_triple_click_stay_as_they_are(mac):
    for _ in range(3):
        mac.click(10, 10, after=0.2)
    assert mac.sent == [(1, 10, 10), (0, 10, 10)] * 3


def test_nothing_is_added_when_the_pointer_has_moved_anyway(mac):
    mac.click(10, 10)
    mac.pointer_event(0, 50, 50)
    mac.pointer_event(0, 10, 10)
    mac.click(10, 10, after=3)
    assert (0, 9, 10) not in mac.sent
    mac.click(20, 20, after=3)
    assert mac.sent[-2:] == [(1, 20, 20), (0, 20, 20)]


def test_at_the_edge_and_never_during_a_drag_or_by_the_wheel(mac):
    mac.click(0, 0)
    mac.click(0, 0, after=3)
    assert (0, 1, 0) in mac.sent
    mac.sent.clear()
    mac.pointer_event(1, 30, 30)
    mac.pointer_event(3, 30, 30)              # a second button while one is held
    mac.pointer_event(0, 30, 30)
    mac.scroll_event(30, 30, 0, 2)
    assert (0, 29, 30) not in mac.sent
