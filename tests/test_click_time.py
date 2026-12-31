"""HPG fork: every pointer event tells the Mac when it happened."""
from __future__ import annotations

import struct
import types

from Crypto.Cipher import AES

from isharescreen.proxy import input as inp

KEY = bytes(range(16))


def _plain(msg: bytes) -> bytes:
    assert len(msg) == 18 and msg[:2] == b"\x10\x00"
    return AES.new(KEY, AES.MODE_ECB).decrypt(msg[2:])


def _time_ns(plain: bytes) -> int:
    low, high = struct.unpack(">II", plain[2:10])
    return low | high << 32


def test_the_time_is_lower_half_first_and_the_rest_is_unchanged():
    t = 0x0001_2345_89AB_CDEF
    p = _plain(inp._build_msg10_pointer(KEY, 1, 940, 981, t))
    assert p[:2] == b"\0\0" and p[2:6] == bytes.fromhex("89abcdef")
    assert _time_ns(p) == t
    assert p[10] == 0xFF and p[11] == 1 and struct.unpack(">HH", p[12:]) == (940, 981)


def test_press_release_move_and_wheel_all_carry_the_clock(monkeypatch):
    now = [5 << 32]                      # crosses into the upper half below
    monkeypatch.setattr(inp.time, "monotonic_ns", lambda: now[0])
    c = inp.InputController(None, types.SimpleNamespace(cbc_key=KEY),
                            server_width=1920, server_height=1080)
    sent = []
    c._send = sent.append
    for buttons, step in ((1, 0), (0, 80_000_000), (1, 3_000_000_000), (0, 80_000_000)):
        now[0] += step
        c.pointer_event(buttons, 10, 10)
    times = [_time_ns(_plain(m)) for m in sent]
    assert [b - a for a, b in zip(times, times[1:])] == [80_000_000, 3_000_000_000, 80_000_000]
    now[0] += 7
    c.scroll_event(10, 10, 0, 1)
    assert _time_ns(_plain(sent[-1])) == now[0]
