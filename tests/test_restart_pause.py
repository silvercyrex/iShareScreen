"""HPG fork: the pause before a restart counts from the end of the old
connection: none is left when Reconnect is clicked long after a stop."""
from __future__ import annotations

import pytest

from isharescreen.frontend.wt import server
from isharescreen.frontend.wt.server import WebTransportBridge

from test_auto_reconnect import bridge  # noqa: F401


@pytest.mark.parametrize("closed_ago, waits", [(None, []), (60.0, []), (0.2, [0.3]), (0.0, [0.5])])
def test_only_what_is_left_of_the_pause(bridge, monkeypatch, closed_ago, waits):  # noqa: F811
    slept = []
    monkeypatch.setattr(server.time, "sleep", slept.append)
    monkeypatch.setattr(bridge, "_start_session_thread", lambda: bridge.calls.append("start"))
    if closed_ago is not None:
        bridge._torn_down_t = bridge.clock[0] - closed_ago
    WebTransportBridge._restart_session(bridge, "x")
    assert slept == pytest.approx(waits)
    assert bridge.calls == ["teardown", "start"]
    assert not bridge._reconnect_pending
