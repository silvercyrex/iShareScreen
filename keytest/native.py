# native.py old|new OUT : real GLFW window + the app's own Win32 hook and key callbacks; prints what would go to the Mac
import sys, time, os, textwrap; import win, glfw
import isharescreen.frontend.desktop as D; from isharescreen.frontend.desktop import keyboard_grab as G
which, OUT = sys.argv[1:3]; sent = []
class I:
    def key_event(self, d, ks): sent.append(("+" if d else "-") + hex(ks))
class S: input = I()
session = S(); ctrl_as_cmd = False
if which == "old":
    from isharescreen.frontend.desktop.keymap import GLFW_KEY_TO_X11
    src = open(os.path.join(os.path.dirname(D.__file__), "app.py"), encoding="utf-8").read()
    exec(textwrap.dedent(src[src.index("    def on_key(_w, key"):src.index("    def on_cursor_enter(_w")]))
else:
    from isharescreen.frontend.desktop.keys import WindowKeys
    k = WindowKeys(I().key_event); on_key, on_char = k.on_key, k.on_char
glfw.init(); glfw.window_hint(glfw.CLIENT_API, glfw.NO_API); W = glfw.create_window(500, 200, "iss-sina keys " + which, None, None)
glfw.set_key_callback(W, on_key); glfw.set_char_callback(W, on_char); glfw.focus_window(W); h = glfw.get_win32_window(W)
def pump(s):
    t = time.time() + s
    while time.time() < t: glfw.wait_events_timeout(0.01)
pump(1); h = win.u.GetAncestor(h, 2)
import threading
if not glfw.get_window_attrib(W, glfw.FOCUSED): threading.Thread(target=win.front, args=(h,), daemon=True).start(); pump(2)
print("code:", D.__file__, "| in front:", win.u.GetForegroundWindow() == h)
for grab in (True, False):
    g = G.make_grab(W, key_sender=I().key_event) if grab else None
    on = g.enable() if g else False
    for name in win.TEST:
        hk = win.load(name); win.u.ActivateKeyboardLayout(hk, 0); pump(.3); print(f"-- {name}, keyboard grab {'on' if on else 'off'}")
        for label, evs, want in win.cases(name, hk):
            sent.clear(); ok = win.chord(h, evs, pump); pump(.15); got = " ".join(sent); print(f"   {label:32} {got}   {win.verdict(got, want, ok)}", flush=True)
    if name == "US" and on:
        sent.clear(); ok = win.chord(h, [(win.LWIN, 1), (win.C, 1), (win.C, 0), (win.LWIN, 0)], pump); pump(.2); got = " ".join(sent); print(f"   {'Win+C = Command+C':32} {got}   {win.verdict(got, '+0xffeb +0x63 -0x63 -0xffeb', ok)}")
    if g: g.disable()
glfw.terminate()
