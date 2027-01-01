# HPG fork of iShareScreen

This is HPG's fork of **iShareScreen** by renegadelink and contributors
(https://github.com/renegadelink/iShareScreen), forked at commit `9ab40d3`
(2026-07-26). All credit for the client, the protocol work and the browser
viewer goes to that project. This fork is licensed the same way:
**AGPL-3.0-or-later** (see [LICENSE](LICENSE)). Its source is public at
https://github.com/silvercyrex/iShareScreen on the `hpg/fork-fixes` branch
(`main` is kept as an unchanged copy of upstream).

HPG runs the browser viewer (`iss --frontend browser`, the "bridge") on its
own remote-access gateway, one process per viewing session, started by HPG's
status system. The changes below make that safe and fit HPG's two uses:
helping a person in their own session, and IT working in a separate session.

## What this fork changes (2026-11)

**Logging in to the Mac**
- `--share-without-asking`: when someone else is at the Mac, share their
  screen without the "allow" pop-up (Apple's SessionSelect command 1). The
  Mac only offers this to an account with Remote Management rights, and shows
  the person "Your screen is being observed".
- No silent downgrade: `--auth srp` (the default) is SRP only. The older
  login runs only when chosen with `--auth nonsrp`. Upstream retried with the
  older login after any SRP failure.
- The bridge never retries a refused login (upstream retried every 1.5 s,
  each retry another failed login on the Mac).

**Browser bridge**
- A viewer must send a credential first: an HPG ticket (`--ticket-key-file`)
  or a one-time local token. Until then it gets nothing and the bridge does
  not log in to the Mac. Format and checks: `src/isharescreen/frontend/wt/hpg.py`.
- `--bind` (default `127.0.0.1`) instead of listening on every interface.
- View-only viewers (`ro` in the ticket, or `--view-only`), at most one viewer
  in control, and joiners are cut when the session owner leaves.
- The open `POST /log` and `GET /stats` addresses are gone; diagnostics and
  stats travel over the viewer's authenticated connection.
- `--events`: one JSON line per event on stdout for the launcher (`ready`,
  `mac_connected`, `viewer_joined`, `viewer_left`, `session_log`,
  `mac_disconnected`, `ended`). `session_log` lines have the same text as
  HPG's Mac-viewer relay session log.
- `--no-page`, `--linger`, `--idle-timeout`, `--exit-after-session`,
  `--source-url`; clean stop on SIGTERM; exit codes 0 (normal), 1 (stream
  failed), 2 (Mac login refused), 3 (session choice refused).
- Curtain (blanking the Mac's screen) and clipboard sync are off by default.
- The TLS key is written readable by its owner only.
- Fixed a deadlock when a viewer joined a session that was already running.
- `--shared-udp-ports` (Linux): several bridges on one gateway address can
  stream from different Macs at once. The Mac always sends to the viewer's
  UDP 5900/5901; each process now connects its sockets to its own Mac so
  Linux hands each Mac's packets to the right process. Without it, a second
  session starting on the gateway took the first one's packets.
  Checked with two stand-in Macs (`tests/test_two_macs.py`): the first
  session loses nothing when the second hangs, dies, or comes and goes while
  its Mac keeps streaming.
- A media socket no longer stops reading for good when a router reports "no
  route to host" for a moment, starts without packets of another Mac, and
  bridges that start together agree on the shared certificate (they could
  write over each other when it was due, about every 13 days).

**Separate session (`--alt-session`)**
- Reconnecting to a user's existing session works. Upstream sent the
  "new login" display setup on every connection; on a reconnect that left the
  session with no picture until the user was logged out on the Mac. The Mac
  answers the session choice only after logging a new user in (about 4-5 s)
  but at once when the session exists (a few ms), so iss now skips that
  setup when the answer is quick.

**Viewer page**
- Can be embedded in HPG's HTTPS page: settings arrive by `postMessage` from
  the parent origin named in `?parent=`, so the ticket never sits in a URL.
- Shows "View only" when the viewer can't control, and a **Source code** link
  (AGPL section 13) set from `--source-url`.
- Decodes without asking for hardware (upstream's "prefer-hardware" showed a
  black screen on machines without a hardware H.264 decoder), and skips to
  the next full frame when the computer can't keep up instead of freezing.

**Slow and lossy connections (2026-11-22)**
- A still screen (e.g. a login window) no longer makes the bridge ask the
  Mac for a full ~250 KB keyframe about every second; on a slow connection
  that alone froze the picture and delayed keys by 3-4 s.
- A viewer that falls behind is judged in time on its own connection
  (more than 0.5 s of video queued, not counting a keyframe on its way),
  frames are skipped until a fresh keyframe, which is requested again every
  1.5 s until it gets through. Same for the per-frame transport when a
  frame can't be sent.
- Media sockets ask for an 8 MB receive buffer and log what the kernel
  gave (the host's `net.core.rmem_max` caps it; 16 MB recommended). Kernel
  buffer drops are logged and shown on the page.
- Status line: "no change Ns" for a still screen, "catching up" only while
  a viewer waits for a keyframe, "skipped N", "buffer drops N".
- Lab (50 ms delay, 1% loss, 10 Mbit/s towards the browser): key to
  picture on a still screen 3.2 s -> 0.08 s; full-screen animation
  0.9 fps with 6 s freezes -> 4-9 fps.

**Key bar**
- Latching Command, Option, Control, Shift (held until the next key or
  click, a second click releases), Caps Lock, Esc, Tab, Return, arrows,
  F1-F12. Applies to the next mouse click too. Disabled for view-only
  viewers. An embedding page may send `{type: "iss-keys", action:
  "toggle"|"tap"|"combo"|"clear", keys: [...]}`.

**Alt is Option (Windows and Linux viewers, 2026-11-24)**
- The PC's Alt keys send the Mac's Option (Meta_L/R; the Mac reads
  Alt_L/R as Command), in the browser page, the desktop app and the
  Windows keyboard grab. The Windows key and Ctrl+A/C/V/X/Z stay Command.
  Mac viewers are unchanged. Leaving the page (Alt+Tab) releases every
  modifier still held; an Option latched on the key bar stays until its
  button releases it.

**Characters typed with AltGr (Windows viewers, 2026-12-30)**
- On layouts with AltGr (German, French, Canadian French, ...) Windows sends
  AltGr as a made-up left Ctrl plus the right Alt. Both reached the Mac: the
  desktop app sent Control+Option+Q for an "@", the page sent the "@" with
  Control held. Now only the character goes out. On layouts without AltGr
  (US) the right Alt stays Option.
- In the page a left Ctrl pressed alone therefore goes out up to 50 ms
  later; the next key or click sends it at once. A key's release now names
  the character it went down as, also when Shift or AltGr was let go first.
- Characters beyond Latin-1 (€, œ, ł, typographic quotes) never arrived, on
  any viewer: the Mac takes them only as X11's Unicode keysyms. Checked on
  macOS 27.3.1, also at its sign-in window.

**Session start and busy screens**
- The bridge no longer decodes the Mac's whole opening burst before showing
  anything: it never uses that decode (the browser decodes), and on
  full-motion content (an animated lock screen) software decoding took about
  12 s on a gateway without a GPU while the Mac's video went unread. Only the
  burst's first keyframe is decoded now (0.2 s).
- The media socket readers start right after the opening burst instead of
  after the rest of the set-up.
- The thread switch interval is 0.5 ms (`ISS_GIL_SWITCH_MS`). With Python's
  default 5 ms, a busy process let the socket reader take only ~500 packets
  per second, so the kernel dropped the Mac's start-up burst.
- Logs: kernel drops on this session's video socket each second ("video
  socket overflow"), their total in the `mac_disconnected` event
  (`video_drops`), and every 10 s "cpu by thread".

**Display delay in the browser**
- The H.264 stream sent to browsers now says it never reorders frames
  (High profile `constraint_set3_flag`). Without that, the browser's decoder
  held back up to 16 frames before showing one: in the lab (Chrome on
  macOS) 282 ms from decode to output. Motion-to-photon on the LAN (mouse
  move in the page to the Mac's reaction on screen in the page) went from
  357 ms to 74 ms. `ISS_BROWSER_NO_REORDER=0` turns it off.
- `ISS_BROWSER_SPS_REFS=keep` (test switch, off by default) keeps the Mac's
  own reference-frame count in the SPS sent to browsers; only the level is
  raised. The usual rewrite to 16 also widens the decoder's sliding window
  of reference pictures, so a decoder can keep pictures the Mac's encoder
  has dropped and build frames from a different one. The SPS browsers get
  is logged once as `video diag: browser sps …`, and every 10 s
  `video diag: 10s refs …` counts how frames use reference pictures
  (active references, list reorders, memory-management operations,
  long-term keyframes). `video diag: 10s dpb …` replays the decoder's
  reference bookkeeping by the H.264 rules from the slice headers, once with
  the Mac's count and once with 16, and counts frames skipped in
  frame_num, references to pictures a decoder can't have, bookkeeping
  commands that point at nothing, more references held than declared, and
  frames whose reference differs between the two (`diff16`).
- Each keyframe is also decoded once in software at the gateway, off the
  receive path, at most one every 3 s: `video diag: keycheck …` gives
  libav's own decode errors, the first broken macroblock (`first_err=x,y`),
  the concealed counts and the average brightness of the bottom six
  macroblock rows. Numbers only, nothing of the picture is kept. The bytes
  are matched end to end as well: `video diag: kf sent …` (gateway) and
  `video diag: kf browser[n] …` (what the page decodes) give each
  keyframe's length and CRC32. For WS1906's green bar at the bottom, which
  every browser shows with whole frames and no decode error.
  `ISS_WT_KEYCHECK=0` turns the software decode off. The keycheck line's
  `short=` is how many bytes libav read past the end of the slice data.
- Test switches for the same fault, off by default. `ISS_WT_SWCHECK=1`
  decodes every frame in software on its own thread (it skips to the next
  keyframe if it falls behind) and adds `video diag: 10s swcheck …`: frames,
  broken frames and keyframes, the macroblock rows the errors sit in, bytes
  short, the last broken slice's final four bytes and frames skipped.
  `ISS_WT_SWCHECK_FIR=1` (implies the check) asks the Mac for a fresh
  keyframe when a frame decodes broken, at most one per 5 s, logged as
  `video diag: swcheck repair …`. WS1906 (Intel UHD 630) writes slices that
  end a few bytes short; libav breaks only the last macroblock, the
  browsers' hardware decoders a longer run, and the damage stays until that
  area is redrawn. Keyframe byte-match lines: one per new keyframe, replays
  of the cached one left out.
- `ISS_WT_SCREEN_PROBE=1` (one-off test, off by default; for showing both
  screens of a Mac like WS1906): on a Mac with two or more screens, 20 s
  after the picture is up, the gateway asks for all screens combined, then
  the other screen, then the main one again (Apple's SetDisplayMessage,
  msg 0x0d, which the fork otherwise never sends), 20 s apart, and logs
  `video diag: probe …` with the stream size, layout and keyframes after
  each step. This connection's view only; the Mac's display setup is not
  touched. After every step it offers the media session again (0x1c) and
  asks for a keyframe; if no frames come within 8 s it switches back to the
  main screen, offers again and stops ("probe stopped: …"). On WS1906 (rc7)
  the switch to the other screen left the stream without video.
- Mouse positions come from `mousemove` only. Sending Chrome's earlier
  `pointerrawupdate` positions too (5222917) saved ~8 ms on the LAN, but in
  the viewer embedded in the status page on Windows the two events disagreed
  on Y by ~50 px, so a dragged window jumped up and down. The raw event is
  still measured: the browser log line's `raw_dy` is the largest Y gap
  between the two in the last second (Mac pixels).
- The page's once-a-second pixel check (brightness / gray in the browser
  log line) copies its 64 sample pixels to a small canvas on the GPU and
  reads that once, instead of 64 reads of the video canvas: 2.2 ms instead
  of 10.3 ms of the page's main thread per check on a moving screen (test
  Mac), same values, and the video canvas is never read back (Chrome may
  move a canvas that is read back often off the GPU).
- Every 10 s the log has "frame timing": time from a frame's first packet
  to its hand-off to the viewers, and from there into the QUIC stream.

**Local viewer app in a browser window (`--app`, `--mac-relay`)**
- Superseded for the installed app by the native viewer above; kept.
- `--app` serves the page on 127.0.0.1 with a free port and a one-time
  token and opens it in a window of its own (Edge on Windows, else
  Chrome/Chromium, with a throw-away profile; `--app-browser` to choose).
  iss exits when that window closes. If the Mac session ends first, the
  window shows why and closes when the user closes it (at most 10 minutes).
- Without `--password-stdin` the page asks for the Mac password; it goes
  only to iss over that connection. Three tries (each wrong one is a
  failed login on the Mac), then exit code 2.
- `--mac-relay HOST:PORT` reaches the Mac through a local relay: TCP
  HOST:PORT for its TCP 5900 (iss opens several connections), UDP
  HOST:PORT and PORT+1 for its UDP 5900/5901. iss binds its UDP sockets
  on HOST with free ports and sends 1-byte packets from both every 100 ms
  during the handshake, so the relay learns their addresses. The relay
  must receive the Mac's media on UDP 5900/5901 of the address its TCP
  connection comes from.
- `--exit-on-stdin-close`: a launcher keeps iss's stdin open as a pipe and
  closes it to end the session (Windows has no SIGTERM). A stop by the
  launcher (stdin closed or SIGTERM) or Ctrl+C closes the app window at once.
- Tested on Linux (Chromium 156) through a stand-in relay with that
  contract: password form, wrong password, video, window close, cleanup.
  Windows not tested yet.

**Native viewer for the installed app**
- The installed HPG Mac viewer app runs iss's native window
  (`--frontend desktop`), not a browser:
  `iss --frontend desktop --mac-relay 127.0.0.1:P -u USER --auth nonsrp
  (--share-without-asking [--view-only] | --alt-session) --ask-password
  --connection-name NAME --events --exit-on-stdin-close`
- `--ask-password`: a small native window asks for the Mac password,
  shows "Connecting to NAME…" while iss logs in, asks again after a wrong
  password (3 tries, each one is a failed login on the Mac), and shows a
  refusal (no right to share, no separate session offered) in the same
  window. The video window opens only after the login worked. Uses
  tkinter (part of Python on Windows and macOS).
- Cancel (or closing that window) while "Connecting to NAME…" ends at once
  (exit code 0, "cancelled"). Before, it did nothing until the login timed
  out. A login still running then is not used; if it connects late, that
  session is closed.
- `--view-only` is enforced in the session: every pointer, key, scroll and
  clipboard call is dropped, whatever frontend makes it, and the native
  window doesn't grab the keyboard. Lab: 5 mouse moves over a view-only
  window reached the Mac 0 times; the same moves with control, 5 times.
- The window title is the connection name ("… — view only" when watching).
- `--events` prints `mac_connected` and `ended` (with the reason);
  `--exit-on-stdin-close` ends it from the launcher; the exit code says why
  it ended (0 window closed or launcher stop, 1 connection or graphics
  lost, 2 login failed 3 times, 3 session refused).

**Separate session safety**
- `--alt-session` refuses when the Mac offers no session choice (its screen
  shows the login window). Upstream streamed the console instead, so keys
  meant for the user's own session went into the login window.

**Audio**
- Includes upstream pull request #32 by Vincent Janelle (not yet merged
  upstream): the Mac's audio is decoded with the bundled PyAV on Linux and
  Windows. Ubuntu's `libfdk-aac2` package lacks the part Apple's audio needs,
  so without this a Linux gateway had no audio. Browsers only start sound
  after the viewer clicks the speaker button.

**Bitrate feedback (optional)**
- Includes upstream pull request #34 by Charles Vestal (not yet merged
  upstream): Apple's RCTL receiver rate feedback. With `ISS_RCTL=1` the
  bridge caps it at 80% of the slowest viewer's connection rate. Off by
  default: in the lab (macOS 27, H.264) the Mac ignored it, sending 43-63
  Mbit/s while asked for 4-5. Use `--max-bitrate` instead (below), which
  the Mac does follow.

**Fixes from other forks and the lab (2026-11-24)**
- Taken from other forks of the project, each tested against the test Mac
  (macOS 27, H.264) before and after: madmalkav (record split, RTCP on the
  right media leg, no NACKs, dead-stream check, `--max-bitrate`, stale-tile
  guard, 800x600 minimum, 1x1 resize request), jiong-han (cheaper packet
  grouping), alakangas (desktop upload flush), Chapoly1305 (Windows keyboard
  hook return type).
- `--max-bitrate N` (Mbit/s) caps the Mac's video through the offer's
  bitrate tiers, which the Mac follows (16 -> 8.5 -> 4.2 Mbit/s measured at
  no cap / 8 / 4). On a lossy path it helps a lot: with 2% loss, complete
  frames delivered went from 14 to 34 a second at 8 Mbit/s. Off by default;
  a launcher should set it for viewers outside the office.
- The Mac never resends lost packets, so iss no longer asks (NACK) or waits
  75 ms for them: with 1% loss the worst receive-to-forward delay fell from
  about 100 ms to 4 ms, with no extra frames lost.
- A media stream with no video and no Mac reports for 20 s is offered again
  (every 20 s) instead of being left frozen. Ending the session instead, as
  Apple's viewer does, made recovery after a network outage take a full
  reconnect (about 14 s instead of 1 s), so it is off (`ISS_MEDIA_DEAD=end`).
- A browser resize in a separate session stopped the picture for good: the
  Mac stops its streams on every display change and waits for a new offer,
  and sent nothing that triggered one. iss now offers again if video isn't
  flowing 1.5 s after a resize request (lab: 15 of 16 resizes back within
  about 1.5 s).
- The viewer page froze when a slow decoder skipped ahead to a keyframe
  and the keyframe came while it was still behind: it then waited forever
  with data arriving. It now repeats the request once a second while it
  waits (lab: froze 2 of 2 runs before, 0 of 2 after).
- Checked and left out: a second wake trigger (vjanelle; our Mac already
  sends the one we use), punctuation shortcuts on the GLFW path
  (walkerfirmin; the Windows keyboard grab already covers them), an input
  writer thread (Chapoly1305; small gain for a change to all input), a
  single video stream request (benekuehn; no second stream seen), a quiet-
  screen watchdog change (benekuehn; no false keyframe requests on a still
  screen here), and allowRTCPFB for H.264 (benekuehn; the Mac still has
  retransmission off).

**Clipboard (browser, optional)**
- `--clipboard text` swaps clipboard text between the Mac and the
  controlling viewer's browser. Pressing Ctrl/Cmd+V in the viewer sends this
  computer's clipboard text to the Mac first, then the key, so the Mac pastes
  it (the browser hands the text over in its paste event, no permission
  prompt). Text copied on the Mac goes to this computer's clipboard; when the
  browser refuses that without a click, a "Copy Mac text" button appears.
  Off by default; never for view-only viewers; up to 256 K characters; logs
  hold lengths only. Only changes made during the session pass: connecting
  does not hand over what was copied on the Mac before. Text only for now.
- A "Copy & paste: on/off" button in the page's bar (only where the clipboard
  is allowed). Off stops both directions at the bridge, which then doesn't
  even fetch the Mac's text, so nothing copied meanwhile comes over later. It
  starts on and stays as set until the viewer is closed.
