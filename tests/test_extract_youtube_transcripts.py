"""Unit tests for scripts/extract_youtube_transcripts.py.

Everything here is hermetic: no network, no Tor control port, no yt-dlp process.
The module imports curl_cffi, so the whole file skips when that dependency is
absent (the CI image installs pytest and playwright only).
"""

from pathlib import Path

import pytest

curl_cffi = pytest.importorskip("curl_cffi")
import extract_youtube_transcripts as yt  # noqa: E402


# ---------------------------------------------------------------------------
# Tor identity rotation
# ---------------------------------------------------------------------------


class FakeSocket:
    """Minimal stand-in for the Tor control socket."""

    def __init__(self, replies: bytes):
        self.replies = replies
        self.sent = b""
        self.timeout = None
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.closed = True

    def sendall(self, data: bytes):
        self.sent += data

    def settimeout(self, value):
        self.timeout = value

    def recv(self, size: int) -> bytes:
        chunk, self.replies = self.replies, b""
        return chunk


def test_rotate_missing_cookie_is_a_logged_noop(tmp_path):
    logs = []
    rotated = yt.rotate_tor_identity(
        cookie_path=str(tmp_path / "absent.authcookie"), log=logs.append
    )

    assert rotated is False
    assert len(logs) == 1
    assert "rotation skipped" in logs[0].lower()
    assert "control cookie" in logs[0]


def test_rotate_unreachable_port_is_a_logged_noop(monkeypatch, tmp_path):
    cookie = tmp_path / "control.authcookie"
    cookie.write_bytes(b"\x01\x02")

    def refuse(*args, **kwargs):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(yt.socket, "create_connection", refuse)
    logs = []
    rotated = yt.rotate_tor_identity(
        control_port=9999, cookie_path=str(cookie), log=logs.append
    )

    assert rotated is False
    assert len(logs) == 1
    assert "unreachable" in logs[0]


def test_rotate_authenticates_with_hex_cookie_and_requests_newnym(monkeypatch, tmp_path):
    cookie = tmp_path / "control.authcookie"
    cookie.write_bytes(b"\xde\xad\xbe\xef")
    sock = FakeSocket(b"250 OK\r\n250 OK\r\n250 closing connection\r\n")
    monkeypatch.setattr(yt.socket, "create_connection", lambda *a, **k: sock)
    logs = []

    rotated = yt.rotate_tor_identity(cookie_path=str(cookie), log=logs.append)

    assert rotated is True
    assert b"AUTHENTICATE deadbeef\r\n" in sock.sent
    assert b"SIGNAL NEWNYM\r\n" in sock.sent
    assert sock.closed is True
    assert "rotated" in logs[0]


def test_rotate_reports_authentication_failure(monkeypatch, tmp_path):
    cookie = tmp_path / "control.authcookie"
    cookie.write_bytes(b"\x00")
    sock = FakeSocket(b"515 Authentication failed: Wrong length on authentication cookie.\r\n")
    monkeypatch.setattr(yt.socket, "create_connection", lambda *a, **k: sock)
    logs = []

    rotated = yt.rotate_tor_identity(cookie_path=str(cookie), log=logs.append)

    assert rotated is False
    assert "rotation failed" in logs[0].lower()
    assert "515" in logs[0]


# ---------------------------------------------------------------------------
# Bot-wall detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "playability"),
    [
        (429, "", None),
        (403, "", None),
        (200, "Please sign in to confirm you're not a bot.", None),
        (200, "Sign in to confirm you\u2019re not a bot", None),
        (200, "Our systems have detected unusual traffic", None),
        (200, "", "LOGIN_REQUIRED"),
    ],
)
def test_is_bot_wall_detects_known_signatures(status, body, playability):
    assert yt.is_bot_wall(status, body, playability) is True


@pytest.mark.parametrize(
    ("status", "body", "playability"),
    [
        (200, "normal watch page", "OK"),
        (404, "not found", None),
        (200, "", None),
    ],
)
def test_is_bot_wall_ignores_normal_responses(status, body, playability):
    assert yt.is_bot_wall(status, body, playability) is False


# ---------------------------------------------------------------------------
# Retry loop
# ---------------------------------------------------------------------------


def test_request_with_rotation_retries_then_returns_last_response(monkeypatch):
    responses = iter([(429, "blocked", None), (429, "still blocked", None)])
    calls = []

    def send():
        calls.append(1)
        return next(responses)

    result = yt.request_with_rotation(
        send, "test", max_attempts=2, rotate=False, log=lambda *_: None
    )

    assert len(calls) == 2
    assert result == (429, "still blocked", None)


def test_request_with_rotation_rotates_once_and_succeeds(monkeypatch):
    rotations = []

    def fake_rotate(generation, control_port, cookie_path, wait_seconds, enabled, log=print):
        rotations.append(generation)
        return True

    monkeypatch.setattr(yt, "_rotate_if_stale", fake_rotate)
    responses = iter([(429, "blocked", None), (200, "ok", None)])

    def send():
        return next(responses)

    result = yt.request_with_rotation(
        send, "test", max_attempts=3, rotate=True, log=lambda *_: None
    )

    assert len(rotations) == 1
    assert result == (200, "ok", None)


# ---------------------------------------------------------------------------
# Track selection and metadata parsing
# ---------------------------------------------------------------------------


def _player_with_tracks(*tracks):
    return {
        "captions": {
            "playerCaptionsTracklistRenderer": {"captionTracks": list(tracks)}
        }
    }


def test_select_caption_track_prefers_manual_english_over_asr():
    player = _player_with_tracks(
        {"languageCode": "fr", "kind": "asr", "baseUrl": "auto-fr"},
        {"languageCode": "en", "kind": "asr", "baseUrl": "auto-en"},
        {"languageCode": "en", "baseUrl": "manual-en"},
    )

    track, track_type = yt.select_caption_track(player)

    assert track["baseUrl"] == "manual-en"
    assert track_type == "manual"


def test_select_caption_track_falls_back_to_asr():
    player = _player_with_tracks(
        {"languageCode": "fr", "kind": "asr", "baseUrl": "auto-fr"},
        {"languageCode": "en", "kind": "asr", "baseUrl": "auto-en"},
    )

    track, track_type = yt.select_caption_track(player)

    assert track["baseUrl"] == "auto-en"
    assert track_type == "auto"


def test_select_caption_track_returns_none_without_english():
    player = _player_with_tracks(
        {"languageCode": "fr", "kind": "asr", "baseUrl": "auto-fr"},
    )

    assert yt.select_caption_track(player) == (None, None)


def test_metadata_from_player_parses_publish_date_and_counts():
    player = {
        "videoDetails": {"title": "A video", "lengthSeconds": "1104", "viewCount": "1234"},
        "microformat": {
            "playerMicroformatRenderer": {"publishDate": "2025-11-30T12:00:00-08:00"}
        },
    }

    info = yt._metadata_from_player(player)

    assert info == {
        "title": "A video",
        "duration": 1104,
        "upload_date": "20251130",
        "view_count": 1234,
        "like_count": 0,
    }


def test_metadata_from_player_tolerates_missing_fields():
    assert yt._metadata_from_player({}) == {
        "title": "",
        "duration": 0,
        "upload_date": "",
        "view_count": 0,
        "like_count": 0,
    }
