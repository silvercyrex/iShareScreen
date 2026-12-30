# Modified by the HPG fork (https://github.com/silvercyrex/iShareScreen), 2026-11.
# See FORK.md for the list of changes.
"""`iss` command-line entry point.

Modes:

  ``iss [flags]``
      Default. Opens the native desktop viewer (wgpu + glfw) and streams
      the host Mac's screen at lowest latency, hardware HEVC RExt 4:4:4
      decode where the platform supports it.

  ``iss --headless [flags]``
      Protocol smoke test: connect, decode for ``--auto-quit-secs`` seconds,
      print stats, exit. No window. Useful for verifying the decoder
      against a host without UI plumbing.

Password input, in order of precedence:
  ``--password-stdin`` (read the first line of stdin — the
  recommended unattended path: ``echo "$PW" | iss ... --password-stdin``).
  Otherwise the connect prompt asks for it interactively via getpass.

There is no ``-p`` / ``--password`` flag on purpose — anything in argv
shows up in ``ps`` and shell history.
"""
from __future__ import annotations

import argparse
import dataclasses
import faulthandler
import logging
import os
import signal
import sys
import time
from typing import Optional

# Enable faulthandler early so native-thread crashes (e.g. the QSV decode
# worker, the GPU renderer) print a thread traceback to stderr before the
# process dies, instead of a bare STATUS_ACCESS_VIOLATION (0xC0000005) exit
# code. Best-effort for pure-native faults; lets WER catch the dump regardless.
faulthandler.enable()

from . import __version__
from .proxy.protocol.negotiation import AdvertiseDims
from .proxy.protocol.rfb import MIN_DISPLAY_H, MIN_DISPLAY_W
from .proxy.session import Session, SessionConfig


log = logging.getLogger("iss.cli")

# HPG fork: public source of this fork (AGPL section 13 "Source code" link).
# A launcher should pass --source-url with the exact running commit.
FORK_SOURCE_URL = "https://github.com/silvercyrex/iShareScreen/tree/hpg/fork-fixes"


# ── argparse construction ────────────────────────────────────────────

_HIDPI_MIN, _HIDPI_MAX = 1.0, 4.0


def _hidpi_arg(v: str) -> str:
    """--hidpi accepts auto/on/off OR a numeric display scale (1.0–4.0, e.g.
    2.5). Returns a normalised string; the frontend/CLI resolve it to a float."""
    s = str(v).strip().lower()
    if s in ("auto", "on", "off"):
        return s
    try:
        f = float(s)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"--hidpi must be auto/on/off or a scale like 2.5 (got {v!r})")
    if not (_HIDPI_MIN <= f <= _HIDPI_MAX):
        raise argparse.ArgumentTypeError(
            f"--hidpi scale must be between {_HIDPI_MIN} and {_HIDPI_MAX} (got {f})")
    return repr(f) if f != int(f) else str(int(f))


