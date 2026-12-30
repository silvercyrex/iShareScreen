# viewer.py ARGS : the Windows client (iss ARGS), but while the file "break" lies next to this script it hears
# nothing from the Mac, as when the network is gone. For BREAK.cmd and LONGBREAK.cmd
# on a virtual PC, where pulling the network would cut the tester off too. No administrator needed.
import os, sys, time
from isharescreen.proxy import session as S
FLAG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "break"); st = {"t": 0.0, "v": False}
def broken():
    now = time.monotonic()
    if now - st["t"] > .05:
        st["t"] = now
        st["v"] = os.path.exists(FLAG)
    return st["v"]
class Media:
    def __init__(self, k): self._k = k
    def __getattr__(self, n): return getattr(self._k, n)
    def recvfrom(self, n):
        while True:                      # what arrives during the break is thrown away
            d = self._k.recvfrom(n)
            if not broken(): return d
class Control:
    def __init__(self, k): self._k = k
    def __getattr__(self, n): return getattr(self._k, n)
    def recv(self, n):
        if broken(): time.sleep(.2); raise TimeoutError
        return self._k.recv(n)
_rx, _bind = S.Session._tcp_rx_loop, S.Session._bind_udp
def rx(self):
    if self._negotiation is not None: object.__setattr__(self._negotiation, "sock", Control(self._negotiation.sock))
    return _rx(self)
S.Session._tcp_rx_loop = rx
S.Session._bind_udp = staticmethod(lambda *a, **k: Media(_bind(*a, **k)))
if __name__ == "__main__":
    if os.path.exists(FLAG): os.remove(FLAG)
    from isharescreen.cli import main
    sys.exit(main())