- Two slow clicks on exactly the same spot are two clicks. Our pointer events
  carry no time, so the Mac took the second one for a double-click even 30 s
  later (measured on macOS 27.3.1). A late second press is now preceded by a
  move one point aside and back; double-clicks within 0.5 s are untouched.
- In full screen, Chrome and Edge give the page the keys the system keeps for
  itself: the Windows key is Command, Alt+Tab is Command+Tab, Esc and Ctrl+W
  go to the Mac; holding Esc leaves full screen. Only the outermost page may
  ask the browser for them (Keyboard Lock API), so an embedding page has to:
  on `fullscreenchange` it calls `navigator.keyboard.lock()` and sends the
  frame `{type: "iss-all-keys", on: true}`, or `on: false` when it ends.
- A picture that stands still after a lost frame comes back by itself. Seen on
  Dec 30, 2026: a frame was lost, then the full picture sent as repair too;
  Chrome's decoder took every later frame and gave none back, without an
  error, and the bridge counted the old picture as healthy and asked for
  nothing more. Now the page starts its decoder again when frames go in and
  none comes out for 1 s (then 2, 4, 8 s) and says "Catching up…" meanwhile,
  and a frame lost after a request allows the next request. While it stands
  still (also after more than 1 s of waiting for a resync) no key, click,
  wheel or paste goes to the Mac: what is held is let go once, what is pressed
  meanwhile is dropped, never sent later. A screen that is merely still is not
  affected.
