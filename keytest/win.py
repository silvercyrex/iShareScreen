# win.py : real key events (SendInput), temporary keyboard layouts, pictures of ONE window. Keys go out only while the test window is in front.
import ctypes, time, os
from ctypes import wintypes as w
u = ctypes.WinDLL("user32", use_last_error=True); V = ctypes.c_void_p
try: u.SetProcessDpiAwarenessContext(V(-4))
except Exception: pass
class KI(ctypes.Structure): _fields_ = [("vk", w.WORD), ("scan", w.WORD), ("flags", w.DWORD), ("time", w.DWORD), ("extra", V)]
class MI(ctypes.Structure): _fields_ = [("x", w.LONG), ("y", w.LONG), ("data", w.DWORD), ("flags", w.DWORD), ("time", w.DWORD), ("extra", V)]
class U(ctypes.Union): _fields_ = [("ki", KI), ("mi", MI)]
class INPUT(ctypes.Structure): _fields_ = [("type", w.DWORD), ("u", U)]
for f, a, r in (("SendInput", [w.UINT, ctypes.POINTER(INPUT), ctypes.c_int], w.UINT), ("LoadKeyboardLayoutW", [w.LPCWSTR, w.UINT], V), ("ActivateKeyboardLayout", [V, w.UINT], V),
    ("UnloadKeyboardLayout", [V], w.BOOL), ("PostMessageW", [w.HWND, w.UINT, w.WPARAM, V], w.BOOL), ("GetForegroundWindow", [], w.HWND), ("SetForegroundWindow", [w.HWND], w.BOOL),
    ("GetWindowTextW", [w.HWND, w.LPWSTR, ctypes.c_int], ctypes.c_int), ("GetWindowRect", [w.HWND, ctypes.POINTER(w.RECT)], w.BOOL), ("SetCursorPos", [ctypes.c_int, ctypes.c_int], w.BOOL),
    ("GetKeyboardLayoutList", [ctypes.c_int, ctypes.POINTER(V)], ctypes.c_int), ("VkKeyScanExW", [w.WCHAR, V], ctypes.c_short), ("MapVirtualKeyExW", [w.UINT, w.UINT, V], w.UINT),
    ("GetAncestor", [w.HWND, w.UINT], w.HWND), ("WindowFromPoint", [w.POINT], w.HWND), ("SetWindowPos", [w.HWND, w.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.UINT], w.BOOL)):
    g = getattr(u, f); g.argtypes, g.restype = a, r
u.IsWindowVisible.argtypes = [w.HWND]; u.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]; u.GetShellWindow.restype = w.HWND; u.EnumWindows.argtypes = [V, w.LPARAM]
PROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
def title(h=None):
    b = ctypes.create_unicode_buffer(200); u.GetWindowTextW(h or u.GetForegroundWindow(), b, 200); return b.value
def find(part, secs=25):
    t = time.time() + secs
    while time.time() < t:
        hit = []
        def cb(h, _):
            if u.IsWindowVisible(h) and part in title(h): hit.append(h)
            return True
        u.EnumWindows(PROC(cb), 0)
        if hit: return hit[0]
        time.sleep(.3)
def rect(h): r = w.RECT(); u.GetWindowRect(h, ctypes.byref(r)); return r.left, r.top, r.right, r.bottom
def _in(i): return u.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT)) == 1
def click(h, fx=.5, fy=.6):
    # only when the point really belongs to our window; first put the window on top
    u.SetWindowPos(h, V(-1), 0, 0, 0, 0, 3); l, t, r, b = rect(h); x, y = int(l + (r - l) * fx), int(t + (b - t) * fy)
    if u.GetAncestor(u.WindowFromPoint(w.POINT(x, y)), 2) != h: return False
    u.SetCursorPos(x, y); time.sleep(.1)
    for f in (2, 4): _in(INPUT(0, U(mi=MI(0, 0, 0, f, 0, None)))); time.sleep(.06)
    time.sleep(.3); return u.GetForegroundWindow() == h
