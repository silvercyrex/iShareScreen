#!/usr/bin/env python3
"""Stand-in for a Mac, to load a gateway: starts the real viewer bridge with the
arguments of `iss`. For every Mac but STANDIN_HOST (default 127.0.0.2) it IS iss,
unchanged. For STANDIN_HOST only the login and media negotiation are imitated; the
picture then really arrives: a 1080p H.264 stream, encrypted (SRTP), in UDP packets
from STANDIN_HOST:5901, sent by a process of its own. Reading, decrypting, putting
frames together, the keyframe check and sending to browsers are the bridge's own code.

  python3 iss_standin.py --host 127.0.0.2 -u x --password-stdin ... (any password)
  STANDIN_MBIT=21   video rate    STANDIN_FPS=48   pictures a second
  STANDIN_REPORT=5  a line on stderr every so many seconds ("standin-load: ...")
  STANDIN_CACHE=/tmp   the made-up film is encoded once (about 20 s) and kept there
Needs only what iss needs. No Mac is contacted. Not for the live gateway."""
import os, socket, struct, subprocess, sys, threading, time
HOST = os.environ.get("STANDIN_HOST", "127.0.0.2"); MBIT = float(os.environ.get("STANDIN_MBIT", "21")); FPS = int(os.environ.get("STANDIN_FPS", "48"))
W, H, SECS, SSRC = 1920, 1080, 6, 0x51A4D100
FILM = os.path.join(os.environ.get("STANDIN_CACHE", "/tmp"), f"standin-{W}x{H}-{FPS}fps-{MBIT:g}mbit.h264")