- No green or broken picture after a loss (seen on Dec 31, 2026 for 2.3 and
  4.6 s). The Mac leaves some requests for a full picture unanswered, and the
  bridge asked only once; now it asks twice a second until one is there, for
  6 s, and the page starts that again while it waits. A picture that got lost
  leaves a gap in the frame numbers: the page asks too and goes on for up
  to 1 s, then it holds the last good picture until a full one comes. In that
  second broken blocks can show: that is the price for not standing still at
  each small loss, which shows more while the screen moves. On a still screen
  whose Mac answers none of the requests they stay until the next change. After a decoder error it holds at
  once and no longer draws new changes on the bridge's stored, older keyframe.
  After 1 s it says "Catching up…", after 10 s "The picture is stuck" with Reconnect. A screen that stands
  still does not stay in "Catching up…".
- A viewer who joins, or asks for the stored picture, gets it alone; the
  others' screens no longer go black for it. Losses no longer add up over a
  session: after about 30 the bridge asked for a full picture every 2 s for
  the rest of it.
- A login the Mac refuses with result 2 is said as "locked for a while" and
  offers no further try: on Dec 30, 2026 three such answers matched "rate
  limiting" in the Mac's own log, one of them for the right password. Result 1
  stays "wrong name or password, or not allowed".
