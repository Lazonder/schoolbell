#!/usr/bin/env python3
"""The daemon: the background program that rings the bells.

It runs all the time (systemd starts it when the computer starts). Every few
seconds it asks the web app for today's bell schedule, plans the bells with the
`schedule` library, and plays the sounds with pygame at the right moments. It
also writes a heartbeat file (so the web app can show that it is alive), and
refreshes the school holiday data about once a month.
"""

import os, sys, json, threading, signal, time
from datetime import datetime, timezone, date, time as dtime, timedelta
import requests         # pip install requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import schedule         # pip install schedule
import pygame           # pip install pygame-ce (imported as pygame)
from core.audio_files import _watch_stop_flag
from settings_store import CONFIG_PATH, Settings

# === Paths and fixed values ===
# First choice: the SCHOOLBELL_BASE_DIR environment variable (a setting that is
# given to the program from outside). Otherwise: the folder this file is in.
# This used to be fixed to "/home/pi/schoolbell".
BASE_DIR = os.environ.get("SCHOOLBELL_BASE_DIR") or os.path.dirname(os.path.abspath(__file__))
AUDIO_DIR = os.path.join(BASE_DIR, "static", "geluiden")
DATA_DIR = os.path.join(BASE_DIR, "data")
EVENTS_LOG_PATH = os.path.join(DATA_DIR, "events.jsonl")
VAKANTIES_PATH = os.path.join(DATA_DIR, "vakanties.json")
# State of the automatic refresh of the holiday data, in a small JSON file
# (JSON: the text format of the data files): when we last tried, and whether it
# worked. With it we (a) don't try too often, and (b) can still show on the
# website and in the log when the last successful refresh was.
VAKANTIES_FETCH_STATE_PATH = os.path.join(DATA_DIR, "vakanties_fetch_state.json")
# Tiny "I'm alive" file that the daemon (this program: it runs in the
# background and rings the bells) writes again on every round of its check
# loop. The web app reads it to show a green or red dot in the header, so the
# admin can see at a glance whether the daemon still runs. The file only holds
# one time stamp, so writing it costs almost nothing, even when
# poll_interval_sec (how often we check) is set low.
DAEMON_HEARTBEAT_PATH = os.path.join(DATA_DIR, "daemon_heartbeat.json")
# Stop flag: the Stop button on the Geluiden page touches this file (gives it a
# new time stamp). For every bell, speel_bel() starts a watcher thread (a small
# task that runs alongside the rest of the program). It stops the sound when
# the flag's time stamp is newer than the moment the sound started. The web app
# uses the same trick for test sounds. See core/audio_files.py for the full
# story.
STOP_FLAG_PATH = os.path.join(DATA_DIR, "stop_playback")

# === Settings (can be reloaded) ===
settings = Settings.load()
print("[BOOT] Polling interval (sec):", settings.poll_interval_sec)
stop_event = threading.Event()

# Debug switch for extra log messages (for example 'No changes in day schedule'
# on every check). Off by default, to keep journalctl (the system log of Linux)
# clean.
DEBUG = os.getenv("SCHOOLBELL_DAEMON_DEBUG", "0").strip().lower() in ("1", "true", "yes", "on")

# Wait this long before trying again after a failed fetch. It used to be 5
# minutes. That is fine during the day, but too long right after the computer
# starts: if the daemon starts just before the first bell and the very first
# request fails (for example because nginx is not ready yet), waiting 5 minutes
# could mean missing that first bell. 1 minute gives 5 tries in those 5
# minutes: enough time to recover, without missing the next bell.
BACKOFF_ON_ERROR = 60          # seconds

API_BASE = os.getenv("API_BASE", "http://127.0.0.1:5000")
API_USER = os.getenv("SCHOOLBELL_WEB_USER")
API_PASS = os.getenv("SCHOOLBELL_WEB_PASS")  # plain password (not a hash): the daemon logs in

# Stop right away if the login details are missing. Otherwise _http.auth would
# be (None, None), and the first request would end with an unclear error
# message. This way systemd (the part of Linux that starts the daemon) gets a
# clear message in the log, and a daemon that keeps restarting is easier to
# understand.
if not API_USER or not API_PASS:
    print(
        "[FATAL] SCHOOLBELL_WEB_USER and/or SCHOOLBELL_WEB_PASS not set. "
        "See /etc/schoolbell/daemon.env (or run install.sh again).",
        file=sys.stderr,
    )
    sys.exit(1)

