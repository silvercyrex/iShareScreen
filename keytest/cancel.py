# cancel.py esc|x|button OUT : the app's real password window; the "Mac" is a local port that accepts and never answers; made-up password
import sys, os, subprocess, time, socket, threading; import win
how, OUT = sys.argv[1:3]; s = socket.create_server(("127.0.0.1", 15900)); held = []
def acc():
    while True: held.append(s.accept())
threading.Thread(target=acc, daemon=True).start(); lf = os.path.join(OUT, f"cancel-{how}.log")
p = subprocess.Popen([sys.executable, "-c", "from isharescreen.tui.entry import main; import sys; sys.exit(main())", "--frontend", "desktop", "--mac-relay", "127.0.0.1:15900", "-u", "nobody", "--auth", "nonsrp", "--share-without-asking", "--no-dynamic", "--ask-password", "--connection-name", "Test", "--events"], stdout=open(lf, "w"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
try:
    h = win.find("HPG Mac viewer", 40)
    if not h: print(how, ": no password window", open(lf).read()[-800:]); sys.exit(1)
    time.sleep(1); print(how, "| in front:", win.front(h)); us = win.load("US"); win.u.PostMessageW(h, 0x50, 0, us); time.sleep(.3)
    win.click(h, .4, .55)
    for sc in (0x1E, 0x1E, 0x1C): win.key(h, sc, 1); time.sleep(.05); win.key(h, sc, 0); time.sleep(.1)
    time.sleep(3); win.shot(h, os.path.join(OUT, f"cancel-{how}.png")); print("   connections to the silent Mac:", len(held), "| still connecting:", p.poll() is None)
    t = time.time()
    if how == "esc": win.key(h, 1, 1); win.key(h, 1, 0)
    elif how == "x": win.u.PostMessageW(h, 0x10, 0, None)
    else: print("   clicked:", win.click(h, .84, .86))
    try: p.wait(40); print(f"   ended after {time.time() - t:.1f} s, exit code {p.returncode} (want: at once, 0)")
    except subprocess.TimeoutExpired: print("   STILL RUNNING after 40 s")
    print("  ", open(lf).read()[-400:].strip().replace("\n", "\n   "))
finally:
    if p.poll() is None: p.kill()