def film():
    """Moving, noisy picture like waves; one slice per picture, first one a keyframe."""
    if os.path.exists(FILM): return
    import av, numpy as np
    tmp = f"{FILM}.{os.getpid()}"; c = av.open(tmp, "w", format="h264"); s = c.add_stream("libx264", rate=FPS); s.width, s.height, s.pix_fmt = W, H, "yuv420p"
    s.bit_rate = int(MBIT * 1e6); s.thread_count = 4
    s.options = {"preset": "veryfast", "tune": "zerolatency", "x264-params": f"slices=1:sliced-threads=0:keyint={FPS*SECS}:min-keyint={FPS*SECS}:scenecut=0:bframes=0:ref=1:nal-hrd=cbr:vbv-maxrate={int(MBIT*1e3)}:vbv-bufsize={int(MBIT*1e3/4)}"}
    r = np.random.default_rng(1); big = r.integers(0, 255, (H // 4 + 200, W // 4 + 400), np.uint8); big = np.kron(big, np.ones((4, 4), np.uint8)); fine = r.integers(0, 40, (H + 64, W + 64), np.uint8)
    for i in range(FPS * SECS):
        y = (big[i % 400:i % 400 + H, (i * 3) % 1200:(i * 3) % 1200 + W] // 2 + fine[i * 7 % 64:i * 7 % 64 + H, i * 5 % 64:i * 5 % 64 + W])
        f = np.full((H * 3 // 2, W), 128, np.uint8); f[:H] = y
        for p in s.encode(av.VideoFrame.from_ndarray(f, format="yuv420p")): c.mux(p)
    for p in s.encode(): c.mux(p)
    c.close(); os.replace(tmp, FILM)

def send():
    """The sending side: keys on stdin, streams until killed or stdin closes."""
    import re
    from isharescreen.proxy.protocol.srtp import SRTPEncryptor, SRTCPDecryptor
    dst = (sys.argv[2], int(sys.argv[3])); vks, vkv = bytes.fromhex(sys.stdin.readline()), bytes.fromhex(sys.stdin.readline())
    nals = [n for n in re.split(rb"\x00\x00\x00?\x01", open(FILM, "rb").read())[1:]]
    sps = next(n for n in nals if n[0] & 31 == 7); pps = next(n for n in nals if n[0] & 31 == 8)
    aus = [n for n in nals if n[0] & 31 in (1, 5)]; assert aus[0][0] & 31 == 5
    cfg = b"\x92" + b"\0" * 8 + b"avc1" + b"\0" * 78 + b"avcC" + bytes([1, sps[1], sps[2], sps[3], 255, 0xE1]) + struct.pack(">H", len(sps)) + sps + b"\x01" + struct.pack(">H", len(pps)) + pps
    enc, dec = SRTPEncryptor.from_blob(vks, SSRC), SRTCPDecryptor.from_blob(vkv)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1); s.bind((HOST, 5901))
    want = threading.Event(); st = {"fir": 0}
    def listen():
        while True:
            try: d = s.recv(2048)
            except OSError: continue
            p = dec.unprotect(d) if len(d) > 20 else None
            while p and len(p) >= 4:
                if p[1] == 206 and p[0] & 31 in (1, 4): st["fir"] += 1; want.set()
                if p[1] == 192: want.set()
                p = p[4 * (struct.unpack(">H", p[2:4])[0] + 1):]
    threading.Thread(target=listen, daemon=True).start()
    threading.Thread(target=lambda: (sys.stdin.read(), os._exit(0)), daemon=True).start()
    def pkt(b, ts, m):
        enc._ts = ts
        try: s.sendto(enc.encrypt(b, pt=100, marker=m), dst)
        except OSError: pass
    i, n, t0, last_key = 0, 0, time.monotonic(), 0.0
    while True:
        now = time.monotonic()
        if want.is_set() and now - last_key > .5: want.clear(); i = 0
        au = aus[i]; ts = (n * 90000 // FPS) & 0xFFFFFFFF
        if i == 0: last_key = now; pkt(cfg, ts, False)
        if len(au) <= 1300: pkt(au, ts, True)
        else:
            body = au[1:]; parts = [body[k:k + 1300] for k in range(0, len(body), 1300)]
            for k, part in enumerate(parts): pkt(bytes([au[0] & 0xE0 | 28, (0x80 if k == 0 else 0) | (0x40 if k == len(parts) - 1 else 0) | au[0] & 31]) + part, ts, k == len(parts) - 1)
        i = (i + 1) % len(aus); n += 1; d = t0 + n / FPS - time.monotonic()
        if d > 0: time.sleep(d)

def imitate():
    from isharescreen.proxy import session as S
    from isharescreen.proxy.protocol import negotiation as N
    from isharescreen.proxy.protocol.enc1103 import StreamCipher
    from isharescreen.proxy.protocol.srtp import SRTPDecryptor
    real, real_look, real_warm = S.connect_and_negotiate, S.look_who_is_signed_in, S.warmup_tcp
    def fake(host, port, user, pw, **kw):
        if host != HOST: return real(host, port, user, pw, **kw)
        ours, theirs = socket.socketpair(); keys = N.random_negotiation_keys()
        def drain():
            while True:
                try:
                    if not theirs.recv(65536): break
                except OSError: break
            p.stdin.close(); p.wait()
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--send", "127.0.0.1", "5901"], stdin=subprocess.PIPE)
        p.stdin.write((keys.video_key_s.hex() + "\n" + keys.video_key_v.hex() + "\n").encode()); p.stdin.flush(); threading.Thread(target=drain, daemon=True).start()
        if kw.get("on_user"): kw["on_user"]("")
        k = os.urandom(16)
        return N.NegotiationResult(sock=ours, cipher=StreamCipher(os.urandom(36), ecb_key=k), keys=keys, ecb_key=k, server_width=W, server_height=H, canvas_width=W, canvas_height=H, canvas_tiles=1, video_decryptor=SRTPDecryptor.from_blob(keys.video_key_s))
    S.connect_and_negotiate = fake
    S.look_who_is_signed_in = lambda host, *a, **k: "" if host == HOST else real_look(host, *a, **k)
    S.warmup_tcp = lambda host, *a, **k: None if host == HOST else real_warm(host, *a, **k)

def report():
    """Every STANDIN_REPORT s: processor time of this bridge, pictures in, kernel drops, own losses. Works for a real Mac too."""
    every = float(os.environ.get("STANDIN_REPORT", "0"))
    if not every: return
    from isharescreen.proxy import session as S
    cur = []; init = S.Session.__init__
    def patched(self, *a, **k): init(self, *a, **k); cur[:] = [self]
    S.Session.__init__ = patched
    def run():
        c0, t0, b0, p0, l0, g0 = time.process_time(), time.monotonic(), 0, 0, 0, 0
        while True:
            time.sleep(every); c, t = time.process_time(), time.monotonic()
            if cur:
                s = cur[0]; b, p, l = s._rx_bytes_video, s._rx_pkts_video, s._lost_pkts
                if b < b0: b0 = p0 = l0 = 0
                print(f"standin-load: {time.strftime('%H:%M:%S')} host={s._config.host} cpu={100*(c-c0)/(t-t0):.0f}% in={(b-b0)*8e-6/(t-t0):.1f}Mbit/s packets={(p-p0)/(t-t0):.0f}/s lost={l-l0} kernel_drops={s.video_socket_drops()} queue_drops={s._video_q_dropped}", file=sys.stderr, flush=True); b0, p0, l0 = b, p, l
            c0, t0 = c, t
    threading.Thread(target=run, daemon=True).start()

if __name__ == "__main__":
    if sys.argv[1:2] == ["--send"]: send()
    if sys.argv[1:2] == ["--film"]: film(); print(FILM, os.path.getsize(FILM)); sys.exit()
    if any(a == HOST or a.endswith("=" + HOST) for a in sys.argv): film(); imitate()
    report()
    from isharescreen.cli import main
    sys.argv[0] = "iss"; sys.exit(main())
