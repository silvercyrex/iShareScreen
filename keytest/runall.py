# runall.py : all parts in order, each with a time limit; everything lands in result\result.txt
import os, sys, subprocess, time, shutil, platform
here = os.path.dirname(os.path.abspath(__file__)); OUT = os.path.join(os.path.dirname(here), "result"); os.makedirs(OUT, exist_ok=True)
R = open(os.path.join(OUT, "result.txt"), "w", encoding="utf-8", buffering=1)
def say(*a): t = " ".join(map(str, a)); print(t, flush=True); R.write(t + "\n")
J = os.path.join; [os.makedirs(J(here, d), exist_ok=True) for d in ("home", "tmp")]; PY = sys.executable; H = J(here, "t.h264")
def part(name, args, src, limit):
    say(f"\n==== {name}  {time.strftime('%H:%M:%S')}")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([J(here, src), J(here, "lib"), here]), PYTHONUTF8="1", PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1", USERPROFILE=J(here, "home"), TEMP=J(here, "tmp"), TMP=J(here, "tmp"), REAL_UP=os.environ.get("USERPROFILE", ""), REAL_TEMP=os.environ.get("TEMP", "")); f = J(OUT, "part.tmp")
    with open(f, "w", encoding="utf-8") as o:
        p = subprocess.Popen([PY] + args, env=env, stdout=o, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=here)
        try: p.wait(limit); end = "" if p.returncode == 0 else f"(exit code {p.returncode})"
        except subprocess.TimeoutExpired: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True); end = f"(STOPPED after {limit} s)"
    say(open(f, encoding="utf-8", errors="replace").read().rstrip(), end); os.remove(f)
import win
say("start", time.strftime("%Y-%m-%d %H:%M:%S"), "|", platform.platform(), platform.machine(), "| session:", os.environ.get("SESSIONNAME"), "| front window there:", bool(win.u.GetForegroundWindow()))
import winreg
def saved():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Keyboard Layout\Preload") as k: return [winreg.EnumValue(k, i)[:2] for i in range(winreg.QueryInfoKey(k)[1])]
    except OSError as e: return str(e)
kept = saved(); had = win.layouts(); say("layouts before:", [hex((x or 0) & 0xffffffff) for x in had])
try:
    say("\n==== where @ and EUR are typed, read from Windows")
    for n in win.ALL:
        k = win.load(n); d = {c: win.where(ch, k) for c, ch in win.CHARS.items()}
        say(f"   {n:32}", {c: (v if v is None else {0: "alone", 1: "Shift", 6: "AltGr", 7: "Shift+AltGr"}.get(v[1], v[1])) for c, v in d.items()})
    if "check" in sys.argv:      # works without a desktop: does everything load here?
        part("check: programs load", ["-c", "import glfw, wgpu, rendercanvas, tkinter, PIL.ImageGrab; import isharescreen.cli, isharescreen.frontend.desktop.app, isharescreen.frontend.desktop.keys, isharescreen.frontend.desktop.password; tkinter.Tcl(); print('glfw', glfw.get_version_string(), 'tk', tkinter.TkVersion, 'all loaded')"], "new", 60)
        for v in ("old", "new"): part(f"check: bridge starts ({v})", ["bridgecheck.py", H], v, 40)
        raise SystemExit(0)
    if not win.u.GetForegroundWindow() and not win.u.GetShellWindow(): say("NO OPEN DESKTOP HERE: nothing tested"); sys.exit(1)
    part("app, today's code", ["native.py", "old", OUT], "old", 120)
    part("app, with the fix", ["native.py", "new", OUT], "new", 120)
    for how in ("esc", "x", "button"): part("Cancel while connecting: " + how, ["cancel.py", how, OUT], "new", 110)
    pf = [os.environ.get(v, "") for v in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA")]
    for bn, rel in (("edge", r"Microsoft\Edge\Application\msedge.exe"), ("chrome", r"Google\Chrome\Application\chrome.exe")):
        exe = next((J(d, rel) for d in pf if d and os.path.isfile(J(d, rel))), None)
        if not exe: say(f"\n==== {bn}: not installed"); continue
        part(f"{bn}, raw key events", ["browser.py", exe, OUT, bn + "-raw"], "new", 100)
        part(f"{bn}, viewer page, today's code", ["browser.py", exe, OUT, bn + "-old", J(here, "old"), H], "old", 120)
        part(f"{bn}, viewer page, with the fix", ["browser.py", exe, OUT, bn + "-new", J(here, "new"), H], "new", 120)
finally:
    win.up_all()
    for x in win.layouts():
        if x not in had: win.u.UnloadKeyboardLayout(x)
    say("\nlayouts after:", [hex((x or 0) & 0xffffffff) for x in win.layouts()], "| end", time.strftime("%H:%M:%S")); now = saved(); say("saved keyboard settings of this user:", "unchanged" if now == kept else f"CHANGED: before {kept}, now {now}", kept); R.close()
