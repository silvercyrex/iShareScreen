"""HPG fork: --mac-relay and the launcher stop."""
from __future__ import annotations

import io

import pytest

from isharescreen.cli import _build_session_config, _make_parser, _parse_relay


def _config(monkeypatch, argv, stdin=""):
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    return _build_session_config(_make_parser().parse_args(argv))


def test_parse_relay():
    assert _parse_relay("127.0.0.1:15900") == ("127.0.0.1", 15900)
    for bad in ("127.0.0.1", ":15900", "127.0.0.1:x", "127.0.0.1:65535"):
        with pytest.raises(SystemExit):
            _parse_relay(bad)


def test_mac_relay_config(monkeypatch):
    cfg = _config(monkeypatch, ["--mac-relay", "127.0.0.1:15900", "-u", "admin",
                                "--password-stdin"], "pw\n")
    assert (cfg.host, cfg.port) == ("127.0.0.1", 15900)
    assert cfg.udp_bind_host == "127.0.0.1" and cfg.udp_local_any_port
    # the Mac's ports, seen through the relay: UDP P and P+1
    assert (cfg.udp_ctrl_port or cfg.port, cfg.udp_video_port or cfg.port + 1) == (15900, 15901)


def test_a_password_is_required(monkeypatch):
    with pytest.raises(SystemExit):
        _config(monkeypatch, ["--host", "mac", "-u", "admin"])


def test_app_mode_is_gone():
    for argv in (["--app"], ["--app-browser", "x"]):
        with pytest.raises(SystemExit):
            _make_parser().parse_args(argv)


def test_password_not_in_config_repr(monkeypatch):
    cfg = _config(monkeypatch, ["--host", "mac", "-u", "admin", "--password-stdin"],
                  "s3cret-pw\n")
    assert "s3cret-pw" not in repr(cfg)


def test_entry_routes_mac_relay_to_the_cli(monkeypatch):
    import isharescreen.cli as cli
    from isharescreen.tui import entry
    called = []
    monkeypatch.setattr(cli, "main", lambda: called.append(True) or 0)
    for argv in (["--mac-relay", "127.0.0.1:15900", "-u", "a"],
                 ["--mac-relay=127.0.0.1:15900", "-u", "a"]):
        monkeypatch.setattr("sys.argv", ["iss"] + argv)
        assert entry.main() == 0
    assert called == [True, True]


def test_stdin_close_stops():
    import io
    from isharescreen.frontend.wt.hpg import watch_stdin_close
    calls = []
    watch_stdin_close(io.BytesIO(b"anything\nmore"), lambda: calls.append(1))
    assert calls == [1]
