import logging,sys;logging.basicConfig(level=20,stream=sys.stdout)
# Real bridge + real page, stand-in Mac. PYTHONPATH picks the version.
# Commands on stdin: lose | quit.   Mac: 3 s to connect, first picture 3 s later.
import sys, threading, time, re, os
from isharescreen.frontend.wt import server as W
from isharescreen.proxy.session import SessionConfig
raw = open(sys.argv[2], "rb").read()
NALS = [n.rstrip(b"\x00") for n in re.split(rb"\x00\x00\x01", raw)[1:]]
SPS = next(n for n in NALS if n[0] & 31 == 7); PPS = next(n for n in NALS if n[0] & 31 == 8)
AUS = [b"\x00\x00\x00\x01" + n for n in NALS if n[0] & 31 in (1, 5)]   # one slice per picture
cur = []; STATE = {'other': False}
class Fake:
    hw_accel = "fake"; packet_stats = (1000, 0); last_publish_age_s = 0.0
    canvas_dims = (1280, 720); num_tiles = 1; display_rects = []; display_content_rect = None
    is_connected = True; udp_rcvbuf = 0; rctl_bwe_kbps = 0; last_au_rx_t = 0.0
    def __init__(self, cfg): self.cfg = cfg; self.cb = None; self.stop = False; cur.append(self)
    def connect(self):
        from isharescreen.proxy.protocol import negotiation as N
        print("mac: connecting", flush=True); time.sleep(3)
        if STATE["other"] and getattr(self.cfg, "refuse_occupied", False): raise N.SessionOccupied("occupied")
        self.prompt_seen = STATE["other"]; self.shown_user = "Ann" if STATE["other"] else ""; self.sign_in_armed = getattr(self.cfg, "stop_on_sign_in", False) and not self.prompt_seen; print("mac: connected", flush=True)
        threading.Thread(target=self.play, daemon=True).start()
    def play(self):
        time.sleep(3); print("mac: first picture %s" % time.strftime("%H:%M:%S"), flush=True)
        while not self.stop:
            for a in AUS:
                if self.stop: return
                if self.cb: self.cb(0, 0, a)
                time.sleep(0.1)
    def set_video_au_callback(self, f): self.cb = f
    def video_params(self): return (SPS, {0: PPS})
    _lost_pkts = 0; idle = False
    def video_socket_drops(self): return 0
    # sign-in side: OTHER = somebody else is signed in at the stand-in Mac
    sign_in_held = False; prompt_seen = False; sign_in_armed = False; sic = None
    def set_sign_in_callback(self, f): self.sic = f
    def close(self): self.stop = True
    def get_frame(self, t): return None
    def __getattr__(self, n):
        if n.startswith("__"): raise AttributeError(n)
        return lambda *a, **k: None
class Inp:
    def key_event(self, d, ks): print('KEY %s %#x' % ('down' if d else 'up', ks), flush=True)
    def __getattr__(self, n): return lambda *a, **k: None
Fake.input = Inp()
W.Session = Fake
def cmds():
    for l in sys.stdin:
        if l.strip() == "signin":
            STATE["other"] = True; s = cur[-1]; print("mac: somebody signed in", flush=True)
            if s.sign_in_armed: s.sign_in_held = True; s.sign_in_why = "the Mac said so"; s.sic("the Mac said so")
        if l.strip() == "signout":      # Dec 29: the login account itself signs out; the connection stays, only the video stops
            s = cur[-1]; s.stop = True; print("mac: the account at the screen signed out", flush=True)
            if s.sign_in_armed: s.sign_in_held = True; s.sign_in_why = "the video stopped"; s.sic("the video stopped")
        if l.strip() == "lose":
            STATE["other"] = False; cur[-1].stop = True; cur[-1].is_connected = False; print("mac: closed the connection", flush=True)
threading.Thread(target=cmds, daemon=True).start()
sys.exit(W.run(SessionConfig(host="127.0.0.1", username="x", password="y"), port=int(sys.argv[1]), **eval(os.environ.get("OPTS", "{}"))))
