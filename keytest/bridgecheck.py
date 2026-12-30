# bridgecheck.py H264 : does the viewer's bridge start on this PC?
import subprocess, sys, os, time, re, tempfile, urllib.request
here = os.path.dirname(os.path.abspath(__file__)); f = tempfile.TemporaryFile("w+"); b = subprocess.Popen([sys.executable, os.path.join(here, "fakekeys.py"), "4473", sys.argv[1]], stdin=subprocess.PIPE, stdout=f, stderr=f); ok = False
for _ in range(200):
    f.seek(0); t = f.read()
    if "#token=" in t: ok = True; break
    if b.poll() is not None: break
    time.sleep(.1)
page = len(urllib.request.urlopen("http://127.0.0.1:4473/").read()) if ok else 0
b.poll() is None and b.kill(); b.wait(); print("bridge starts:", ok, "| page bytes:", page); print("" if ok else t[-1500:]); sys.exit(0 if ok else 1)
