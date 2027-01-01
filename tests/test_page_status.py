"""The viewer page's status bar: a message stays until it no longer applies."""
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1]
        / "src/isharescreen/frontend/wt/static/index.html").read_text()


def test_connected_only_from_the_once_a_second_update():
    # Anywhere else it would show before there is a picture.
    assert 'setStatus("Connected' not in PAGE
    assert 'holdStatus("Connecting to the Mac…", "", {picture: true, slow: STILL_WAITING});' in PAGE


def test_end_messages_are_final():
    for text in ("The connection was lost. Close this session and connect again.",
                 "This viewer link isn't valid any more. Open the session again."):
        parts = PAGE.split(f'holdStatus("{text}"')[1:]
        assert parts, text
        for rest in parts:
            assert "final: true" in rest[:160], text


def test_the_end_of_the_session_is_final_too():
    assert "final: true" in PAGE.split('holdStatus(m.text || "The session has ended."')[1][:160]


def test_a_broken_link_ends_like_a_closed_one():
    # read() throws when the link breaks; only nextStream() may call it.
    assert PAGE.count("await reader.read()") == 0
    assert PAGE.count("await nextStream()") == 2


def test_every_stop_empties_the_screen():
    # Nobody's desktop may stay on the page once the picture has stopped.
    for start in ('m.type === "auth_failed"', 'm.type === "ended"', 'm.type === "mac_lost"'):
        assert "blankScreen();" in PAGE.split(start)[1].split("holdStatus(")[0], start
    for before in PAGE.split('holdStatus("The connection was lost.')[:-1]:
        assert before.rstrip().endswith("blankScreen();")


def test_nothing_is_drawn_after_a_stop_until_the_next_config():
    envelope = PAGE.split("function handleEnvelope(")[1]
    assert envelope.index("applyConfig(") < envelope.index("if (blanked) return;") < envelope.index("feedAU(")
    assert PAGE.count("blanked = false;") == 2      # its declaration and applyConfig


def test_a_decoder_that_gives_nothing_back_is_started_again():
    # Dec 30, 2026: after a lost frame the picture stood still for good while
    # the bar said "Connected" and every frame went into the decoder.
    check = PAGE.split("if (!decodeStalled()) return;")[1][:300]
    assert "resetDecoder(askForPicture);" in check and "setStalled();" in check
    assert "|| stalled || full.late(now) || decodeStalled()" in PAGE            # "Catching up…"
    server = (Path(__file__).resolve().parents[1]
              / "src/isharescreen/frontend/wt/server.py").read_text()
    healthy = server.split('if verdict in ("ok", "NO_FRAMES", "DECODE_LAG")')[0]
    assert 'verdict = "DECODE_STALLED"' in healthy


def test_full_screen_catches_the_system_keys_only_when_told_or_outermost():
    block = PAGE.split("let allKeys = false;")[1].split('document.addEventListener("keydown"')[0]
    assert "if (window.parent === window)" in block and "navigator.keyboard.lock()" in block
    assert 'ev.source !== window.parent || ev.origin !== params.get("parent")' in block
    assert 'ev.data.type === "iss-all-keys") allKeys = ev.data.on === true;' in block
    assert "allKeys && !IS_MAC_VIEWER" in block            # Alt+Tab stays local otherwise
    keydown = PAGE.split('document.addEventListener("keydown", (e) => {')[1]
    assert 'e.metaKey && e.key === "w" && !allKeys' in keydown[:300]
    assert "altTab = false;" in PAGE.split('window.addEventListener("blur"')[1][:200]