- The debug dumps `ISS_LOG_RFB_IN` / `ISS_LOG_RFB_OUT` write no message body
  that can hold copied text or typed keys.
- On a Windows or Linux computer, Ctrl+A/C/V/X/Z reach the Mac as
  Cmd+A/C/V/X/Z (select all, copy, paste, cut, undo; Ctrl+Shift+Z redo).
  Other Ctrl combinations stay Ctrl. `?ctrl=ctrl` in the page URL turns it
  off.
- Inside the status page (`?embed=1`) the page shows no Displays picker: a
  new tab gets no settings there and the frame's sandbox blocks popups.
- The back and forward mouse buttons are not sent (upstream sent them as a
  middle click).
- A Mac with two screens, shared as it is, streams only its main screen,
  but its layout and pointer space cover both. The viewer drew that picture
  at the left of a canvas two screens wide (the rest black), and clicks landed
  one screen to the left when the other screen sat left of or above the main
  one. The canvas is now the streamed screen, and pointer and scroll
  positions are moved to its place. The raw layout is logged as
  `video diag: layout hex=…` and the chosen screen as
  `video diag: shown display …`.

**Freezes after the Mac restarts its media**
- A user switch at the login window or a display sleep makes the Mac
  re-initialise its media streams (it says so with RFBMediaStreamMessage1,
  0x3f2) and wait for the viewer to offer the media session again; iss now
  does that instead of freezing.