# --- HTTP session (login + TLS check) ---
# HTTP is the language browsers and web servers speak; the session keeps the
# login and the connection between requests. By default, requests checks the
# TLS certificate against the list of trusted certificates on this computer
# (TLS is the encryption behind https; the certificate proves that the server
# is who it says it is). This only matters if API_BASE starts with https. With
# http (the install.sh default: http://127.0.0.1:5000) the check does nothing.
# If someone later uses a self-made (self-signed) certificate, they can set
# SCHOOLBELL_API_VERIFY_TLS=0. DO NOT switch the check off for a real https
# setup.
_http = requests.Session()
_http.auth = (API_USER, API_PASS)

# Retry a failed GET request (a request that only reads) once or twice before
# giving up.
#
# Background: the session keeps its connection to Gunicorn (the program that
# runs the web app) open between checks ("keep-alive"), so it doesn't have to
# set up a new connection every two seconds. Gunicorn closes a connection that
# has done nothing for 2 seconds (its standard keep-alive time). With
# poll_interval_sec = 2 the daemon sometimes sends its next request at the
# exact moment Gunicorn closes the connection. The request then fails with
# "Remote end closed connection without response", and the check loop waits
# BACKOFF_ON_ERROR (60 s) before it tries again. A quick retry over a new
# connection fixes this. Only GET is retried: fetching the schedule twice does
# no harm.
_retry = Retry(
    total=2,
    connect=2,
    read=2,
    backoff_factor=0.5,
    allowed_methods=frozenset({"GET"}),
)
_http.mount("http://", HTTPAdapter(max_retries=_retry))
_http.mount("https://", HTTPAdapter(max_retries=_retry))
if os.getenv("SCHOOLBELL_API_VERIFY_TLS", "1").strip().lower() in ("0", "false", "no", "off"):
    _http.verify = False
    # The TLS check is off: hide the InsecureRequestWarning that requests would
    # otherwise print for every request.
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    print("[WARN] TLS verification is DISABLED (SCHOOLBELL_API_VERIFY_TLS=0).", file=sys.stderr)

# --- Reload switch (reload the settings without restarting) ---
_reload_settings = False


def _config_mtime() -> float | None:
    """Return the time config.json was last changed, or None when it is missing.

    The 'mtime' (modification time) is a time stamp the computer keeps for
    every file: when was this file last changed? Comparing it is a very cheap
    way to ask "did anyone save new settings?", without reading the whole file
    every two seconds. The check loop uses it to notice that the web app saved
    new settings. settings_store.save() always puts a complete new file in
    place (via a temporary file and os.replace), and that always gives the file
    a new mtime. So 'mtime changed' reliably means 'the content may have
    changed'.
    """
    try:
        return os.stat(CONFIG_PATH).st_mtime
    except OSError:
        return None
def _on_sighup(signum, frame):
    """Handle the SIGHUP signal.

    A signal is a short message from the operating system to a running program.
    An admin can send SIGHUP to ask the daemon to reload its settings without
    restarting. We only set a flag (a yes/no marker) here; the main loop sees
    the flag and does the actual reload.
    """
    global _reload_settings
    _reload_settings = True
    print("[SIGHUP] Reload settings requested.")

signal.signal(signal.SIGHUP, _on_sighup)

def _on_sigterm(signum, frame):
    """Handle a stop request from the operating system.

    Called when the system sends SIGTERM (normal shutdown) or when the
    user presses Ctrl-C (SIGINT). We stop any audio that is playing and
    set the stop flag so the main loop exits cleanly.
    """
    print("[SIGTERM] Stop requested, daemon shutting down...")
    stop_event.set()
    try:
        pygame.mixer.music.stop()
    except Exception:
        pass
    try:
        pygame.mixer.quit()
    except Exception:
        pass

signal.signal(signal.SIGTERM, _on_sigterm)
signal.signal(signal.SIGINT, _on_sigterm)

