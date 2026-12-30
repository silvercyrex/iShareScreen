"""HPG fork: two different Macs at once through one gateway address, one
viewer process each (--shared-udp-ports). Whatever happens to the second, the
first must not lose or receive a single foreign packet.

The Macs are stand-ins on 127.0.0.2 and 127.0.0.3 that stream numbered packets
to the viewer's fixed port, as a Mac does. The viewer side is the real socket
set-up and the real reader loop, in processes of their own.
"""
from __future__ import annotations

import errno
import multiprocessing as mp
import os
import signal
import socket
import struct
import sys
import threading
import time

import pytest

from isharescreen.proxy.session import Session, SessionConfig

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux socket semantics")
GATEWAY, MAC_A, MAC_B = "127.0.0.1", "127.0.0.2", "127.0.0.3"
SIZE = 1200


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind((GATEWAY, 0))
        return s.getsockname()[1]


class Mac:
    """Streams numbered packets to the gateway, whether anybody listens or not."""

    def __init__(self, ip: str, tag: bytes, port: int, pps: int = 2000) -> None:
        self.tag, self.sent, self._dst, self._pps = tag, 0, (GATEWAY, port), pps
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((ip, port))
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def start(self) -> "Mac":
        self._t.start()
        return self

    def _run(self) -> None:
        t0 = time.monotonic()
        while not self._stop.is_set():
            while self.sent < (time.monotonic() - t0) * self._pps:
                pkt = self.tag + struct.pack(">I", self.sent)
                self.sock.sendto(pkt.ljust(SIZE, b"."), self._dst)
                self.sent += 1
            time.sleep(0.002)

    def stop(self) -> None:
        self._stop.set()
        if self._t.is_alive():
            self._t.join()
        self.sock.close()


def _viewer(mac_ip: str, port: int, conn) -> None:
    """One viewer process: sends what it got when asked."""
    s = Session(SessionConfig(host=mac_ip, username="x", password="y", port=port))
    s._sock_video = Session._bind_udp(GATEWAY, port, (mac_ip, port))
    threading.Thread(target=s._video_drain_loop, daemon=True).start()
    conn.send("up")
    tags: dict = {}
    nums = []
    while True:
        try:
            pkt = s._video_q.get(timeout=0.05)[0]
            tags[pkt[:1]] = tags.get(pkt[:1], 0) + 1
            nums.append(struct.unpack(">I", pkt[1:5])[0])
        except Exception:
            pass
        if conn.poll():
            conn.recv()
            conn.send((tags, nums[0] if nums else None, nums[-1] if nums else None, len(nums)))
            return


class Viewer:
    def __init__(self, mac_ip: str, port: int) -> None:
        ctx = mp.get_context("spawn")
        self.conn, child = ctx.Pipe()
        self.p = ctx.Process(target=_viewer, args=(mac_ip, port, child), daemon=True)
        self.p.start()
        assert self.conn.poll(20) and self.conn.recv() == "up"

    def result(self):
        self.conn.send("stop")
        assert self.conn.poll(20)
        r = self.conn.recv()
        self.p.join(5)
        return r

    def signal(self, sig) -> None:
        os.kill(self.p.pid, sig)

    def kill(self) -> None:
        self.p.kill()
        self.p.join(5)


def _only(tag: bytes, result) -> None:
    tags, first, last, n = result
    assert set(tags) == {tag}, f"foreign packets: {tags}"
    assert n == last - first + 1, f"lost {last - first + 1 - n} of {last - first + 1}"
    assert n > 500


@pytest.fixture
def two():
    port = _free_port()
    a, b = Mac(MAC_A, b"A", port), Mac(MAC_B, b"B", port)
    va = Viewer(MAC_A, port)
    a.start()
    yield port, a, b, va
    for m in (a, b):
        m.stop()
    if va.p.is_alive():
        va.kill()


def test_both_run_side_by_side(two):
    port, _a, b, va = two
    vb = Viewer(MAC_B, port)
    b.start()
    time.sleep(1.5)
    _only(b"B", vb.result())
    _only(b"A", va.result())


def test_first_is_untouched_when_the_second_hangs(two):
    port, _a, b, va = two
    vb = Viewer(MAC_B, port)
    vb.signal(signal.SIGSTOP)           # reads nothing any more; its buffer fills
    b._pps = 20000
    b.start()
    time.sleep(2)
    _only(b"A", va.result())
    vb.kill()


