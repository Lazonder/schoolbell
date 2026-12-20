"""
Tests for two daemon fixes found on a laptop install:

1. Audio retry. When pygame.mixer.init() fails at boot (sound card
   not usable yet), speel_bel() must try again at the bell moment
   instead of failing with 'mixer not initialized' all day.
2. HTTP retry. When Gunicorn closes a keep-alive connection at the
   moment the daemon reuses it, the GET must be retried over a fresh
   connection instead of failing with 'Remote end closed connection
   without response'.
"""

import json
import socket
import threading

import pygame
import pytest
import requests

import schoolbelldaemon as daemon


# ---------------------------------------------------------------------------
# Audio: speel_bel() retries the mixer init
# ---------------------------------------------------------------------------


class FakeMusic:
    """Stand-in for pygame.mixer.music that records what was called."""

    def __init__(self):
        """Start with nothing loaded and nothing played."""
        self.loaded = None
        self.played = False

    def set_volume(self, v):
        """Pretend to set the volume (does nothing)."""
        pass

    def load(self, path):
        """Remember which file was loaded."""
        self.loaded = path

    def play(self):
        """Remember that play() was called."""
        self.played = True

    def get_busy(self):
        """Say the sound is not playing (any more)."""
        # Tells the stop-flag watcher thread the sound already ended,
        # so it exits straight away.
        return False


@pytest.fixture
def bell_env(tmp_path, monkeypatch):
    """Point the daemon at a tmp audio dir + events log, fake the mixer."""
    audio_dir = tmp_path / "geluiden"
    audio_dir.mkdir()
    (audio_dir / "bel.mp3").write_bytes(b"not really audio")
    data_dir = tmp_path / "data"
    monkeypatch.setattr(daemon, "AUDIO_DIR", str(audio_dir))
    monkeypatch.setattr(daemon, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(daemon, "EVENTS_LOG_PATH", str(data_dir / "events.jsonl"))
    monkeypatch.setattr(daemon, "STOP_FLAG_PATH", str(data_dir / "stop_playback"))
    music = FakeMusic()
    monkeypatch.setattr(pygame.mixer, "music", music)
    return {"events": data_dir / "events.jsonl", "music": music}


def _read_events(path):
    """Read the log file: one dict per line."""
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_bell_retries_mixer_init_and_plays(bell_env, monkeypatch):
    # Boot-time init failed earlier, so the mixer is not ready. At the
    # bell moment the sound card works again: init succeeds, bell rings.
    state = {"ready": False, "init_calls": 0}

    def fake_init():
        """Fake mixer start that works: count the call and mark the mixer as
        ready.
        """
        state["init_calls"] += 1
        state["ready"] = True

    monkeypatch.setattr(pygame.mixer, "get_init", lambda: state["ready"])
    monkeypatch.setattr(pygame.mixer, "init", fake_init)

    daemon.speel_bel("bel.mp3", naam="1e uur", tijd="08:30")

    assert state["init_calls"] == 1
    assert bell_env["music"].played is True
    events = _read_events(bell_env["events"])
    assert events[-1]["data"]["status"] == "ok"


def test_bell_logs_real_reason_when_audio_stays_unavailable(bell_env, monkeypatch):
    # Sound card still not usable: log an error that carries the real
    # reason from SDL/ALSA, not pygame's vague 'mixer not initialized'.
    def failing_init():
        """Fake mixer start that fails, like when the sound card can't be opened.
        """
        raise pygame.error("ALSA: Couldn't open audio device: Permission denied")

    monkeypatch.setattr(pygame.mixer, "get_init", lambda: None)
    monkeypatch.setattr(pygame.mixer, "init", failing_init)

    daemon.speel_bel("bel.mp3", naam="1e uur", tijd="08:30")

    assert bell_env["music"].loaded is None
    event = _read_events(bell_env["events"])[-1]["data"]
    assert event["status"] == "error"
    assert event["naam"] == "1e uur"
    assert "Audio device not available" in event["message"]
    assert "Permission denied" in event["message"]


def test_bell_skips_init_when_mixer_already_ready(bell_env, monkeypatch):
    # Normal case: mixer was initialised at boot. No second init.
    def unexpected_init():
        """Must never be called: makes the test fail if the mixer is started
        again.
        """
        raise AssertionError("init should not be called")

    monkeypatch.setattr(pygame.mixer, "get_init", lambda: (44100, -16, 2))
    monkeypatch.setattr(pygame.mixer, "init", unexpected_init)

    daemon.speel_bel("bel.mp3", naam="1e uur", tijd="08:30")

    assert bell_env["music"].played is True


# ---------------------------------------------------------------------------
# HTTP: a dropped keep-alive connection is retried
# ---------------------------------------------------------------------------


def _start_flaky_server(drop_first_n):
    """Tiny web server on 127.0.0.1 that closes the first N connections without
    answering, and then answers normally.

    'Closed without an answer' is exactly what the daemon sees when Gunicorn
    closes a connection that was waiting (keep-alive) at the moment the next
    request arrives.
    """
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    srv.settimeout(5)
    port = srv.getsockname()[1]

    def serve():
        """Tiny web server: drop the first connections without an answer, then
        answer normally.
        """
        for i in range(drop_first_n + 1):
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                conn.recv(65536)  # read the request
                if i < drop_first_n:
                    continue  # close without a response
                body = b'{"ok": true}'
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                    b"Connection: close\r\n\r\n" + body
                )
        srv.close()

    threading.Thread(target=serve, daemon=True).start()
    return f"http://127.0.0.1:{port}/api/effectief-rooster"


def test_plain_session_fails_on_dropped_connection():
    # Check first that the fake server really causes the error from the
    # Logboek: a session without retries gives up straight away.
    url = _start_flaky_server(drop_first_n=1)
    with pytest.raises(requests.exceptions.ConnectionError) as exc:
        requests.Session().get(url, timeout=5)
    assert "Remote end closed connection" in str(exc.value)


def test_daemon_session_retries_dropped_connection():
    url = _start_flaky_server(drop_first_n=1)
    r = daemon._http.get(url, timeout=5)
    assert r.status_code == 200
    assert r.json() == {"ok": True}