# --- Heartbeat ----------------------------------------------------------------
def _write_heartbeat() -> None:
    """Write the current time to the heartbeat file, in UTC (world time, without a
    time zone).

    Called once per round of the check loop. Deliberately simple: we write the
    file directly, without first writing a temporary file. The reader treats a
    missing or broken file as 'no recent heartbeat', and a half-written file is
    overwritten in the next round anyway.
    """
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        payload = {
            "last_poll_at": datetime.now(timezone.utc).isoformat(),
        }
        with open(DAEMON_HEARTBEAT_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception as e:
        # Not serious: a failed heartbeat write must not stop the bell loop.
        print(f"[WARN] heartbeat write failed: {e}")

# --- Logging bell events (the Logboek page reads them) ---
def log_bell_event(data: dict):
    """Write a bell event to the shared log file (events.jsonl).

    Called after every bell attempt, whether it succeeded or failed.
    The log file is shared with the web interface so the admin can
    see past bell events in the Logboek page.
    """
    rec = {"ts": datetime.now(timezone.utc).isoformat(),
           "type": "bell", "data": data}
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(EVENTS_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        print("[WARN] log_bell_event failed:", e)

# === Audio initialization / volume ===
def init_audio() -> str | None:
    """Set up the pygame audio system, so the computer can play sound files.

    Called once at startup, and again by speel_bel() when the mixer (the part
    of pygame that plays sound) is not ready yet. If something goes wrong (for
    example, no sound card is found), we print a warning but do not crash: the
    daemon keeps running and tries again at the next bell.

    Returns None when the mixer is ready, otherwise the error text, so the
    caller can put the real reason in the Logboek.
    """
    try:
        pygame.mixer.init()
        print("[INFO] pygame.mixer init ok")
        apply_playback_volume()  # set volume immediately from settings
        return None
    except Exception as e:
        print(f"[WARN] pygame.mixer init failed: {e}")
        return str(e)

def apply_playback_volume():
    """Set only the pygame playback volume (0.0 = silent, 1.0 = full)."""
    try:
        v = max(0, min(100, int(settings.volume_percent))) / 100.0
    except Exception:
        v = 0.7
    try:
        pygame.mixer.music.set_volume(v)
        print(f"[INFO] Playback volume set to {int(v*100)}% (pygame).")
    except Exception as e:
        print(f"[WARN] set_volume failed: {e}")

def speel_bel(bestand: str, naam: str = "", tijd: str = ""):
    """Play a sound file, and write 'ok' or 'error' to the log (events.jsonl).
    """
    pad = os.path.join(AUDIO_DIR, bestand)
    print(f"[BELL] {datetime.now().strftime('%H:%M:%S')} → {pad}")
    if not os.path.exists(pad):
        msg = f"File not found: {pad}"
        print(f"[ERROR] {msg}")
        log_bell_event({"status": "error", "naam": naam, "tijd": tijd,
                        "bestand": bestand, "message": msg})
        return
    # Make sure the audio system is ready. The first init_audio() call runs
    # when the daemon starts, which is usually when the computer starts. At
    # that moment the sound card may not be usable yet (laptop: nobody has
    # logged in, so the account has no access to the sound card yet; Raspberry
    # Pi: a speaker on a USB port that is only found a few seconds later).
    # Without this retry the mixer stays 'not initialized' until the daemon is
    # restarted, and every bell of the day fails. The web app already does the
    # same for test sounds (_play_via_pygame).
    if not pygame.mixer.get_init():
        err = init_audio()
        if err is not None:
            msg = f"Audio device not available: {err}"
            print(f"[ERROR] {msg}")
            log_bell_event({"status": "error", "naam": naam, "tijd": tijd,
                            "bestand": bestand, "message": msg})
            return
    try:
        # Set the volume for every bell (in case the setting just changed).
        apply_playback_volume()

        pygame.mixer.music.load(pad)
        started_at = time.time()
        pygame.mixer.music.play()
        # Watch the stop flag while this bell plays, so the Stop button on the
        # Geluiden page can cut off a long sound halfway (for example an
        # announcement over the speakers). This is a daemon thread (a helper
        # task that stops when the program stops); it ends by itself when the
        # sound is finished.
        threading.Thread(
            target=_watch_stop_flag,
            args=(STOP_FLAG_PATH, started_at),
            name="StopFlagWatcher",
            daemon=True,
        ).start()
        # Don't wait here; the sound keeps playing in the background.
        log_bell_event({"status": "ok", "naam": naam, "tijd": tijd, "bestand": bestand})
    except Exception as e:
        print(f"[ERROR] Playback failed: {e}")
        log_bell_event({"status": "error", "naam": naam, "tijd": tijd,
                        "bestand": bestand, "message": str(e)})

# === Late bells ===

# A bell that would ring more than this many seconds after its planned
# time is skipped. When the computer was asleep (suspend) or frozen,
# the `schedule` library runs every job it missed as soon as it wakes
# up. Without this limit, all bells of the morning would ring at once,
# in the middle of a lesson. Two minutes is plenty for normal delays:
# the main loop checks for due jobs once per second.
MAX_BELL_DELAY_SEC = 120


def _seconds_late(tijd: str, now: datetime) -> float | None:
    """How many seconds after its planned time does this bell ring now?

    ``tijd`` is the planned clock time ("HH:MM"). The planned moment is
    that clock time today, unless that is still in the future: then the
    bell must be from yesterday (the computer slept through midnight).
    Returns None when ``tijd`` is not a valid time.

    Examples, with now = 10:05 today:
      "08:30" -> 5700.0 (95 minutes late)
      "23:59" -> 36360.0 (yesterday 23:59, 10 hours 6 minutes late)
    """
    try:
        planned_time = datetime.strptime(tijd, "%H:%M").time()
    except (TypeError, ValueError):
        return None
    planned = datetime.combine(now.date(), planned_time)
    if planned > now:
        planned -= timedelta(days=1)
    return (now - planned).total_seconds()


def bel_op_tijd(bestand: str, naam: str = "", tijd: str = "", now: datetime | None = None):
    """The job (planned task) that the `schedule` library runs at a bell moment.

    Rings the bell with speel_bel(), unless the bell is more than
    MAX_BELL_DELAY_SEC too late. A skipped bell is written to the Logboek with
    status "missed", so the admin can see what happened. ``now`` can be passed
    in by tests; normally it is the current time.
    """
    if now is None:
        now = datetime.now()
    late = _seconds_late(tijd, now)
    if late is not None and late > MAX_BELL_DELAY_SEC:
        msg = (
            f"Bell skipped: {int(late // 60)} min too late "
            f"(was the computer asleep or busy?)"
        )
        print(f"[WARN] {naam or tijd}: {msg}")
        log_bell_event({"status": "missed", "naam": naam, "tijd": tijd,
                        "bestand": bestand, "message": msg})
        return
    speel_bel(bestand, naam=naam, tijd=tijd)


# === Schedule / reschedule ===

# This daemon runs two threads (two tasks executing at the same time
# within one program): the main thread fires the bell jobs, and the
# poller thread fetches the schedule and rebuilds the job list. The
# `schedule` library was not written for that: its job list is a
# plain Python list, and changing a list while another thread is
# walking through it can crash or skip/double-run jobs.
#
# The fix is a lock: a "talking stick" that only one thread can hold
# at a time. Every touch of the `schedule` module first takes this
# lock, so the two threads can never work on the job list at the
# same moment. It's an RLock ("re-entrant lock" — the thread that
# already holds it may take it again without blocking itself),
# because apply_day_schedule holds it for the whole rebuild while
# calling cancel_all_jobs/plan_job_at, which each take it too. With
# a plain Lock the thread would wait forever on itself there.
_schedule_lock = threading.RLock()


def cancel_all_jobs():
    """Remove all currently scheduled bell jobs.

    Called before loading a new day's schedule so old jobs do not
    keep firing after the schedule changes.
    """
    with _schedule_lock:
        schedule.clear('bells')
    print("[INFO] All bell jobs cancelled.")

def plan_job_at(hhmm: str, audio_file: str, label: str = ""):
    """Plan a bell at HH:MM, with an optional name (label)."""
    try:
        datetime.strptime(hhmm, "%H:%M")
    except ValueError:
        print(f"[WARN] Invalid time format (HH:MM) for job: {hhmm} ({label})")
        return
    # bel_op_tijd checks that the bell is not far too late, then calls
    # speel_bel. Name and time are passed along for clean logging.
    with _schedule_lock:
        schedule.every().day.at(hhmm).do(
            bel_op_tijd, bestand=audio_file, naam=label, tijd=hhmm
        ).tag('bells')
    lbl = f" ({label})" if label else ""
    print(f"[PLAN] {hhmm} → {audio_file}{lbl}")

def _subtract_minutes(hhmm: str, minutes: int) -> str | None:
    """Return hhmm minus N minutes as 'HH:MM', or None if the result would fall
    before midnight (on the previous day).

    None on purpose: `schedule` rings every day at the given time, so a warning
    before midnight would ring on the wrong day. Example of this special case:
    a bell at 00:30 with a warning 60 minutes earlier. We then just skip the
    warning, instead of trying to work across two days.
    """
    try:
        h, m = hhmm.split(":")
        total = int(h) * 60 + int(m) - int(minutes)
    except (ValueError, AttributeError):
        return None
    if total < 0:
        return None
    return f"{total // 60:02d}:{total % 60:02d}"


def apply_day_schedule(momenten: list[dict]):
    """Replace all planned bells by the given moments of today.

    momenten is a list of dicts with these keys:

        tijd:         "HH:MM"
        naam:         name to show (optional)
        bestand:      name of the sound file
        warn_min:     number (optional): ring a warning this many minutes earlier
        warn_bestand: text (optional): the sound file for the warning

    The whole rebuild holds _schedule_lock, so run_pending() in the main thread
    never sees the half-finished state between clearing the list and adding the
    new bells.
    """
    count = 0
    warn_count = 0
    with _schedule_lock:
        cancel_all_jobs()
        for m in sorted(momenten, key=lambda x: x.get("tijd", "")):
            t = (m.get("tijd") or "").strip()
            f = (m.get("bestand") or "").strip()
            nm = (m.get("naam") or "").strip()
            if not (t and f):
                continue
            plan_job_at(t, f, label=nm)
            count += 1

            # Optional warning bell: rings warn_min minutes earlier with the
            # sound warn_bestand. The web app already checks the range 1..60
            # and removes half-filled warnings (only one of the two set), so
            # here we only check that both are there.
            warn_min = m.get("warn_min")
            warn_f = (m.get("warn_bestand") or "").strip()
            if warn_min and warn_f:
                warn_t = _subtract_minutes(t, int(warn_min))
                if warn_t is None:
                    print(
                        f"[WARN] Skipping warning for {nm or t}: "
                        f"{warn_min} min before {t} crosses midnight."
                    )
                    continue
                plan_job_at(warn_t, warn_f, label=f"{nm} (waarschuwing)")
                warn_count += 1

    suffix = f", {warn_count} warnings" if warn_count else ""
    print(f"[INFO] {count} moments scheduled for today{suffix}.")

# === Helper functions for poller ===
def _local_next_midnight(now: datetime) -> datetime:
    """Return the datetime for midnight at the very start of tomorrow.

    Used to decide how long the daemon should sleep: never past midnight,
    because a new day might have a different bell schedule.
    """
    tomorrow = now.date() + timedelta(days=1)
    return datetime.combine(tomorrow, dtime(0, 0, 0))

def fetch_effective_schedule() -> dict | None:
    """Fetch today's bell schedule from the web app's API (Application Programming
    Interface: web addresses meant for programs, not for people).

    Returns a dict with the keys datum, bron, rooster_naam and momenten (a
    list), or None when there are no bells today (HTTP answer 204, "no
    content", or an empty list).
    """
    try:
        r = _http.get(f"{API_BASE}/api/effectief-rooster",
                      params={"empty_204": "1"}, timeout=10)
        if r.status_code == 204:
            return None
        r.raise_for_status()
        data = r.json()
        if not data.get("rooster_naam") or not data.get("momenten"):
            return None
        return data
    except requests.exceptions.SSLError as e:
        print(f"[WARN] fetch_effective_schedule TLS: {e}")
        log_bell_event({"status": "error", "message": f"TLS error: {e}"})
        raise
    except requests.exceptions.RequestException as e:
        print(f"[WARN] fetch_effective_schedule HTTP: {e}")
        log_bell_event({"status": "error", "message": f"HTTP error: {e}"})
        raise
    except Exception as e:
        print(f"[WARN] fetch_effective_schedule: {e}")
        log_bell_event({"status": "error", "message": f"Unexpected: {e}"})
        raise

def _signature(payload: dict) -> str:
    """A short fingerprint (hash) of rooster_naam and momenten.

    If the fingerprint is the same as last time, the schedule did not change
    and the planned bells don't need to be rebuilt.
    """
    import hashlib
    core = {
        "rooster_naam": payload.get("rooster_naam", ""),
        "momenten": payload.get("momenten", []),
    }
    s = json.dumps(core, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()

# === How often to refresh the holiday data ===
# Refresh the holiday data when the last successful refresh was more than this
# many days ago. About 30 days, for two reasons:
# 1. Rijksoverheid publishes about 5 school years ahead, so one missed refresh
#    is never a real problem. The data we have stays valid for most of the
#    year.
# 2. Using one fixed date (for example August 1) was fragile: a network problem
#    or a restart on exactly that day would cost us a whole year. With a check
#    every 30 days we get about 12 chances per year to pick up changes,
#    including the switch to a new school year that target_schooljaar() makes
#    on August 1 (the next monthly refresh picks up the new year).
VAKANTIES_REFRESH_INTERVAL_DAYS = 30

# Minimum time between two refresh *attempts*. Without it, a failed refresh (no
# network, rijksoverheid.nl down, a new install without internet) would be
# retried on every round of the check loop. With the standard poll_interval_sec
# of 2 that would mean bombarding the site with 5 requests every 2 seconds
# until it works. One try per hour is plenty: the data stays valid for months,
# so a slower recovery does not matter.
VAKANTIES_RETRY_MIN_INTERVAL_SEC = 60 * 60  # 1 hour

def _load_vakanties_fetch_state() -> dict:
    """Read the small JSON file with the refresh state. A missing or broken file
    gives an empty dict.
    """
    try:
        with open(VAKANTIES_FETCH_STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    except Exception as e:
        print(f"[WARN] Could not read {VAKANTIES_FETCH_STATE_PATH}: {e}")
        return {}

def _save_vakanties_fetch_state(state: dict) -> None:
    """Save the refresh state safely.

    Same trick as elsewhere: write a temporary file, then put it in place with
    os.replace. If the power fails halfway, the old file stays intact.
    """
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = VAKANTIES_FETCH_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, VAKANTIES_FETCH_STATE_PATH)
    except Exception as e:
        print(f"[WARN] Could not write {VAKANTIES_FETCH_STATE_PATH}: {e}")

def _should_refresh_vakanties_today(today: date, state: dict, now: datetime | None = None) -> bool:
    """Should we try to refresh the holiday data now?

    Two rules, and both must say yes:
    1. Last success: refresh only if the last *successful* refresh was
       VAKANTIES_REFRESH_INTERVAL_DAYS or more ago (or never). A broken or
       unreadable state file counts as 'never refreshed'.
    2. Not too often: after any attempt (successful or not), wait at least
       VAKANTIES_RETRY_MIN_INTERVAL_SEC before trying again. So an install
       without network, or with the site down, does not retry on every round of
       the check loop.

    ``now`` can be passed in by tests; by default it is the current UTC time.

    There is no special date in the year. The start of a new school year works
    by itself: target_schooljaar() switches on August 1, so the next monthly
    refresh after that picks up the new year. Rijksoverheid publishes 5 years
    ahead anyway, so we don't need an exact day.
    """
    last_iso = state.get("last_success_at", "")
    if last_iso:
        try:
            last_date = datetime.fromisoformat(last_iso.replace("Z", "+00:00")).date()
            if (today - last_date).days < VAKANTIES_REFRESH_INTERVAL_DAYS:
                return False
        except ValueError:
            # Broken time stamp: treat it as 'never refreshed'. Better to try
            # once than to quietly never refresh again.
            pass

    # Not too often. A broken or missing last_attempt_at means we can't prove
    # there was a recent attempt, so we allow the refresh.
    attempt_iso = state.get("last_attempt_at", "")
    if not attempt_iso:
        return True
    try:
        last_attempt = datetime.fromisoformat(attempt_iso.replace("Z", "+00:00"))
    except ValueError:
        return True
    if last_attempt.tzinfo is None:
        last_attempt = last_attempt.replace(tzinfo=timezone.utc)
    if now is None:
        now = datetime.now(timezone.utc)
    return (now - last_attempt).total_seconds() >= VAKANTIES_RETRY_MIN_INTERVAL_SEC

def _maybe_refresh_vakanties() -> None:
    """If it is time, fetch the holiday data from rijksoverheid.nl and add it to
    vakanties.json.

    'Time' means: 30 or more days since the last successful refresh, or never
    refreshed.

    It fetches the current school year plus the next 4 (5 years). Each year
    stands on its own: if one year fails (for example error 404, page not
    found), the others are still saved. A year that worked before but fails
    this time keeps its last good data (see combined_payload(...,
    previous=...)).

    For the state file, 'successful' means: at least one school year was
    fetched and saved. If all 5 years fail, it counts as a failure:
    state.last_error is filled in, last_success_at stays the same, and we try
    again in a later round (but not more than once per hour).
    """
    if not settings.vakanties_scrape_enabled:
        # The main switch is off. Skip quietly. The status box on the
        # Voorkeuren page already shows this to the admin, so we don't need to
        # fill the log with it on every round.
        return

    today = date.today()
    state = _load_vakanties_fetch_state()
    if not _should_refresh_vakanties_today(today, state):
        return

    # Import here and not at the top (a "lazy import"), so beautifulsoup4 (the
    # library that reads web pages) is only loaded when a refresh really
    # happens.
    try:
        import vakanties_fetcher
    except ImportError as e:
        print(f"[WARN] vakanties_fetcher not importable: {e}")
        return

    targets = vakanties_fetcher.schooljaren_to_fetch(today)
    print(
        f"[INFO] Vakanties refresh due: fetching {len(targets)} schooljaren "
        f"({', '.join(targets)}) from rijksoverheid.nl"
    )

    now_iso = datetime.now(timezone.utc).isoformat()
    state["last_attempt_at"] = now_iso
    state["last_attempt_schooljaren"] = list(targets)

    # Read the existing file (if there is one), so years that fail this time
    # keep their old data.
    previous = None
    if os.path.exists(VAKANTIES_PATH):
        try:
            with open(VAKANTIES_PATH, "r", encoding="utf-8") as f:
                previous = vakanties_fetcher.migrate_legacy_format(json.load(f))
        except Exception as e:
            print(f"[WARN] Could not read existing {VAKANTIES_PATH}: {e}")
            previous = None

    successes, failures = vakanties_fetcher.fetch_and_parse_multi(targets)

    if not successes:
        # Everything failed: leave the file alone. Save the state and write an
        # event, so the status box can show 'last attempt failed', even though
        # the data on disk is still valid.
        first_err = failures[0][1] if failures else "unknown"
        state["last_error"] = first_err
        state["last_failed_schooljaren"] = [s for s, _ in failures]
        _save_vakanties_fetch_state(state)
        print(f"[WARN] Vakanties refresh: all {len(targets)} years failed. First: {first_err}")
        log_bell_event({
            "status": "error",
            "message": f"vakanties refresh failed for all {len(targets)} years: {first_err}",
        })
        return

    payload = vakanties_fetcher.combined_payload(successes, previous=previous)
    vakanties_fetcher.write_atomically(VAKANTIES_PATH, payload)

    state["last_success_at"] = now_iso
    state["last_success_schooljaren"] = sorted(successes.keys())
    state["last_failed_schooljaren"] = [s for s, _ in failures]
    state["last_error"] = "" if not failures else f"Partial: {len(failures)} of {len(targets)} failed"
    _save_vakanties_fetch_state(state)

    if failures:
        print(
            f"[INFO] Vakanties refresh: {len(successes)}/{len(targets)} OK "
            f"({', '.join(sorted(successes.keys()))}); "
            f"failed: {', '.join(s for s, _ in failures)}"
        )
        log_bell_event({
            "status": "warning",
            "message": (
                f"vakanties refresh partial: "
                f"{len(successes)}/{len(targets)} years OK"
            ),
        })
    else:
        print(f"[INFO] Vakanties refresh OK for all {len(successes)} years")
        log_bell_event({
            "status": "ok",
            "message": f"vakanties refresh OK ({len(successes)} years)",
        })

# === Check loop (with adjustable interval and reload on SIGHUP) ===
def schedule_poller_loop():
    """The main loop that keeps the daemon running.

    On every iteration it:
    1. Writes a heartbeat timestamp so the web interface knows it is alive.
    2. Reloads settings if the admin asked for it (via SIGHUP).
    3. Checks whether the vacation data needs refreshing.
    4. Fetches today's bell schedule from the web API.
    5. Updates the scheduled jobs if the schedule changed.
    6. Sleeps until the next check (but never past midnight).
    """
    global settings, _reload_settings
    last_sig = None
    last_config_mtime = _config_mtime()

    while not stop_event.is_set():
        now = datetime.now()

        # 0) Heartbeat: tell the web app (and any outside monitoring) that
        # we're alive. Done at the start of every round, so the time stamp
        # shows when the work started, not when it ended. That gives a more
        # precise 'how old is this?'.
        _write_heartbeat()

        # 1) Reload the settings after SIGHUP, or when config.json changed on
        # disk. The mtime check is what makes the Voorkeuren page work: the web
        # app saves config.json, and without this check the daemon would keep
        # using the old volume (and the old check interval) until someone sent
        # SIGHUP by hand or restarted it, which no admin ever did.
        config_mtime = _config_mtime()
        if _reload_settings or config_mtime != last_config_mtime:
            try:
                settings = Settings.load()
                print(f"[RELOAD] Settings reloaded: poll={settings.poll_interval_sec}s, volume={settings.volume_percent}%")
                apply_playback_volume()
            except Exception as e:
                print("[WARN] Settings reload failed:", e)
            last_config_mtime = config_mtime
            _reload_settings = False

        # 2) Check whether the holiday data needs a refresh (about once a
        # month). This is cheap (reading one tiny file and comparing dates), so
        # doing it every round is fine. The date check makes sure the actual
        # download only happens every VAKANTIES_REFRESH_INTERVAL_DAYS.
        try:
            _maybe_refresh_vakanties()
        except Exception as e:
            # Just in case: a failed refresh must never stop the bell loop.
            print(f"[WARN] Unexpected error in _maybe_refresh_vakanties: {e}")

        try:
            data = fetch_effective_schedule()
            if data is None:
                sig = "NO-SCHEDULE"
                if sig != last_sig:
                    cancel_all_jobs()
                    print(f"[INFO] {date.today()}: no schedule active.")
                    last_sig = sig
            else:
                sig = _signature(data)
                if sig != last_sig:
                    apply_day_schedule(data["momenten"])
                    print(f"[INFO] Day schedule loaded: {data['rooster_naam']} ({len(data['momenten'])} moments)")
                    last_sig = sig
                elif DEBUG:
                    print("[DEBUG] No changes in day schedule.")

            # 3) How long to sleep: poll_interval_sec from the settings, but
            # never past midnight, so the new day's schedule is picked up in
            # time.
            next_midnight = _local_next_midnight(now)
            to_midnight = max(1, int((next_midnight - now).total_seconds()))
            sleep_s = max(1, min(int(settings.poll_interval_sec), to_midnight))
            stop_event.wait(sleep_s)

        except Exception:
            # Error while fetching or reading: wait longer before the next try,
            # but stay stoppable.
            stop_event.wait(BACKOFF_ON_ERROR)

# === Main ===
def main():
    """Start the schoolbell daemon.

    Sets up the audio system, starts the poller in a background thread,
    and then keeps running the schedule (firing bell jobs at the right
    times) until the daemon is stopped.
    """
    print("[BOOT] Schoolbell daemon starting...")
    os.makedirs(AUDIO_DIR, exist_ok=True)
    init_audio()

    # Start the poller in a separate thread
    t = threading.Thread(target=schedule_poller_loop, name="SchedulePoller", daemon=True)
    t.start()

    # Bell loop: keeps running the planned jobs that are due. The lock works
    # together with the rebuilds in the poller thread. The try/except is a last
    # safety net: without it, an unexpected error here would stop the bell loop
    # while the poller thread keeps going. The daemon would then look alive
    # (heartbeat!) but never ring.
    while not stop_event.is_set():
        try:
            with _schedule_lock:
                schedule.run_pending()
        except Exception as e:
            print(f"[ERROR] run_pending failed: {e}")
            log_bell_event({"status": "error", "message": f"run_pending: {e}"})
        stop_event.wait(1)

if __name__ == "__main__":
    main()