def _make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="iss",
        description=(
            "Cross-platform client for Apple's macOS Screen Sharing "
            "High Performance mode."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  iss                                       # interactive prompt\n"
            "  iss --host mac.lan -u user                # asks for password\n"
            "  echo \"$PW\" | iss --host mac.lan -u user --password-stdin\n"
            "  iss --host mac.lan -u user --password-stdin < pw.txt\n"
            "  iss --host mac.lan -u user --headless --auto-quit-secs 30\n"
        ),
    )
    p.add_argument("--version", action="version", version=f"iss {__version__}")

    g = p.add_argument_group("connection")
    g.add_argument("--host", required=False, help="hostname or IP of the Mac")
    g.add_argument("-u", "--user", required=False, help="username")
    # No `--password PASSWORD` flag on purpose: anything passed on the
    # command line shows up in `ps` and gets recorded in shell history.
    # For unattended use, pipe via --password-stdin
    # (`echo "$PW" | iss ... --password-stdin`); for interactive use,
    # let the connect prompt handle it via getpass.
    g.add_argument(
        "--password-stdin", action="store_true",
        help="read password from the first line of stdin",
    )
    g.add_argument("--port", type=int, default=5900, help="TCP port (default 5900)")
    g.add_argument(
        "--auth", choices=("srp", "nonsrp"), default="srp",
        help="authentication mode (default srp). srp never falls back; the "
        "older nonsrp login runs only when chosen here",
    )
    g.add_argument(
        "--frontend", choices=("browser", "desktop"), default="browser",
        help="browser = WebTransport+WebCodecs in a browser tab, H.264 "
        "pass-through (default); desktop = native wgpu/Qt window",
    )
    g.add_argument(
        "--bridge-port", type=int, default=4433,
        help="browser frontend: WebTransport/HTTP3 listen port (default 4433)",
    )
    g.add_argument(
        "--trust-cert-for-safari", action="store_true",
        help="macOS only: install iss's WebTransport cert into the login "
        "keychain (one-time auth prompt) so Safari works. Safari can't use "
        "the self-signed cert otherwise — WebKit lacks serverCertificateHashes. "
        "Chrome/Edge/Firefox don't need this.",
    )

    # HPG fork: options for running the browser bridge under a launcher.
    g = p.add_argument_group("browser bridge (HPG fork)")
    g.add_argument(
        "--bind", default="127.0.0.1", metavar="ADDR",
        help="address the bridge listens on (default 127.0.0.1)",
    )
    g.add_argument(
        "--ticket-key-file", metavar="PATH", default=None,
        help="require HPG tickets signed with this key (file holds the key as "
        "64 hex characters or raw bytes). Without it the bridge prints a "
        "one-time local token instead",
    )
    g.add_argument(
        "--events", action="store_true",
        help="write JSON event lines on stdout for a launcher (ready, "
        "mac_connected, viewer_joined, viewer_left, session_log, ended)",
    )
    g.add_argument(
        "--connection-name", default="", metavar="NAME",
        help="name used in session log lines (default: the --host value)",
    )
    g.add_argument(
        "--no-page", dest="serve_page", action="store_false",
        help="don't serve the viewer page; the launcher's HTTPS site serves it",
    )
    g.add_argument(
        "--view-only", action="store_true",
        help="watch only: no mouse, keyboard, scroll or clipboard reaches the "
        "Mac (browser: every viewer is view-only; desktop: the window too)",
    )
    g.add_argument(
        "--clipboard", choices=("off", "text"), default="off",
        help="swap clipboard text between the Mac and the controlling viewer's "
        "computer (paste into the viewer sends it, copying on the Mac brings it "
        "back); never for view-only (default off)",
    )
    g.add_argument(
        "--reconnect-after-logout", action="store_true",
        help="browser: when the Mac drops the connection (a sign-out does), "
        "connect again by itself, up to 3 tries, but only if the Mac had asked "
        "which session to show on that connection, and never into somebody's "
        "session "
        "(not with --alt-session; default off)",
    )
    g.add_argument(
        "--stop-on-sign-in", action="store_true",
        help="when somebody signs in at the Mac or it is switched to "
        "another user, stop the picture and offer to connect again (browser: "
        "default off, always on with --reconnect-after-logout; desktop: always "
        "on; not with --alt-session)",
    )
    g.add_argument(
        "--ask-password", action="store_true",
        help="desktop viewer: ask for the Mac password in a small window, "
        "connect from there (3 tries), then open the video window",
    )
    g.add_argument(
        "--linger", type=float, default=15.0, metavar="SECS",
        help="keep the Mac session this long after the last viewer leaves, so "
        "a page reload doesn't log in again (default 15)",
    )
    g.add_argument(
        "--idle-timeout", type=float, default=0.0, metavar="SECS",
        help="end the session after this long without viewer input (0 = off)",
    )
    g.add_argument(
        "--exit-after-session", action="store_true",
        help="exit once the Mac session ends (one session per process)",
    )
    g.add_argument(
        "--shared-udp-ports", action="store_true",
        help="Linux: let several iss processes on one address stream from "
        "different Macs at once (the Mac always sends to UDP 5900/5901; each "
        "process connects its sockets to its own Mac)",
    )
    g.add_argument(
        "--mac-relay", metavar="HOST:PORT",
        help="reach the Mac through a local relay instead of directly: TCP "
        "HOST:PORT carries its TCP 5900, UDP HOST:PORT and PORT+1 its UDP "
        "5900/5901; iss binds its own UDP sockets on HOST with free ports "
        "(replaces --host/--port)",
    )
    g.add_argument(
        "--app", action="store_true",
        help="local viewer app: serve the page on 127.0.0.1 with a free port "
        "and a one-time token, open it in its own Edge/Chrome window, and exit "
        "when that window closes. Without --password-stdin the page asks for "
        "the Mac password",
    )
    g.add_argument(
        "--exit-on-stdin-close", action="store_true",
        help="end the session and exit when stdin is closed: a launcher's "
        "stop signal that also works on Windows (keep stdin open as a pipe)",
    )
    g.add_argument(
        "--app-browser", default="", metavar="PATH",
        help="with --app: the Chromium-family browser to open (default: Edge "
        "on Windows, else Chrome/Chromium; else the default browser)",
    )
    g.add_argument(
        "--source-url", default=FORK_SOURCE_URL, metavar="URL",
        help="'Source code' link shown on the viewer page (AGPL section 13); "
        "point it at the exact commit that is running",
    )

    g = p.add_argument_group("display")
    g.add_argument(
        "--advertise", metavar="WxH[@HIDPI]|auto", default=None,
        help=(
            "virtual display geometry advertised to the host "
            "(e.g. '2560x1440' or '1920x1200@2'). 'auto' (the default "
            "when omitted) sizes the virtual display to the local viewer "
            "window/monitor and tracks resizes (see --dynamic)."
        ),
    )
    g.add_argument(
        "--dynamic", action=argparse.BooleanOptionalAction, default=None,
        help=(
            "re-advertise the host's virtual display to match the viewer "
            "window whenever it's resized, so the remote re-renders sharp "
            "instead of stretching. Each change is a brief media-session "
            "restart. Defaults on when --advertise is 'auto'/omitted, off "
            "for an explicit WxH (use --dynamic to force-enable, "
            "--no-dynamic to pin a fixed canvas)."
        ),
    )
    g.add_argument(
        "--hdr", action="store_true",
        help="advertise HDR-capable viewer to the host",
    )
    g.add_argument(
        "--display", metavar="N|all|combined", default=None,
        help=(
            "when the host has multiple monitors it streams them as one "
            "combined canvas. By default iss auto-opens one window per host "
            "monitor (drag each onto a local screen and maximize); a "
            "single-monitor host stays one window. 'N' (0-based) shows only "
            "that monitor cropped to fill the window; 'combined' shows the "
            "whole stacked canvas in a single window; 'all' is an explicit "
            "alias for the per-monitor default. Desktop frontend only."
        ),
    )
    g.add_argument(
        "--hidpi", type=_hidpi_arg, metavar="auto|on|off|SCALE", default="auto",
        help=(
            "Display scale of the host UI — how large everything is drawn. "
            "'auto' = match the local display (2x Retina / 1x otherwise); "
            "'on' = 2x (Retina: normal-size UI on a 4K backing); 'off' = 1x "
            "(flat, small UI, ~1/4 the bandwidth). Or a number 1.0-4.0 for a "
            "custom scale (e.g. 2.5 = bigger UI than 2x); higher = larger UI. "
            "The browser connect form exposes this as 'Display scale' (%%)."
        ),
    )
    g.add_argument(
        "--decoder", metavar="NAME", default="auto",
        help=(
            "video decoder to use. 'auto' (default) picks the best available "
            "decoder for the negotiated codec; or force one by name — "
            "vt-hevc444 / libav-hevc444 / qsv-hevc444 / libav-avc420 (legacy "
            "aliases vt / qsv / libav also accepted). Run --list-decoders to "
            "see the matrix and which are available on this machine."
        ),
    )
    g.add_argument(
        "--codec", choices=["auto", "hevc", "avc"], default="auto",
        help=(
            "video codec: 'auto' (default) probes GPU capability and picks "
            "HEVC 4:4:4 when available, else H.264 4:2:0; 'hevc' forces "
            "HEVC; 'avc' forces H.264 (hardware-decodable on Windows/Linux "
            "where 4:4:4 isn't)"
        ),
    )
    g.add_argument(
        "--max-bitrate", type=float, default=None, metavar="MBIT",
        help=(
            "cap the host's video bitrate, in Mbit/s (e.g. 8). The Mac "
            "normally adapts between 20 and 60 Mbit/s; a cap lowers that "
            "ceiling, and a cap below 20 makes it encode at the cap. Use it "
            "for a slow network or a viewer that can't decode the full rate "
            "(e.g. software H.264 on an older CPU). Default: no cap"
        ),
    )
    g.add_argument(
        "--list-decoders", action="store_true",
        help=("print the decoder capability matrix (with live availability on "
              "this machine) and exit"),
    )
    g.add_argument(
        "--curtain", action=argparse.BooleanOptionalAction, default=False,
        help=(
            "blank the host's physical screen via a SkyLight virtual "
            "display while we view (HPG fork: default off; --curtain to blank, "
            "--no-curtain to mirror "
            "the physical display instead)"
        ),
    )
    g.add_argument(
        "--share-console", action="store_true",
        help=(
            "force 'share the logged-in user's session'. This is now the "
            "AUTO-DEFAULT: iss detects whether someone is logged in at the "
            "console and shares their session unless --alt-session is given, "
            "so this flag is rarely needed. The console user gets a "
            "permission popup; on accept, this viewer joins their existing "
            "session. Mutually exclusive with --alt-session."
        ),
    )
    g.add_argument(
        "--alt-session", action="store_true",
        help=(
            "override the auto-default: instead of sharing the logged-in "
            "user's session, log in to a fresh virtual display as the auth "
            "user via Apple's cmd=2 SessionSelect path (no popup; the daemon "
            "spawns the alt-user's vdisplay). Use this when someone is logged "
            "in but you want your own separate desktop. Mutually exclusive "
            "with --share-console."
        ),
    )
    g.add_argument(
        "--share-without-asking", action="store_true",
        help=(
            "when sharing the logged-in user's session, skip the permission "
            "popup (Apple's SessionSelect cmd=1). Needs an account with Remote "
            "Management rights on the Mac; macOS shows the user its own "
            "'being observed' notice. Ignored with --alt-session."
        ),
    )

    g = p.add_argument_group("audio")
    g.add_argument(
        "--audio", action=argparse.BooleanOptionalAction, default=True,
        help=(
            "play the host's audio through the local sound device "
            "(default on; --no-audio for video-only)"
        ),
    )

    g = p.add_argument_group("mode")
    g.add_argument(
        "--headless", action="store_true",
        help="run a protocol smoke test instead of opening the viewer window",
    )
    g = p.add_argument_group("logging")
    g.add_argument("-v", "--verbose", action="store_true", help="DEBUG-level logging")
    g.add_argument("-q", "--quiet", action="store_true", help="warnings + errors only")
    g.add_argument("--log-file", metavar="PATH", help="tee logs to a file")
    g.add_argument(
        "--control-socket", metavar="PATH", default=None,
        help=(
            "open a local control socket so a TUI / monitor can subscribe "
            "to live session stats. POSIX: UDS path; Windows: the real TCP "
            "port is written to '<PATH>.port'."
        ),
    )
    g.add_argument(
        "--record", metavar="PATH", default=None,
        help=(
            "capture the whole session to a libpcap file at PATH. Every byte "
            "on the TCP control socket and the two UDP media sockets is "
            "written exactly as it goes on the wire (still encrypted), with "
            "synthetic Ethernet/IP/TCP|UDP framing — byte-identical to a "
            "tcpdump capture. Open it in Wireshark or feed it to the Python "
            "dissector (the connect log prints the exact decode command)."
        ),
    )
    g.add_argument(
        "--auto-quit-secs", type=int, default=0,
        help=(
            "exit after N seconds. In --headless mode, this is the smoke-test "
            "duration (default 10s). For the viewer, 0 means run forever."
        ),
    )

    return p