- A Screen Sharing or Remote Management settings change makes the Mac close
  its viewers (so does the person at the Mac ending the sharing; the bridge
  cannot tell which). The page now says "the Mac closed the connection" and
  offers Reconnect (same login) to the controlling viewer, on an empty
  screen; nobody reconnecting for 10 minutes ends it.
  A session that comes back any other way (a new viewer link, a resolution
  change) ends that wait too, and every viewer's notice clears.
- `--reconnect-after-logout` (off by default; console sharing only, not with
  `--alt-session`): a sign-out on the Mac also closes its viewers, so the
  bridge connects again by itself, 3, 8 and 15 s after the loss, with the
  same login and only while a controlling viewer is there. If the Mac then
  offers a session choice, somebody is signed in at its screen: the try
  leaves that unanswered and shares nothing. Only a connection that stays
  open and silent for 5 s counts as nobody signed in. After the last try the page
  offers Reconnect as before. A refused login ends it at once, and a drop
  within 60 s of an automatic return is not retried (it may be somebody
  ending the sharing, which looks the same). It only starts if the Mac had
  asked its session question on the connection just lost (the viewer had
  joined somebody): "nobody is signed in" is only silence, and a macOS that
  no longer asks would look the same. Otherwise the page offers Reconnect.
- `--stop-on-sign-in` (off by default, always on with
  `--reconnect-after-logout`; not with `--alt-session`): a viewer at the
  sign-in window stayed connected when somebody signed in, unasked and, on
  27.3.1, without macOS's "observed" sign. Now the bridge closes the
  connection, shows nothing more and offers Reconnect, whoever signed in.
  Signs: MiscStatus (0x14) cmd 17, which is not documented, or video and
  host reports silent for 3 s while the control connection talks. While
  armed the bridge never asks a silent Mac for its picture again, so without
  either sign the last picture stays. A user switch brings the same message
  and also 0x3f2 (media streams set up again), which counts as a sign too.
  Watched in every shared session, so a viewer that joined somebody does not
  follow to the next user. Locking, unlocking and the screen saver bring none
  of these on 27.3.1; a sleeping display may (0x3f2). A second viewer or a new
  resolution does not bring the picture back, and such a restart shows only
  the person shown before (by the name in the Mac's session question).
  Somebody may also sign in while the bridge is connecting, after the Mac's
  question and before its messages arrive (seen in the lab: their desktop was
  shown). So before the first picture a second, short connection asks once
  more; a different or uncertain answer stops it, and repeated handshakes and
  retries keep to the first answer.
  A sign-out of the login account itself (it was the one at the screen) can
  leave the connection open and only stop the video (27.3.1), and a sign-in
  can look the same shortly before the message comes; the message itself came
  at one such sign-out too. So the page says "signed in" only when the Mac
  names another person, otherwise "The Mac's screen changed after a sign-in or
  sign-out. Click Reconnect to go on." (a blue notice, not a red fault). That
  includes the viewer's own sign-in: the Mac names everybody but the login
  account itself, so it can't be told apart for certain.
- Reconnect is about 2 s faster (12 s on the lab Mac before). The Mac mostly
  opens a connection with packets of one source and sends the picture from
  another; at the start of an H.264 connection that one is taken after 0.3 s
  of silence of the first, not 2 s (once, in the first 5 s; later as before).
  And the 0.5 s pause before a restart is only waited if the old connection
  was closed just now. The two looks at who is at the screen are unchanged.
- Whenever Reconnect is offered it also stands in the middle of the empty
  screen and gets the focus, so Return is enough: only after 1 s without any
  other key or click, and never from a Return held down, so that what was
  being typed for the screen that went away doesn't press it.
- Every stop (sign-in or sign-out, the Mac closing the connection, a lost
  link, the end of the session) empties the page's screen at once; it stays
  empty until the next picture. Nobody's desktop stays standing.
- While nothing is forwarded for over 10 s, the log says where video stops
  ("video stall …": UDP packets in, decrypt ok/failed, drops by reason).

**Plain words when something fails (2026-12-30)**
- The page and the password window say why in one sentence (login refused,
  the Mac doesn't answer, Screen Sharing is off, login fine but no picture,
  ...) instead of "The session has ended." or iss's own text. The log, the
  `ended` event's reasons and the exit codes stay as they were, except the
  password window's reason after three refused logins, which now has the new
  sentence. Texts: `util/plain.py`.
- The bridge closes a viewer's link 0.5 s after its last message (and exits
  0.6 s later than before). Closed at once, 1 page in 12 never got it and
  said "The connection was lost".
