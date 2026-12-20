"""Tests for the daemon's heartbeat (the "I'm alive" file).

The writing part (schoolbelldaemon._write_heartbeat) only writes a time to a
file in a few lines, so it gets no test of its own; running the daemon for one
second already uses it. The reading part (webinterface.get_daemon_heartbeat) is
the interesting one, because it must decide 'is the daemon alive?' in several
situations: file missing, file broken, file old, file recent, and
poll_interval_sec set unusually high.

We use monkeypatch to point the heartbeat path to a temporary file, and to
replace Settings.load(), so each test can choose the time limit it is about.
"""

from datetime import datetime, timezone, timedelta

import pytest

import webinterface


@pytest.fixture
def hb_path(tmp_path, monkeypatch):
    """Redirect DAEMON_HEARTBEAT_PATH at a tmp file for the test."""
    p = tmp_path / "daemon_heartbeat.json"
    monkeypatch.setattr(webinterface, "DAEMON_HEARTBEAT_PATH", str(p))
    return p


def _write_heartbeat(path, dt):
    """Helper: write a heartbeat file with a given UTC datetime."""
    import json
    path.write_text(json.dumps({"last_poll_at": dt.isoformat()}))


def test_missing_file_reports_dead(hb_path):
    # No heartbeat written ever -> the dot must be red. last_poll_at
    # is "" so the template can render 'geen heartbeat' in the tooltip.
    hb = webinterface.get_daemon_heartbeat()
    assert hb["alive"] is False
    assert hb["last_poll_at"] == ""
    assert hb["age_seconds"] is None


def test_corrupt_file_reports_dead(hb_path):
    # A half-written file or someone editing it manually shouldn't
    # explode the header — silently treat it as 'no heartbeat'.
    hb_path.write_text("{not valid json")
    hb = webinterface.get_daemon_heartbeat()
    assert hb["alive"] is False
    assert hb["last_poll_at"] == ""


def test_recent_heartbeat_reports_alive(hb_path):
    # Wrote 2 seconds ago at the default poll_interval_sec=2 -> well
    # within the 10-second floor on the freshness threshold.
    _write_heartbeat(hb_path, datetime.now(timezone.utc) - timedelta(seconds=2))
    hb = webinterface.get_daemon_heartbeat()
    assert hb["alive"] is True
    assert hb["age_seconds"] is not None
    assert 0 <= hb["age_seconds"] <= 5  # rough lower bound


def test_old_heartbeat_reports_dead(hb_path):
    # 5 minutes ago — way past any reasonable threshold.
    _write_heartbeat(hb_path, datetime.now(timezone.utc) - timedelta(minutes=5))
    hb = webinterface.get_daemon_heartbeat()
    assert hb["alive"] is False
    assert hb["age_seconds"] >= 5 * 60 - 1


def test_threshold_is_minimum_ten_seconds(hb_path, monkeypatch):
    # With the standard check every 2 seconds, three times that is 6 seconds.
    # We use at least 10 seconds, so one short pause of Python (cleaning up
    # memory) or a slow disk doesn't turn the dot red for a moment. This checks
    # that minimum: a heartbeat of 7 seconds old, with poll_interval=2, still
    # counts as 'alive'.
    _write_heartbeat(hb_path, datetime.now(timezone.utc) - timedelta(seconds=7))
    hb = webinterface.get_daemon_heartbeat()
    assert hb["threshold_seconds"] == 10
    assert hb["alive"] is True


def test_threshold_scales_with_long_poll_interval(hb_path, monkeypatch):
    # Schools that bumped poll_interval_sec to e.g. 30 deserve a
    # proportionally longer freshness window — otherwise the dot
    # would always be red. Threshold = 3 * poll_interval = 90s.
    class _StubSettings:
        """Fake settings with only the one value this test needs."""
        poll_interval_sec = 30
    monkeypatch.setattr(webinterface.Settings, "load", classmethod(lambda cls: _StubSettings()))

    _write_heartbeat(hb_path, datetime.now(timezone.utc) - timedelta(seconds=60))
    hb = webinterface.get_daemon_heartbeat()
    assert hb["threshold_seconds"] == 90
    assert hb["alive"] is True


def test_naive_timestamp_is_treated_as_utc(hb_path):
    # The daemon writes times with a time zone, but if someone ever changes
    # that to datetime.now().isoformat() (no time zone), we must not crash with
    # the error 'can't subtract offset-naive and offset-aware'. This checks
    # that the reader handles that case.
    naive_recent = datetime.utcnow() - timedelta(seconds=2)
    hb_path.write_text(f'{{"last_poll_at": "{naive_recent.isoformat()}"}}')
    hb = webinterface.get_daemon_heartbeat()
    # Don't assert alive — the tz fudge could push a borderline case
    # either way. What we DO want is no exception and a sane shape.
    assert hb["age_seconds"] is not None
    assert isinstance(hb["alive"], bool)
