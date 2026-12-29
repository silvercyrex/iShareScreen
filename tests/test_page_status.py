"""The viewer page's status bar: a message stays until it no longer applies."""
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1]
        / "src/isharescreen/frontend/wt/static/index.html").read_text()


def test_connected_only_from_the_once_a_second_update():
    # Anywhere else it would show before there is a picture.
    assert 'setStatus("Connected' not in PAGE
    assert 'holdStatus("Connecting to the Mac…", "", {picture: true});' in PAGE


def test_end_messages_are_final():
    for text in ("The session has ended.",
                 "The connection was lost. Close this session and connect again.",
                 "This viewer link isn't valid any more. Open the session again."):
        parts = PAGE.split(f'holdStatus("{text}"')[1:]
        assert parts, text
        for rest in parts:
            assert "final: true" in rest[:160], text


def test_a_broken_link_ends_like_a_closed_one():
    # read() throws when the link breaks; only nextStream() may call it.
    assert PAGE.count("await reader.read()") == 0
    assert PAGE.count("await nextStream()") == 2