- A frozen picture no longer passes for a still screen: with neither video
  nor the Mac's own reports for 6 s the page says "No answer from the Mac for
  N s. This picture may be old." and the native window says it in its title.
- The page says so when the browser can't decode the picture, when no sound
  comes after a click on the speaker, when a text copied on the Mac is too
  long, when the picture takes over 30 s, and when a viewer only watches
  because somebody else has control.
- The native viewer stops when somebody signs in at the Mac or it is switched
  to another user, like the page with `--stop-on-sign-in`, but always (not
  with `--alt-session`). The window hides, nothing more is sent, and only a
  click connects again. As on the page, this costs a second short login while
  connecting. Launchers get `ended` with exit code 1 and the reason "somebody
  signed in at the Mac" or "somebody signed in or out at the Mac".
- Nothing at all from the Mac for 20 s (a network break) still stops the
  picture while the sign-in stop is on: who is at the Mac by then is unknown.
  It said "somebody signed in or out"; now page and window say "The Mac didn't
  answer for a while". Log and reason: "no answer from the Mac for a while".
- `--clipboard text` works in the native viewer too, by the page's rules and
  off by default: this computer's text goes over only when paste is pressed in
  the window, the Mac's text comes back only if it was copied during the
  session. With it on, Ctrl+A/C/V/X/Z are Command, as in the page; without it
  they stay Control and only the Windows key is Command.