def front(h):
    if u.GetForegroundWindow() == h: return True
    u.SetForegroundWindow(h); time.sleep(.3)
    return u.GetForegroundWindow() == h or click(h)
def key(h, scan, down, ext=0):
    # a release always goes out, so no key stays down
    if down and u.GetForegroundWindow() != h: return False
    return _in(INPUT(1, U(ki=KI(0, scan, 8 | (0 if down else 2) | (1 if ext else 0), 0, None))))
def chord(h, evs, wait):
    ok = True
    for (sc, ext), d in evs: ok = key(h, sc, d, ext) and ok; wait(.06)
    return ok
def shot(h, f):
    try:
        from PIL import ImageGrab
        if u.GetForegroundWindow() == h: ImageGrab.grab(rect(h), all_screens=True).save(f)
        else: print("   no picture: the test window isn't in front")
    except Exception as e: print("   no picture:", e)
LCTRL, LALT, RALT, LWIN, SHIFT = (0x1D, 0), (0x38, 0), (0x38, 1), (0x5B, 1), (0x2A, 0); E, C = (0x12, 0), (0x2E, 0)
ALL = {"US": "00000409", "US-International": "00020409", "Canadian French": "00001009", "Canadian Multilingual Standard": "00011009", "Canadian French (Legacy)": "00000c0c", "German": "00000407", "Swiss German": "00000807",
       "French": "0000040c", "UK": "00000809", "Spanish": "0000040a", "Latin American": "0000080a", "Italian": "00000410", "Portuguese": "00000816", "Brazilian": "00000416", "Polish (Programmers)": "00000415", "Swedish": "0000041d", "Turkish Q": "0000041f"}
TEST = ("German", "Canadian French", "Canadian Multilingual Standard", "US-International", "US")
CHARS = {"@": "@", "EUR": "€"}
def layouts():
    b = (V * 60)(); return [b[i] for i in range(u.GetKeyboardLayoutList(60, b))]
def load(name): return u.LoadKeyboardLayoutW(ALL[name], 0x80)     # KLF_NOTELLSHELL
def where(ch, hkl):
    r = u.VkKeyScanExW(ch, hkl)
    if r == -1: return None
    return u.MapVirtualKeyExW(r & 255, 0, hkl) & 255, (r >> 8) & 255
def cases(name, hkl):
    # label, keys, what must reach the Mac (None = only write it down)
    out = []
    for n, ch in CHARS.items():
        p = where(ch, hkl)
        if not p: continue
        (sc, st), ks = p, hex(ord(ch) if ord(ch) < 256 else 0x01000000 | ord(ch)); k = (sc, 0)   # the Mac takes the euro sign only as a Unicode keysym
        if st == 6:
            only = f"+{ks} -{ks}"
            out += [(f"AltGr -> {n}", [(RALT, 1), (k, 1), (k, 0), (RALT, 0)], only), (f"AltGr -> {n}, AltGr up first", [(RALT, 1), (k, 1), (RALT, 0), (k, 0)], only)]
        elif st == 1: out += [(f"Shift -> {n}", [(SHIFT, 1), (k, 1), (k, 0), (SHIFT, 0)], f"+0xffe1 +{ks} -{ks} -0xffe1")]
    out += [("left Alt+E = Option", [(LALT, 1), (E, 1), (E, 0), (LALT, 0)], "+0xffe7 +0x65 -0x65 -0xffe7"), ("plain e", [(E, 1), (E, 0)], "+0x65 -0x65"), ("Ctrl+C", [(LCTRL, 1), (C, 1), (C, 0), (LCTRL, 0)], None)]
    if name == "US": out += [("right Alt+E = Option", [(RALT, 1), (E, 1), (E, 0), (RALT, 0)], "+0xffe8 +0x65 -0x65 -0xffe8")]
    return out
def verdict(got, want, ok): return "KEYS NOT SENT" if not ok else "" if want is None else "ok" if got == want else "WRONG, want " + want
def up_all():
    for sc, ext in (LCTRL, LALT, RALT, LWIN, SHIFT, (0x1D, 1)): _in(INPUT(1, U(ki=KI(0, sc, 10 | ext, 0, None))))
