# browser.py EXE OUT TAG [SRC H264] : real browser window, real keys. Without SRC: a page that writes down the raw key events. With SRC: the real viewer page + bridge, stand-in Mac.
import sys, os, subprocess, time, re, threading, http.server, json; import win
exe, OUT, tag = sys.argv[1:4]; here = os.path.dirname(os.path.abspath(__file__)); raw = []; br = None
if len(sys.argv) > 4:
    log = os.path.join(OUT, f"bridge-{tag}.log"); f = open(log, "w")
    br = subprocess.Popen([sys.executable, os.path.join(here, "fakekeys.py"), "4473", sys.argv[5]], stdin=subprocess.PIPE, stdout=f, stderr=f, env=dict(os.environ, PYTHONPATH=os.pathsep.join([sys.argv[4], os.path.join(here, "lib"), here]), PYTHONUNBUFFERED="1", PYTHONUTF8="1"))
    rd = lambda: open(log, encoding="utf-8", errors="replace").read()
    for _ in range(150):
        m = re.findall(r"#token=(\S+)", rd())
        if m or br.poll() is not None: break
        time.sleep(.1)
    if not m: print("the bridge did not start:", rd()[-1500:]); br.poll() is None and br.kill(); sys.exit(1)
    url = f"http://127.0.0.1:4473/?transport=single#token={m[-1]}"; wait = 12
else:
    PAGE = b"""<title>iss-sina raw keys</title><body>raw keys<script>for(const t of ["keydown","keyup"])document.addEventListener(t,e=>{e.preventDefault();fetch("/k",{method:"POST",body:JSON.stringify([t==="keydown"?"+":"-",e.key,e.code,e.ctrlKey?"C":"",e.altKey?"A":"",e.getModifierState("AltGraph")?"G":"",Math.round(e.timeStamp*10)/10])})})</script>"""
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(s): s.send_response(200); s.send_header("content-type", "text/html"); s.end_headers(); s.wfile.write(PAGE)
        def do_POST(s): raw.append(json.loads(s.rfile.read(int(s.headers["content-length"])))); s.send_response(204); s.end_headers()
        def log_message(s, *a): pass
    srv = http.server.HTTPServer(("127.0.0.1", 4474), H); threading.Thread(target=srv.serve_forever, daemon=True).start(); url = "http://127.0.0.1:4474/"; wait = 4
before = set()
def cb(h, _): before.add(h); return True
win.u.EnumWindows(win.PROC(cb), 0)
prof = os.path.join(here, "prof-" + tag)
p = subprocess.Popen([exe, "--user-data-dir=" + prof, "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--window-size=900,600", "--app=" + url], env=dict(os.environ, USERPROFILE=os.environ["REAL_UP"], TEMP=os.environ["REAL_TEMP"], TMP=os.environ["REAL_TEMP"])); h = None
try:
    for _ in range(80):
        new = []
        def cb2(x, _):
            c = win.ctypes.create_unicode_buffer(64); win.u.GetClassNameW(win.w.HWND(x), c, 64)
            if x not in before and win.u.IsWindowVisible(win.w.HWND(x)) and c.value == "Chrome_WidgetWin_1": new.append(x)
            return True
        win.u.EnumWindows(win.PROC(cb2), 0)
        if new: h = new[0]; break
        time.sleep(.25)
    if not h: print("no browser window came up"); sys.exit(1)
    time.sleep(wait); print("in front:", win.front(h), "| window:", win.title(h)); win.click(h); win.shot(h, os.path.join(OUT, f"browser-{tag}.png"))
    for name in win.TEST:
        hk = win.load(name); win.u.PostMessageW(h, 0x50, 0, hk); time.sleep(.6); print("--", name)
        for label, evs, want in win.cases(name, hk):
            n0 = len(rd()) if br else 0; raw.clear(); ok = win.chord(h, evs, time.sleep); time.sleep(.4)
            if br: got = " ".join(("+" if a == "down" else "-") + b for a, b in re.findall(r"KEY (\S+) (\S+)", rd()[n0:])); print(f"   {label:32} {got}   {win.verdict(got, want, ok)}", flush=True)
            else: print(f"   {label:32} " + ("" if ok else "KEYS NOT SENT ") + " ".join(f"{e[0]}{e[1]!a}/{e[2]}[{e[3]}{e[4]}{e[5]}]@{e[6] - raw[0][6]:.0f}" for e in raw), flush=True)
finally:
    win.up_all()
    if h: win.u.PostMessageW(h, 0x10, 0, None)
    try: p.wait(8)
    except subprocess.TimeoutExpired: p.kill()
    if br: br.kill()