- When the native viewer ends by itself or can't start, a small window says
  why and offers "Connect again" (a new process, password by stdin). Not under
  a launcher (`--events`): it gets the `ended` event, now also for a failure
  before the window is up. A refused login is never tried again without the
  password being typed. No sound output on the computer: said in the title.
- The connect form's browser choice works again: it waited for a log line
  this fork had reworded.
- An embedded viewer tells its page once when it is over and won't come back
  by itself: `{type: "iss-ended", cause, text}` by `postMessage` to the
  `?parent=` origin; `text` is the sentence in the bar, `cause` one of
  `ended`, `login_refused`, `link_lost`, `not_valid`, `could_not_start`,
  `browser`. Nothing is sent while the viewer itself offers Reconnect.
- Log: "browser decoder error" once per new error, not every second; new line
  "input not sent to the Mac (KIND): TYPE" (first one a warning). TYPE is only
  the kind of error ("ValueError"): an error's text can quote what was typed.
  "input callback raised" and "bad input json" lost their error text too.

**Settings (environment)**
- `ISS_UDP_RCVBUF` (bytes, default 8 MB), `ISS_WT_MAX_BEHIND_MS` (500),
  `ISS_WT_RESUME_BEHIND_MS` (150), `ISS_WT_KEYFRAME_RETRY_MS` (1500),
  `ISS_WT_CONGESTION` (`reno`; `cubic` was worse in the lab),
  `ISS_RCTL` (off), `ISS_WT_RCTL_SHARE` (0.8), `ISS_WT_RCTL_MIN_KBPS` (800),
  `ISS_GIL_SWITCH_MS` (0.5), `ISS_BROWSER_NO_REORDER` (on),
  `ISS_BROWSER_SPS_REFS` (unset; `keep`), `ISS_WT_KEYCHECK` (on),
  `ISS_WT_SWCHECK` (off), `ISS_WT_SWCHECK_FIR` (off),
  `ISS_WT_SCREEN_PROBE` (off),
  `ISS_NACK` (off), `ISS_AVC_REPAIR_WAIT_MS` (10), `ISS_MEDIA_DEAD`
  (`reoffer`; `end` ends the session after 48 s).

