#!/usr/bin/env python3
"""Small viewer without a window, to load a bridge: connects over WebTransport as
the page does (one stream), checks the certificate by its SHA-256, decodes every
picture in software and tells the bridge its numbers, so the bridge's own
"browser[...]: decode=" lines appear. Needs only what iss needs (aioquic, av).

  python3 viewer.py SECONDS [NAME]     and ONE line of JSON on stdin:
  {"udp_port": 4433, "cert_sha256": "...", "token": "..."}      the bridge's "ready" line fits
  {"udp_port": 4433, "cert_sha256": "...", "ticket": "...", "bind": "10.0.0.1"}   with a ticket
Prints every 5 s:  viewer NAME: TIME decode=48.0 fps in=21.0 Mbit/s keyframes=1 errors=0 waiting=0 cpu=30%"""
import asyncio, hashlib, json, queue, ssl, sys, threading, time
import av
from aioquic.asyncio.client import connect
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.h3.connection import H3_ALPN, H3Connection
from aioquic.h3.events import HeadersReceived, WebTransportStreamDataReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import ProtocolNegotiated, ConnectionTerminated
from cryptography.hazmat.primitives import serialization

class Viewer(QuicConnectionProtocol):
    def __init__(self, *a, **k):
        super().__init__(*a, **k); self.h3 = None; self.ok = asyncio.Event(); self.gone = asyncio.Event(); self.buf = bytearray(); self.q = queue.Queue(); self.n = dict(dec=0, bytes=0, key=0, err=0, skip=0); self.size = (0, 0); self.lum = (0.0, 0.0); self.need_key = True; self.ask = False
    def quic_event_received(self, e):
        if isinstance(e, ProtocolNegotiated): self.h3 = H3Connection(self._quic, enable_webtransport=True)
        if isinstance(e, ConnectionTerminated): print("viewer: connection ended:", e.reason_phrase or e.error_code, flush=True); self.gone.set()
        for h in self.h3.handle_event(e) if self.h3 else ():
            if isinstance(h, HeadersReceived) and dict(h.headers).get(b":status") == b"200": self.ok.set()
            elif isinstance(h, WebTransportStreamDataReceived) and h.stream_id % 4 == 3: self.n["bytes"] += len(h.data); self.buf += h.data; self.cut()
    def cut(self):
        b, p = self.buf, 0
        while len(b) - p >= 4:
            l = int.from_bytes(b[p:p + 4], "big")
            if len(b) - p - 4 < l: break
            if b[p + 4] in (0, 1): self.q.put((b[p + 4], bytes(b[p + 18:p + 4 + l])))
            p += 4 + l
        del b[:p]
    def decode(self):
        c = None
        while True:
            key, au = self.q.get()
            if key: c = av.CodecContext.create("h264", "r"); c.thread_count = 1; self.need_key = False; self.n["key"] += 1
            if self.need_key: self.n["skip"] += 1; continue
            try:
                for f in c.decode(av.Packet(au)):
                    self.n["dec"] += 1; self.size = (f.width, f.height)
                    if self.n["dec"] % 48 == 1: g = f.to_ndarray(format="gray")[::64, ::64]; self.lum = (float(g.mean()), float(g.std()))
            except av.error.FFmpegError: self.n["err"] += 1; self.need_key = True; self.ask = True
    async def go(self, auth, host, want, secs, name):
        got = hashlib.sha256(self._quic.tls._peer_certificate.public_bytes(serialization.Encoding.DER)).hexdigest()
        if got != want: raise SystemExit(f"viewer {name}: WRONG certificate {got}")
        s = self._quic.get_next_available_stream_id(); self.h3.send_headers(s, [(b":method", b"CONNECT"), (b":scheme", b"https"), (b":authority", host.encode()), (b":path", b"/wt?transport=single"), (b":protocol", b"webtransport")]); self.transmit()
        await asyncio.wait_for(self.ok.wait(), 10); st = self.h3.create_webtransport_stream(s)
        def say(o): self._quic.send_stream_data(st, (json.dumps(o) + "\n").encode()); self.transmit()
        say(auth); threading.Thread(target=self.decode, daemon=True).start(); last, cpu, t0, end, i = dict(self.n), time.process_time(), time.monotonic(), time.monotonic() + secs, 0; five = (dict(self.n), cpu, t0)
        while time.monotonic() < end and not self.gone.is_set():
            await asyncio.sleep(1); now = time.monotonic(); n = dict(self.n); d = now - t0; i += 1
            if self.ask: self.ask = False; say({"type": "keyframe"})
            say({"type": "stats", "decode_fps": round((n["dec"] - last["dec"]) / d, 1), "stream_fps": round((n["dec"] - last["dec"]) / d, 1), "mbps": round((n["bytes"] - last["bytes"]) * 8e-6 / d, 2), "decoder_queue": self.q.qsize(), "decoder_errored": 0, "decoder_error": "", "video_decode_err": n["err"], "total_mb": round(n["bytes"] / 1048576, 1), "total_streams": n["dec"],
                 "canvas_w": self.size[0], "canvas_h": self.size[1], "raw_dy": 0, "pixel_mean": round(self.lum[0], 1), "pixel_std": round(self.lum[1], 1), "gray_frac": 0, "audio_state": "none", "audio_ctx": "none", "audio_packets": 0, "audio_frames": 0, "audio_decode_err": 0, "audio_submit_err": 0}); last, t0 = n, now
            if i % 5 == 0:
                o, c0, t = five; d = now - t; c1 = time.process_time(); five = (n, c1, now)
                print(f"viewer {name}: {time.strftime('%H:%M:%S')} decode={(n['dec'] - o['dec']) / d:.1f} fps in={(n['bytes'] - o['bytes']) * 8e-6 / d:.1f} Mbit/s keyframes={n['key'] - o['key']} errors={n['err'] - o['err']} waiting={self.q.qsize()} cpu={100 * (c1 - c0) / d:.0f}%", flush=True)

async def main():
    secs, name = float(sys.argv[1]), (sys.argv[2:] or ["1"])[0]; j = json.loads(sys.stdin.readline()); host = j.get("bind") or "127.0.0.1"; host = "127.0.0.1" if host == "0.0.0.0" else host
    auth = {"type": "auth", "ticket": j["ticket"]} if j.get("ticket") else {"type": "auth", "token": j["token"]}
    cfg = QuicConfiguration(is_client=True, alpn_protocols=H3_ALPN, verify_mode=ssl.CERT_NONE, max_datagram_frame_size=65536, max_data=1 << 26, max_stream_data=1 << 25)
    async with connect(host, j["udp_port"], configuration=cfg, create_protocol=Viewer) as v: await v.go(auth, host, j["cert_sha256"].lower(), secs, name)
asyncio.run(main())
