"""Tests: the daemon skips bells that are far too late.

When the computer was asleep (or frozen), the `schedule` library runs
every job it missed as soon as the computer wakes up. Without a check,
all bells of the morning would ring at once in the middle of a lesson,
and the Logboek would say "ok" for each of them.
"""

import json
from datetime import datetime, timedelta

import schedule

import schoolbelldaemon as daemon


def test_seconds_late_on_time_and_late():
    now = datetime(2026, 12, 7, 10, 5, 0)
    assert daemon._seconds_late("10:05", now) == 0
    assert daemon._seconds_late("08:30", now) == 95 * 60


def test_seconds_late_bell_from_yesterday():
    # Computer slept from before 23:59 until 10:05 the next day.
    now = datetime(2026, 12, 7, 10, 5, 0)
    assert daemon._seconds_late("23:59", now) == (10 * 60 + 6) * 60


def test_seconds_late_invalid_time():
    assert daemon._seconds_late("nonsense", datetime(2026, 12, 7, 10, 0)) is None


def _record_speel_bel(monkeypatch):
    """Replace speel_bel by a fake that only remembers which bells would ring.
    """
    rung = []
    monkeypatch.setattr(daemon, "speel_bel", lambda bestand, naam="", tijd="": rung.append(tijd))
    return rung


def _point_log_to(tmp_path, monkeypatch):
    """Let the daemon write its log to a temporary file, and return that file.
    """
    monkeypatch.setattr(daemon, "DATA_DIR", str(tmp_path))
    log = tmp_path / "events.jsonl"
    monkeypatch.setattr(daemon, "EVENTS_LOG_PATH", str(log))
    return log


def test_bell_on_time_rings(tmp_path, monkeypatch):
    rung = _record_speel_bel(monkeypatch)
    _point_log_to(tmp_path, monkeypatch)
    daemon.bel_op_tijd("bel.mp3", naam="1e uur", tijd="08:30",
                       now=datetime(2026, 12, 7, 8, 30, 1))
    assert rung == ["08:30"]


def test_bell_a_little_late_still_rings(tmp_path, monkeypatch):
    rung = _record_speel_bel(monkeypatch)
    _point_log_to(tmp_path, monkeypatch)
    daemon.bel_op_tijd("bel.mp3", naam="1e uur", tijd="08:30",
                       now=datetime(2026, 12, 7, 8, 31, 30))
    assert rung == ["08:30"]


def test_bell_far_too_late_is_skipped_and_logged(tmp_path, monkeypatch):
    rung = _record_speel_bel(monkeypatch)
    log = _point_log_to(tmp_path, monkeypatch)
    daemon.bel_op_tijd("bel.mp3", naam="1e uur", tijd="08:30",
                       now=datetime(2026, 12, 7, 10, 5, 0))
    assert rung == []
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assert events[-1]["type"] == "bell"
    assert events[-1]["data"]["status"] == "missed"
    assert events[-1]["data"]["tijd"] == "08:30"


def test_waking_up_after_sleep_rings_nothing(tmp_path, monkeypatch):
    """Whole chain: jobs planned by the daemon, then 'sleep' past them."""
    rung = _record_speel_bel(monkeypatch)
    _point_log_to(tmp_path, monkeypatch)
    now = datetime.now()
    times = [(now - timedelta(minutes=m)).strftime("%H:%M") for m in (95, 55, 15)]
    try:
        for t in times:
            daemon.plan_job_at(t, "bel.mp3", label=f"bel {t}")
        # Pretend the computer slept: every job was due an hour ago.
        for job in schedule.get_jobs("bells"):
            job.next_run = now - timedelta(hours=1)
        schedule.run_pending()
    finally:
        schedule.clear("bells")
    assert rung == []