# ── value parsing ────────────────────────────────────────────────────

def _parse_advertise(spec: Optional[str]) -> Optional[AdvertiseDims]:
    # None / "" / "auto" all mean "no fixed geometry" — the desktop viewer
    # auto-detects from the local monitor and (by default) tracks resizes.
    if not spec or spec.strip().lower() == "auto":
        return None
    geom_part, _, hidpi_part = spec.partition("@")
    try:
        w_str, h_str = geom_part.lower().split("x", 1)
        width, height = int(w_str), int(h_str)
        hidpi = float(hidpi_part) if hidpi_part else 2.0
    except ValueError as e:
        raise SystemExit(
            f"invalid --advertise value {spec!r}: expected 'WxH' or 'WxH@HIDPI' ({e})"
        ) from e
    if width < MIN_DISPLAY_W or height < MIN_DISPLAY_H:
        # Same floor as the viewers' resize paths (see rfb.MIN_DISPLAY_W):
        # below it the Mac can send no picture at all.
        nw, nh = max(width, MIN_DISPLAY_W), max(height, MIN_DISPLAY_H)
        print(f"iss: --advertise {width}x{height} is below the {MIN_DISPLAY_W}x"
              f"{MIN_DISPLAY_H} minimum; using {nw}x{nh}", file=sys.stderr)
        width, height = nw, nh
    return AdvertiseDims(width=width, height=height, hidpi_scale=hidpi)



