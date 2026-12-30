# Keyboard test for a Windows PC

Checks with real key presses what the viewers send for AltGr characters (@, €),
Alt as Option, and Cancel while connecting; before and after the AltGr fix.
Only for this branch, not meant to be merged.

1. `python3 keytest/build.py OUTFOLDER` (any computer; downloads are pinned by
   SHA-256), then copy OUTFOLDER to the PC.
   Optional, works over ssh: `kit\py\python.exe -s kit\runall.py check` in
   OUTFOLDER with PYTHONPATH=kit;kit\lib. It only sees whether everything
   loads there; no window, no keys.
2. At the PC's own desktop, double-click `START.cmd` and leave keyboard and
   mouse alone until it says DONE (about 5 to 10 minutes).
3. `VIEWER.cmd` starts the Windows client (hpg/plain-errors) against the lab Mac
   for three checks by hand (`BREAK.cmd`, `LONGBREAK.cmd`: a made-up network break,
   inside the viewer only, no administrator); `SHEET.txt` is the page for the person.
4. `REMOVE.cmd` deletes the `kit` folder. The answer is the folder `result`.

No administrator, nothing installed. START contacts no Mac (a stand-in on
127.0.0.1, ports 4473, 4474, 15900). Keys are only pressed while a test window
is in front. Extra keyboard layouts are loaded for the running session only and
unloaded at the end.