**Other**
- Viewer page top bar: wraps onto a second row when its buttons don't fit
  (the picture starts below it), plain words for staff ("Connected",
  "Connected, slow connection", "Connecting…"); the numbers and error
  details are in the status hover text and the browser console.
- `requirements.lock`: the exact, hashed set of dependencies tested together.

Files changed by this fork carry a "Modified by the HPG fork" note with the
date. `src/isharescreen/frontend/wt/hpg.py` is new.

## Known issues

- A Mac with several screens shows only its main screen (the only one it
  streams when shared as it is). With a curtain or in an own session,
  several screens are untested.
- The SRP server proof (M2) is still not checked; none of HPG's test Macs
  offer SRP, so a check could not be tested.
- Two sessions to the SAME Mac from one gateway address at the same time
  are not possible: the later one gets all the packets, the first freezes until
  it ends (the Mac always streams to UDP 5900/5901). Different Macs
  at the same time work with `--shared-udp-ports`; tested with one real Mac
  plus a second process holding the ports (only one test Mac exists).
- An animated lock screen (macOS aerial wallpaper) makes the Mac send about
  44 Mbit/s at 1080p, which the bridge can't fully receive (about half is
  dropped in the lab) and no outside connection could carry. Rate feedback
  and a smaller screen don't lower it; `--max-bitrate` should (it caps the
  encoder; not yet tried on the lock screen itself). A still lock screen
  picture on managed Macs avoids it.
- The viewer's status bar shows "frozen" whenever the Mac's screen is still
  (upstream behaviour): a still screen is not a fault.

## Running it for a launcher (example)

```sh
printf '%s\n' "$MAC_PASSWORD" | iss --host 100.64.0.4 -u admin --password-stdin \
    --auth nonsrp --share-without-asking --no-audio \
    --bind 100.64.0.6 --bridge-port 4433 --no-page \
    --ticket-key-file /etc/hpg-gateway/iss-bridge.key \
    --events --connection-name TJG7HR9K4C --exit-after-session --shared-udp-ports \
    --source-url https://github.com/silvercyrex/iShareScreen/tree/<commit>
```

The page (`src/isharescreen/frontend/wt/static/index.html`) is served by the
launcher's own HTTPS site and opened as
`index.html?embed=1&parent=<launcher origin>`; the parent page then sends:

```js
viewerFrame.contentWindow.postMessage({
  type: "iss-config",
  wt_url: "https://<bridge address>:<port>/wt",
  cert_sha256: "<cert_sha256 from the bridge's ready event>",
  ticket: "<one-time ticket>",
  source_url: "<same as --source-url>",
  dynamic: false,
}, "<bridge page origin>");
```