def _password_from_args(args: argparse.Namespace) -> Optional[str]:
    """Read --password-stdin, or return None so the connect prompt
    handles it interactively. We deliberately don't accept a password
    on the command line — argv shows up in `ps` and shell history."""
    if args.password_stdin:
        if sys.stdin.isatty():
            # Typed at a terminal, not piped: read it masked (getpass) so the
            # password isn't echoed. Piped input (a GUI / script) is unaffected.
            import getpass
            return getpass.getpass("password: ")
        # HPG fork: Python's own error text would quote the bad character.
        try:
            line = sys.stdin.readline()
            line.encode("utf-8")
        except UnicodeError:
            raise SystemExit("--password-stdin: the password is not valid UTF-8") from None
        if not line:
            raise SystemExit("--password-stdin: no input on stdin")
        return line.rstrip("\r\n")
    return None


def _ask_session_choice(console_user: str = "") -> str:
    """Ask the launcher (the GUI) whether to share the console session or start
    an alt-session by POSTing to its local HTTP server (URL passed in
    ISS_SESSION_CHOICE_URL) and blocking on the reply. Returns "share_console"
    on any error/timeout."""
    url = os.environ.get("ISS_SESSION_CHOICE_URL")
    if not url:
        return "share_console"
    import urllib.request
    import urllib.parse
    try:
        data = urllib.parse.urlencode({"console_user": console_user}).encode()
        with urllib.request.urlopen(url, data=data, timeout=60) as r:
            choice = r.read().decode("utf-8").strip().lower()
        return "alt_session" if choice.startswith("alt") else "share_console"
    except Exception:
        log.info("session-choice: no reply, defaulting to share-console")
        return "share_console"


