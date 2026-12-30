#!/usr/bin/env python3
"""Puts the keyboard test together for a 64-bit Windows PC. Run it anywhere with
Python 3.10+, pip, git and internet:   python3 keytest/build.py OUTFOLDER
Every download is pinned by SHA-256. The result is one folder: START, VIEWER, REMOVE, the sheet and kit."""
import hashlib, io, os, shutil, subprocess, sys, tarfile, urllib.request
OLD = "baad7c89e5516ceda8b85f506a34553d243b3bb6"     # the viewer before the AltGr fix; new = this checkout
VIEW = "6acb77433014f799510eda2d223d8d87de1ab2e6"    # hpg/plain-errors: the client VIEWER.cmd starts
PY = ("https://github.com/astral-sh/python-build-standalone/releases/download/20260901/cpython-3.12.14%2B20260901-x86_64-pc-windows-msvc-install_only_stripped.tar.gz",
      "7c45c9622400d578709a9b2cddbe8124cc21d382409d9f13406d706d28e31b14")
here = os.path.dirname(os.path.abspath(__file__)); repo = os.path.dirname(here); out = os.path.abspath(sys.argv[1]); kit = os.path.join(out, "kit")
if os.path.exists(out): sys.exit(f"{out} exists already")
data = urllib.request.urlopen(PY[0]).read()
if hashlib.sha256(data).hexdigest() != PY[1]: sys.exit("Python download: wrong SHA-256")
os.makedirs(kit)
with tarfile.open(fileobj=io.BytesIO(data)) as t: t.extractall(kit, filter="data")
os.rename(os.path.join(kit, "python"), os.path.join(kit, "py"))
subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--no-deps", "--require-hashes", "--only-binary", ":all:", "--platform", "win_amd64", "--python-version", "3.12",
                "--implementation", "cp", "--target", os.path.join(kit, "lib"), "-r", os.path.join(here, "requirements-win.txt")], check=True)
for name, rev in (("new", "HEAD"), ("old", OLD), ("view", VIEW)):
    d = subprocess.run(["git", "-C", repo, "archive", rev, "src/isharescreen"], check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(d)) as t: t.extractall(os.path.join(kit, "x"), filter="data")
    os.rename(os.path.join(kit, "x", "src"), os.path.join(kit, name)); shutil.rmtree(os.path.join(kit, "x"))
for f in ("win.py", "native.py", "browser.py", "cancel.py", "runall.py", "fakekeys.py", "bridgecheck.py", "viewer.py", "t.h264"): shutil.copy(os.path.join(here, f), kit)
for f in ("START.cmd", "VIEWER.cmd", "BREAK.cmd", "LONGBREAK.cmd", "REMOVE.cmd", "SHEET.txt"): shutil.copy(os.path.join(here, f), out)
print("ready:", out)