def test_first_is_untouched_when_the_second_dies_and_its_mac_goes_on(two):
    port, _a, b, va = two
    vb = Viewer(MAC_B, port)
    b.start()
    time.sleep(0.5)
    vb.kill()
    time.sleep(1)                       # B's Mac still streams, nobody listens
    vb = Viewer(MAC_B, port)            # and somebody opens B again
    time.sleep(0.5)
    _only(b"B", vb.result())
    _only(b"A", va.result())


def test_first_is_untouched_while_the_second_comes_and_goes(two):
    port, _a, b, va = two
    b.start()
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        Session._bind_udp(GATEWAY, port, (MAC_B, port)).close()
    _only(b"A", va.result())


def test_a_new_socket_holds_nothing_from_another_mac():
    """Between bind and connect a socket takes packets from anybody, e.g. from
    a Mac whose viewer has just ended. They must not count as this Mac's."""
    port = _free_port()
    stray = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    stray.bind((MAC_B, port))
    real_bind = socket.socket.bind

    class Sock(socket.socket):
        def bind(self, addr):
            real_bind(self, addr)
            for _ in range(5):
                stray.sendto(b"B" * 100, (GATEWAY, port))

    import isharescreen.proxy.session as mod
    orig, mod.socket.socket = mod.socket.socket, Sock
    try:
        s = Session._bind_udp(GATEWAY, port, (MAC_A, port))
    finally:
        mod.socket.socket = orig
    s.setblocking(False)
    try:
        with pytest.raises(BlockingIOError):
            s.recvfrom(100)
    finally:
        s.close()
        stray.close()


@pytest.mark.parametrize("loop,sock", [("_video_drain_loop", "_sock_video"),
                                       ("_ctrl_drain_loop", "_sock_ctrl")])
def test_reader_survives_a_network_that_is_gone_for_a_moment(loop, sock):
    """A connected UDP socket reports ICMP errors ("no route to host") on the
    next read. That is not the end: the Mac may be back a second later."""
    s = Session(SessionConfig(host=MAC_A, username="x", password="y"))
    after = threading.Event()

    class Flaky:
        n = 0

        def settimeout(self, _t): ...

        def recvfrom(self, _n):
            self.n += 1
            if self.n in (1, 2):
                raise OSError(errno.EHOSTUNREACH if self.n == 1 else errno.ENETUNREACH, "gone")
            if self.n == 3:
                return b"\x80" + b"x" * 40, (MAC_A, 5901)
            after.set()
            s._stop_evt.set()
            raise socket.timeout

    setattr(s, sock, Flaky())
    t = threading.Thread(target=getattr(s, loop), daemon=True)
    t.start()
    t.join(3)
    assert after.is_set(), "the reader gave up"


def _mint(cache: str, gate, out) -> None:
    from pathlib import Path
    from isharescreen.frontend.wt.cert import write_cert
    gate.wait()
    try:
        c, k, sha = write_cert(Path(cache))
        import hashlib
        import ssl
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(str(c), str(k))
        der = ssl.PEM_cert_to_DER_cert(Path(c).read_text())
        out.put("ok" if hashlib.sha256(der).hexdigest() == sha else "announces another certificate")
    except Exception as e:  # noqa: BLE001
        out.put(f"{type(e).__name__}: {e}")


def test_sessions_that_start_together_agree_on_the_certificate(tmp_path):
    ctx = mp.get_context("fork")
    for i in range(12):
        gate, out = ctx.Event(), ctx.Queue()
        ps = [ctx.Process(target=_mint, args=(str(tmp_path / str(i)), gate, out)) for _ in range(6)]
        for p in ps:
            p.start()
        time.sleep(0.05)
        gate.set()
        got = [out.get(timeout=20) for _ in ps]
        for p in ps:
            p.join()
        assert got == ["ok"] * len(ps), f"round {i}: {got}"


def test_a_key_that_does_not_fit_the_certificate_is_replaced(tmp_path):
    import ssl
    from isharescreen.frontend.wt.cert import make_self_signed, write_cert
    write_cert(tmp_path)
    (tmp_path / "wt.key").write_bytes(make_self_signed("x")[1])
    c, k, _ = write_cert(tmp_path)
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(str(c), str(k))