# ── logging setup ────────────────────────────────────────────────────

def _setup_logging(args: argparse.Namespace) -> None:
    level = logging.DEBUG if args.verbose else logging.WARNING if args.quiet else logging.INFO
    fmt = logging.Formatter(
        "%(asctime)s.%(msecs)03d %(levelname)-7s %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if args.log_file:
        # The browser launcher writes first-run logs below ~/.iss. On a clean
        # machine that directory does not exist yet, and FileHandler does not
        # create parent directories itself. Normalize user-provided paths and
        # create the parent before opening so a fresh install can connect
        # without requiring a manual `mkdir ~/.iss`.
        log_path = os.path.abspath(os.path.expanduser(args.log_file))
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
    for h in handlers:
        h.setFormatter(fmt)
        h.setLevel(level)
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers[:] = handlers


# ── config build ─────────────────────────────────────────────────────

def _max_bitrate_kbps(mbit: Optional[float]) -> Optional[int]:
    """--max-bitrate in Mbit/s → kbit/s; None or 0 means no cap."""
    if not mbit:
        return None
    if mbit < 1 or mbit > 100:
        raise SystemExit("--max-bitrate must be between 1 and 100 (Mbit/s)")
    return int(mbit * 1000)


def _build_session_config(args: argparse.Namespace) -> SessionConfig:
    """Build a SessionConfig from CLI flags. Requires every input to come
    from a flag (no stdin/terminal prompts) -- this entry point serves
    `iss --headless` (CI / scripted smoke) and the TUI's spawned child
    viewer, both of which always pass the full set of flags. Interactive
    use goes through `isharescreen.tui` instead."""
    cli_password = _password_from_args(args)
    relay = _parse_relay(args.mac_relay) if getattr(args, "mac_relay", None) else None
    host, port = relay if relay else (args.host, args.port)
    page_password = ((getattr(args, "app", False) or getattr(args, "ask_password", False))
                     and not cli_password)
    cli_advertise = _parse_advertise(args.advertise)
    # For a fixed --advertise WxH, the --hidpi mode determines the backing
    # scale. 'on'/'off' are display-independent so we resolve them here
    # (2×/1×). 'auto' must match the LOCAL display's backing scale (1× on a
    # non-Retina Windows/Linux display, 2× on a Retina Mac) — but the CLI has
    # no window/monitor handle, so we seed a safe 1× default and let the
    # frontend (which calls _display_scale()) re-resolve 'auto' once GLFW can
    # see the display. This avoids the old bug where 1366×768 auto blindly
    # became 2× (2732×1536 backing = 4× the bytes + an oversized window).
    if cli_advertise is not None and not (args.advertise and "@" in args.advertise):
        # No explicit @scale in --advertise, so resolve it from --hidpi. (An
        # explicit WxH@N — including a fractional @2.5 — is honoured as-is.)
        if args.hidpi == "off" or args.hidpi == "auto":
            scale = 1.0  # 'auto' seeds 1×; the frontend re-resolves to the display
        elif args.hidpi == "on":
            scale = 2.0
        else:  # numeric --hidpi, e.g. "2.5"
            scale = float(args.hidpi)
        cli_advertise = dataclasses.replace(cli_advertise, hidpi_scale=scale)
    # Dynamic resolution: explicit --dynamic/--no-dynamic wins; otherwise
    # default it on exactly when no fixed geometry was given (advertise is
    # 'auto'/omitted ⇒ cli_advertise is None).
    dynamic_resolution = (
        args.dynamic if args.dynamic is not None else cli_advertise is None
    )
    missing = [
        label for label, value in
        (("--host", host), ("-u/--user", args.user),
         ("--password-stdin", cli_password or page_password))
        if not value
    ]
    if missing:
        raise SystemExit(
            "missing required arg(s): " + ", ".join(missing) +
            " (run plain `iss` for the interactive connect GUI)"
        )
    return SessionConfig(
        host=host, port=port,
        username=args.user, password=cli_password or "",
        auth_mode=args.auth,
        advertise=cli_advertise,
        dynamic_resolution=dynamic_resolution,
        hdr=args.hdr,
        hidpi=args.hidpi,
        curtain=args.curtain,
        audio=args.audio,
        max_bitrate_kbps=_max_bitrate_kbps(args.max_bitrate),
        share_console=args.share_console, alt_session=args.alt_session,
        share_without_asking=args.share_without_asking,
        udp_connect=(sys.platform == "linux") if relay
        else getattr(args, "shared_udp_ports", False),
        udp_bind_host=relay[0] if relay else "",
        udp_local_any_port=bool(relay),
        view_only=getattr(args, "view_only", False),
        on_session_choice=_ask_session_choice if os.environ.get("ISS_SESSION_CHOICE_URL") else None,
        control_socket=args.control_socket,
        record_pcap=args.record,
    )


# ── mode runners ─────────────────────────────────────────────────────

_DEFAULT_SMOKE_DURATION_S = 10


def _run_smoke(config: SessionConfig, args: argparse.Namespace) -> int:
    """Connect, decode for N seconds, report frame counts per tile."""
    duration = args.auto_quit_secs or _DEFAULT_SMOKE_DURATION_S
    log.info("headless smoke test against %s for %ds", config.host, duration)
    deadline = time.monotonic() + duration

    with Session(config) as session:
        log.info(
            "connected: server=%dx%d  canvas=%dx%d  hw=%s",
            *session.server_dims, *session.canvas_dims, session.hw_accel,
        )
        n_tiles = session.num_tiles
        frames_per_tile = [0] * n_tiles
        last_report = time.monotonic()

        while time.monotonic() < deadline:
            if not session.is_connected:
                log.error("session disconnected mid-smoke")
                return 1
            if session.wait_for_fresh_tile(timeout=0.5):
                for ti in range(n_tiles):
                    if session.get_frame(ti) is not None:
                        frames_per_tile[ti] += 1
            now = time.monotonic()
            if now - last_report > 2.0:
                log.debug("frames so far: %s", frames_per_tile)
                last_report = now

        total = sum(frames_per_tile)
        log.info("smoke complete: %d frames in %ds %s", total, duration, frames_per_tile)
        return 0 if total > 0 else 2


def _run_frontend(config: SessionConfig, args: argparse.Namespace) -> int:
    """Open the selected frontend. Default is the browser (WebTransport +
    WebCodecs, H.264 pass-through) since every machine has a browser; the
    native wgpu/desktop viewer stays available via --frontend desktop."""
    if args.frontend == "desktop" and not args.app:
        # Auto codec ladder: offer HEVC when this machine has a HEVC 4:4:4
        # hardware decoder (VideoToolbox / generic HW / QSV), else fall back to
        # H.264 (libav-avc420, HW with SW floor). Only force AVC here — when
        # HEVC HW is present we leave ISS_VIDEO_CODEC unset so the proven
        # "both"-bank offer (Apple-byte-identical → server sends HEVC) is
        # unchanged. An explicit --codec / --decoder still wins (env already set).
        if args.codec == "auto" and "ISS_VIDEO_CODEC" not in os.environ:
            from .proxy.media.registry import resolve_codec
            if resolve_codec("auto") == "avc":
                os.environ["ISS_VIDEO_CODEC"] = "avc"
        from isharescreen.frontend.desktop.app import run as run_desktop
        # --display: default (omitted) auto-opens one window per host monitor if
        # the host has more than one; a single-monitor host stays one window with
        # dynamic resolution intact. 'combined' = the old single window showing
        # the whole stacked multi-monitor canvas. 'N' = crop to host monitor N in
        # one window. 'all' = explicit alias for the per-monitor default.
        display_all = True   # auto per-monitor is the default
        display_idx = -1
        if args.display is not None:
            _d = str(args.display).strip().lower()
            if _d == "all":
                display_all = True
            elif _d == "combined":
                display_all = False           # whole stacked canvas, one window
            else:
                try:
                    display_idx = int(args.display)
                    display_all = False        # crop to one monitor, one window
                except ValueError:
                    log.warning("--display %r not understood (want N, 'all', or "
                                "'combined') — auto-opening one window per "
                                "monitor", args.display)
        # HPG fork: window title, launcher events and stop, password window.
        from isharescreen.frontend.wt.hpg import EventSink
        name = args.connection_name or args.host or config.host
        events = EventSink(args.events, name)
        title = f"{name} \u2014 view only" if config.view_only else name
        # HPG fork: always on here; the page's launcher passes the option.
        config = dataclasses.replace(config, stop_on_sign_in=not config.alt_session,
                                     clipboard_sync=args.clipboard == "text")
        session = None
        if args.ask_password:
            from isharescreen.frontend.desktop.password import connect_with_prompt
            from isharescreen.proxy.session import Session as _Session
            connected = {}

            def _connect(password: str):
                cfg = dataclasses.replace(config, password=password)
                s = _Session(cfg)
                s.connect()
                connected["config"] = cfg
                return s
            session, code, reason = connect_with_prompt(
                config.username, name, _connect, password=config.password,
                offer_again=not args.events)
            if session is None:
                events.emit("ended", reason=reason, exit_code=code)
                return code
            config = connected["config"]
        # HPG fork: "Connect again", except under a launcher or the connect
        # form, which start the viewer themselves.
        again = None
        if not (args.events or args.exit_on_stdin_close or args.control_socket):
            from isharescreen.frontend.desktop.ended import run_again
            argv = list(getattr(args, "raw_argv", None) or [])
            again = lambda: run_again(argv, config.password)  # noqa: E731
        return run_desktop(config, title=title, again=again, auto_quit_secs=args.auto_quit_secs,
                           display=display_idx, display_all=display_all,
                           session=session, events=events,
                           exit_on_stdin_close=args.exit_on_stdin_close)
    # browser (default): H.264 pass-through needs the AVC codec path. The
    # Session reads ISS_VIDEO_CODEC at construction, so force it unless the
    # user explicitly chose a codec.
    if args.codec == "auto":
        os.environ["ISS_VIDEO_CODEC"] = "avc"
    # Use the cursor pseudo-encoding (RFB enc 1104), same as the wgpu viewer:
    # the daemon does NOT bake the cursor into the framebuffer, it sends cursor
    # pixmaps which the browser paints as the canvas CSS cursor. This also means
    # moving the mouse doesn't dirty the framebuffer / wake the encoder.
    # ISS_LEGACY_CURSOR=1 reverts to the cursor-in-framebuffer path.
    # Request a SINGLE picture per frame (tilesPerFrame=1) instead of Apple's
    # default 4 tiles. Browser WebCodecs can't follow the cross-tile reference
    # structure of the 4-tile stream (drift/"fleas"); one stream decodes
    # cleanly with one decoder, no compositing.
    os.environ.setdefault("ISS_TILES_PER_FRAME", "1")
    # HPG fork: with ISS_RCTL=1 the bridge sends Apple's RCTL rate feedback
    # capped at what its viewers' connections carry. Off by default until its
    # effect on the Mac's H.264 encoder is measured.
    from isharescreen.frontend.wt.server import run as run_browser
    from isharescreen.frontend.wt.hpg import EventSink, TicketVerifier, TokenVerifier
    if args.ticket_key_file:
        admission = TicketVerifier(_read_ticket_key(args.ticket_key_file),
                                   host=config.host, port=config.port)
    else:
        admission = TokenVerifier(read_only=args.view_only, one_time=args.app)
    bind, bridge_port = args.bind, args.bridge_port
    if args.app:
        from isharescreen.frontend.wt.app import free_port
        bind = "127.0.0.1"
        bridge_port = free_port(bind)
    return run_browser(
        config, port=bridge_port,
        trust_cert_for_safari=getattr(args, "trust_cert_for_safari", False),
        bind=bind,
        admission=admission,
        events=EventSink(args.events, args.connection_name or config.host),
        serve_page=args.serve_page or args.app,
        view_only=args.view_only,
        linger_s=args.linger,
        idle_timeout_s=args.idle_timeout,
        exit_after_session=args.exit_after_session or args.app,
        source_url=args.source_url,
        app=args.app,
        app_browser=args.app_browser,
        exit_on_stdin_close=args.exit_on_stdin_close,
        password_from_page=args.app and not config.password,
        mac_name=args.connection_name or args.host or config.host,
        clipboard=args.clipboard == "text",
        reconnect_after_logout=args.reconnect_after_logout,
        stop_on_sign_in=args.stop_on_sign_in,
    )


def _parse_relay(text: str) -> "tuple[str, int]":
    """HPG fork: --mac-relay HOST:PORT (PORT+1 must exist too)."""
    host, sep, port_s = text.rpartition(":")
    try:
        port = int(port_s)
    except ValueError:
        port = 0
    if not sep or not host or not 1 <= port <= 65534:
        raise SystemExit(f"--mac-relay {text!r}: want HOST:PORT")
    return host, port


def _read_ticket_key(path: str) -> bytes:
    """HPG fork: the bridge's derived ticket key, as 64 hex chars or raw bytes.
    Refuses a key file other users can read."""
    st = os.stat(path)
    if os.name == "posix" and st.st_mode & 0o077:
        raise SystemExit(f"{path}: key file must not be readable by others (chmod 600)")
    raw = open(path, "rb").read()
    text = raw.strip()
    try:
        if len(text) == 64:
            return bytes.fromhex(text.decode())
    except ValueError:
        pass
    if len(raw) < 32:
        raise SystemExit(f"{path}: ticket key too short")
    return raw


# ── entry point ──────────────────────────────────────────────────────

def main(argv: Optional[list[str]] = None) -> int:
    args = _make_parser().parse_args(argv)
    args.raw_argv = list(sys.argv[1:] if argv is None else argv)
    _setup_logging(args)
    if args.list_decoders:
        from .proxy.media import registry
        print(registry.describe())
        return 0
    # `--decoder` feeds the registry override via the env var session.py reads
    # (keeps the protocol layer free of a CLI dependency).
    if getattr(args, "decoder", "auto") and args.decoder != "auto":
        import os as _os
        _os.environ["ISS_DECODER"] = args.decoder
    if args.codec and args.codec != "auto":
        os.environ["ISS_VIDEO_CODEC"] = args.codec
    signal.signal(signal.SIGINT, signal.default_int_handler)

    # HPG fork: the UDP readers give up the GIL on every recvfrom and then
    # wait up to the switch interval (5 ms by default) to get it back while
    # another thread is busy, so a busy process drains only ~500 packets/s
    # and the kernel drops the Mac's start-up burst (measured on Python 3.12:
    # 488 pkt/s at 5 ms, 2,192 at 1 ms, 4,151 at 0.5 ms).
    sys.setswitchinterval(float(os.environ.get("ISS_GIL_SWITCH_MS", "0.5")) / 1000.0)

    # Surface tracebacks for any thread that crashes — without this,
    # an unhandled exception in a worker (decoder, pump, RX loop,
    # asyncio task) prints nothing and the process can appear to die
    # silently. Mostly diagnostic.
    import threading
    def _thread_excepthook(args):
        log.exception(
            "unhandled exception in thread %s — process state may be compromised",
            args.thread.name if args.thread else "<unknown>",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )
    threading.excepthook = _thread_excepthook

    try:
        config = _build_session_config(args)
    except SystemExit:
        raise
    except Exception as e:
        log.error("config error: %s", e)
        if args.verbose:
            log.exception("traceback:")
        return 1

    try:
        return _run_smoke(config, args) if args.headless else _run_frontend(config, args)
    except KeyboardInterrupt:
        log.info("interrupted")
        return 130
    except Exception as e:
        # Bad credentials are a user error, not a bug — clean message,
        # no traceback even in --verbose, distinct exit code.
        from isharescreen.proxy.protocol.auth import AuthError
        if isinstance(e, AuthError):
            # HPG fork: say why (e.g. "this Mac may not offer SRP"), not only
            # "check username and password".
            log.error("authentication failed: %s", e)
            return 2
        log.error("fatal: %s", e)
        if args.verbose:
            log.exception("traceback:")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["main"]
