#!/usr/bin/env python3
"""The web app of the schoolbell, built with Flask (a web framework for Python).

This file creates the Flask app, sets the paths to the data files, and holds
helpers that many pages share: reading and saving the JSON data files, the
event log, and the next bell. The pages themselves live in blueprints/, the
small helpers in core/. On the school machine, Gunicorn runs this app behind
nginx; see install.sh.
"""

import hmac
import ipaddress
import os, json, fcntl, secrets, sys
from contextlib import contextmanager
from datetime import date, timedelta, datetime, time, timezone
from flask import Flask, request, redirect, url_for, flash, session
from settings_store import Settings
from werkzeug.middleware.proxy_fix import ProxyFix

# The small helper functions live in the core/ folder. That keeps this file
# shorter, and those helpers can be tested without starting Flask (the web
# framework this app is built on). The imports below also make the names
# available in this file, so older test code like ``from webinterface import
# iso_week_key`` keeps working.
from core.util import _env_bool  # noqa: F401  (re-export for tests)
from core.dates import (  # noqa: F401  (re-exports)
    WEEKDAYS,
    _next_local_midnight,
    effective_rooster_for_date,
    effectieve_rooster_naam_for_date,
    iso_week_key,
    iso_weeks_with_weekday_in_range,
    prune_past_dates,
    weekday_key,
)
from core.rooster import (  # noqa: F401  (re-exports)
    DAGPLANNING_SILENT_FORM_VALUE,
    NAME_RE,
    TIME_RE,
    default_dagplanning_obj,
    default_roosters_obj,
    default_standaardweek_obj,
    default_weken_uit_obj,
    normalize_and_sort_moments,
    normalize_time,
)
from core.audio_files import (  # noqa: F401  (re-exports)
    _play_via_pygame,
    _validate_audio_file,
    safe_audio_filename,
)
from core.auth import (  # noqa: F401  (re-exports for blueprints + tests)
    ADMIN_HASH,
    ADMIN_USER,
    FALLBACK_PLAIN,
    _check_password,
    admin_page_required,
    auth,
    get_csrf_token,
    require_admin,
    tab_required,
    ui_logged_in,
    ui_login_required,
    verify_password,
)

# NAME_RE, TIME_RE, DAGPLANNING_SILENT_FORM_VALUE — see core/rooster.py

# Dutch school holiday regions. The Ministry of Education splits the country
# into three regions, so that not all schools have their holidays in the same
# weeks. These names are the keys in the 'regios' part of vakanties.json, and
# the only allowed values for Settings.vakantieregio.
VAKANTIE_REGIOS = ("Noord", "Midden", "Zuid")

# === Where the files are ===
# First choice: the SCHOOLBELL_BASE_DIR environment variable (a setting that is
# given to the program from outside; handy for tests or an unusual install).
# Otherwise: the folder this file is in. This used to be fixed to
# "/home/pi/schoolbell", which broke when the app was installed under a user
# name other than `pi`.
BASE_DIR = os.environ.get("SCHOOLBELL_BASE_DIR") or os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
AUDIO_DIR = os.path.join(BASE_DIR, "static", "geluiden")
WEEKDISABLE_PATH = os.path.join(DATA_DIR, "weken_uit.json")
ROOSTERS_PATH = os.path.join(DATA_DIR, "roosters.json")
DAGPLANNING_PATH = os.path.join(DATA_DIR, "dagplanning.json")
STANDAARDWEEK_PATH = os.path.join(DATA_DIR, "standaardweek.json")
EVENTS_LOG_PATH = os.path.join(DATA_DIR, "events.jsonl")  # shared log of the web app and the daemon
# Optional file kept by the admin: the school holidays used by the 'Vakanties
# importeren' button on the agenda page. For the format, see
# vakanties.example.json in the main project folder. A missing file is fine:
# the button then just shows a hint.
VAKANTIES_PATH = os.path.join(DATA_DIR, "vakanties.json")
# Daemon heartbeat: a tiny file that the daemon (the background program that
# rings the bells) writes again every time it checks the planning (a
# "heartbeat": proof that it is still alive). The page header reads it to show
# a green or red dot. See schoolbelldaemon._write_heartbeat for the code that
# writes it.
DAEMON_HEARTBEAT_PATH = os.path.join(DATA_DIR, "daemon_heartbeat.json")
# Stop flag: the Stop button on the Geluiden page touches this file (gives it a
# new time stamp). Both the web app (when it plays a test sound) and the daemon
# (when it rings a bell) look at that time stamp. If it is newer than the
# moment their sound started, they stop the sound. See core/audio_files.py for
# how this works.
STOP_FLAG_PATH = os.path.join(DATA_DIR, "stop_playback")

# === Flask ===
app = Flask(__name__)
# With TEMPLATES_AUTO_RELOAD, Flask checks every template file for changes each
# time it shows a page. Handy while you work on the code, but needless disk
# work on the school machine. Switch it on with SCHOOLBELL_DEBUG=1 when you
# work on your own computer.
_debug_mode = os.environ.get("SCHOOLBELL_DEBUG", "0").strip().lower() in ("1", "true", "yes", "on")
app.config["TEMPLATES_AUTO_RELOAD"] = _debug_mode
app.jinja_env.auto_reload = _debug_mode
def _load_or_create_secret_key() -> str:
    """Return the secret key Flask uses for the session, never a built-in default.

    Where the key comes from, in this order:
    1. The SCHOOLBELL_SECRET environment variable (install.sh puts it in
       web.env).
    2. A random key saved in data/secret_key. It is made the first time it is
       needed, with file permissions 0600 (only the owner may read or write
       it).

    Why no built-in default: Flask uses this key to sign the session cookie
    (the little file in your browser that proves you are logged in). A
    signature works like a seal: with the key you can make it, without the key
    you cannot fake it. If the key were a known value like "dev-secret", anyone
    could make their own cookie that says user=admin, seal it with that key,
    and skip the login page. A manual install that forgets the environment
    variable must not quietly run like that.

    Why a file, and not a new random key each time the program starts: Gunicorn
    (the program that runs this web app on the school machine) starts several
    workers: copies of the app that handle requests side by side. If each
    worker made its own key, a login handled by worker A would be an invalid
    cookie for worker B, and users would be sent back to /login at random
    moments. With the file, all workers (and restarts) use the same key.

    O_EXCL is the "only create the file if it does not exist yet" option. It
    handles two workers that try to create the file at the same moment: exactly
    one succeeds, and the other one reads the key that the first one wrote.
    """
    env = os.environ.get("SCHOOLBELL_SECRET", "").strip()
    if env:
        return env

    path = os.path.join(DATA_DIR, "secret_key")
    try:
        with open(path, "r", encoding="utf-8") as f:
            key = f.read().strip()
        if key:
            return key
    except OSError:
        pass

    key = secrets.token_hex(32)
    os.makedirs(DATA_DIR, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(key)
    except FileExistsError:
        # Another worker was faster and already made the file: use its key.
        with open(path, "r", encoding="utf-8") as f:
            key = f.read().strip() or key
    print(
        "[WARN] SCHOOLBELL_SECRET not set; using generated key in "
        f"{path}. Set the env var in /etc/schoolbell/web.env for "
        "production installs.",
        file=sys.stderr,
    )
    return key


app.secret_key = _load_or_create_secret_key()
# Nginx (a web server) sits in front of this app and passes each request on.
# Without help, Flask would think that every visitor is 127.0.0.1, the address
# of nginx itself on this machine. ProxyFix reads the X-Forwarded-* headers
# that nginx adds (extra lines with information about the real visitor). Then
# request.remote_addr holds the visitor's real IP address (Internet Protocol
# address: the number of a computer on the network), and links use https. The
# '1's mean: trust exactly one proxy (a program that passes requests on) in
# front of us, no more.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)
# Hard limit on the size of an upload. Flask and Werkzeug (the library under
# Flask) refuse anything bigger with error 413, before our own code even runs.
# That protects a small computer with little memory (RAM) and disk space
# against someone who sends huge files on purpose. The lower limit from
# Settings (max_file_size_mb) is checked later in our own code, so the user
# gets a clear message. That is why it must be <= this number.
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # 100 MiB
app.permanent_session_lifetime = timedelta(minutes=30)  # 30 minutes

# _env_bool — see core/util.py

# SESSION_COOKIE_SECURE=True means the browser only sends the login cookie back
# over HTTPS: the encrypted version of HTTP (HyperText Transfer Protocol, the
# language browsers and web servers speak). The standard install.sh setup uses
# HTTPS (nginx with its own certificate) and sets SCHOOLBELL_SECURE_COOKIES=1
# in web.env. Only with plain HTTP must it be False (0), or logging in won't
# work. The default in the code is True: the safe choice.
app.config.update(
    SESSION_COOKIE_SECURE=_env_bool("SCHOOLBELL_SECURE_COOKIES", default=True),
    SESSION_COOKIE_SAMESITE="Lax",
)

# === Flask-Babel: choosing the language ===
# Babel looks up the translated texts for each request. select_locale() (in
# core/i18n.py) decides which language to use: first Settings.taal, and when
# the user chose "auto", the language the browser asks for (the Accept-Language
# header).
from flask_babel import Babel, gettext as _  # noqa: E402

from core.i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES, select_locale  # noqa: E402, F401

app.config["BABEL_DEFAULT_LOCALE"] = DEFAULT_LOCALE
# Dutch installs use the time zone Europe/Amsterdam. Without this setting,
# dates are shown in the time zone of the computer itself. That works on the
# school machine, but differs from one computer to another.
app.config["BABEL_DEFAULT_TIMEZONE"] = "Europe/Amsterdam"

babel = Babel(app, locale_selector=select_locale)


def get_daemon_heartbeat() -> dict:
    """Read the daemon's heartbeat file and decide whether the daemon is still
    alive.

    Returns a dict (a set of names with values) that the templates and /healthz
    can use directly:

        alive:             True when the file exists and is recent enough
        last_poll_at:      the time from the file as text, or "" if missing
        age_seconds:       seconds since the last heartbeat (None on error)
        threshold_seconds: how old the heartbeat may be before we say
                           that the daemon is down

    That limit grows with poll_interval_sec (how often the daemon checks the
    planning), so an install that checks slowly gets no false alarm. We use at
    least 10 seconds: with the standard check every 2 seconds, three times that
    (6 seconds) is too tight. A short pause of Python (for example when it
    cleans up memory) or a slow disk would then turn the dot red for a moment.
    10 seconds gives some room without hiding a real problem.
    """
    try:
        with open(DAEMON_HEARTBEAT_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        last_iso = data.get("last_poll_at", "")
        last_dt = datetime.fromisoformat(last_iso)
    except (FileNotFoundError, json.JSONDecodeError, ValueError, KeyError, TypeError, OSError):
        return {
            "alive": False,
            "last_poll_at": "",
            "age_seconds": None,
            "threshold_seconds": 0,
        }

    # Make sure both times are in UTC (Coordinated Universal Time: world time,
    # without a time zone), so the subtraction always works, however the daemon
    # wrote the time. The daemon writes UTC already, so this is just extra
    # safety.
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)

    now = datetime.now(timezone.utc)
    age = int((now - last_dt).total_seconds())
    poll_interval = 2
    try:
        poll_interval = int(Settings.load().poll_interval_sec)
    except Exception:
        pass
    threshold = max(10, poll_interval * 3)
    return {
        "alive": age <= threshold,
        "last_poll_at": last_iso,
        "age_seconds": age,
        "threshold_seconds": threshold,
    }

# Make `now()` available in all templates; base.html uses it for the year in
# the footer. Without it, `{{ now().year }}` would give an UndefinedError.
#
# theme_mode (light, dark or automatic) is added here too, so base.html can set
# the colours on the server. That avoids a short flash in the wrong colours
# when the page loads. It also works on /login, where /api/settings would
# answer 401 (not logged in).
#
# daemon_heartbeat is added as well, so the dot in the header works on every
# page, without every route (the function that handles one web address) having
# to pass it on.
@app.context_processor
def _inject_template_globals():
    """Add useful variables to every HTML template automatically.

    Flask calls this function before rendering any page. Whatever we
    return here becomes available in every template without the route
    handler having to pass it manually. For example, ``{{ now().year }}``
    in a template works because ``now`` is added here.
    """
    # Make flask_babel.get_locale available in templates, so <html lang="...">
    # can show the language code of the page. Flask-Babel already offers
    # gettext, ngettext and _() to the templates by itself, but not get_locale.
    from flask_babel import get_locale as _get_locale
    try:
        s = Settings.load()
        mode = s.theme_mode
        huisstijl = s.huisstijl
        custom_bg = s.theme_custom_bg
        custom_table = s.theme_custom_table
        custom_nav = s.theme_custom_nav
    except Exception:
        # On /login the settings file may be missing or unreadable. Then we use
        # "light + standaard", so the page still shows.
        mode = "light"
        huisstijl = "standaard"
        custom_bg = custom_table = custom_nav = ""
    if mode not in ("light", "dark", "auto"):
        mode = "light"
    if huisstijl not in ("standaard", "aangepast"):
        huisstijl = "standaard"
    # mag_tab() is used by base.html to show only the menu links that the
    # current user may open. It reads the session of the current request, so it
    # is made again for every request. It returns True for admins (their tabs
    # list is ["*"]) and for every tab the user has been given. Visitors who
    # are not logged in (for example on /login) get False for everything; the
    # menu is not shown there anyway.
    _user_tabs = session.get("tabs") or []

    def _mag_tab(naam: str) -> bool:
        """True when the current user may open the tab with this name."""
        return "*" in _user_tabs or naam in _user_tabs

    return {
        "now": datetime.now,
        "get_locale": _get_locale,
        "theme_mode": mode,
        "huisstijl": huisstijl,
        "theme_custom_bg": custom_bg,
        "theme_custom_table": custom_table,
        "theme_custom_nav": custom_nav,
        "daemon_heartbeat": get_daemon_heartbeat(),
        "mag_tab": _mag_tab,
    }

# TIME_RE — see core/rooster.py
# WEEKDAYS — see core/dates.py

# The login helpers and the /login and /logout pages moved to:
#     core/auth.py        - _check_password, ui_logged_in,
#                           ui_login_required, get_csrf_token,
#                           require_admin, verify_password,
#                           the HTTPBasicAuth object
#     blueprints/auth.py  - /login, /logout
#
# csrf_protect and the handler for error 413 stay in this file. They are
# attached to the Flask app with @app.before_request and @app.errorhandler, and
# that has to happen in the file that creates the app.


def _client_is_loopback() -> bool:
    """True when the current request comes from this machine itself.

    "Loopback" is the address a computer uses to talk to itself: 127.x.x.x, or
    ::1 in the newer IPv6 notation. Two addresses are checked, and both must be
    loopback:

    1. ``request.remote_addr``: after ProxyFix this is the visitor's address,
       taken from the X-Forwarded-For header that nginx adds.
    2. The address of the computer that is really connected to us (the direct
       TCP connection; TCP is the way computers send data to each other over a
       network). ProxyFix saves this in the WSGI environ (the raw request data)
       before it replaces remote_addr.

    Why check both: when gunicorn can be reached on the network directly (no
    nginx in front, for example a laptop install without nginx), a computer on
    the LAN (local area network: the school network) could send a fake
    ``X-Forwarded-For: 127.0.0.1`` header. ProxyFix would then report loopback.
    The real connection address gives the trick away.

    An address we cannot read, or that is missing, counts as "not loopback":
    when in doubt, treat the visitor as someone from outside. That can never
    lock out the daemon or a browser on this machine itself: for a real local
    connection both addresses are a plain 127.0.0.1 or ::1.
    """
    candidates = [request.remote_addr]
    # Newer versions of werkzeug keep the original values in a dict. Older
    # versions used a single key. We check both and use whichever exists.
    orig = request.environ.get("werkzeug.proxy_fix.orig") or {}
    orig_peer = (
        orig.get("REMOTE_ADDR")
        or request.environ.get("werkzeug.proxy_fix.orig_remote_addr")
    )
    if orig_peer:
        candidates.append(orig_peer)
    for addr in candidates:
        if not addr:
            return False
        try:
            if not ipaddress.ip_address(addr).is_loopback:
                return False
        except ValueError:
            return False
    return True


@app.before_request
def lan_toegang_filter():
    """Refuse visitors from elsewhere on the network when LAN access is off.

    This puts the setting ``lan_toegang`` on the Voorkeuren page into practice.
    When it is off, every request from an address other than this machine gets
    error 403 (forbidden) before any page runs, even the login page. The daemon
    is never affected: it talks to the web app via 127.0.0.1 (this machine
    itself).

    This check runs before csrf_protect on purpose. Flask runs the
    before_request functions before each page; when one of them returns an
    answer, the rest is skipped. So a refused visitor causes no CSRF check, no
    user setup, nothing.

    This is a lock on the door, not a closed door: the network port (the
    numbered entrance for network traffic) stays open, and nginx and gunicorn
    still accept the connection. Only then does the app refuse it. To really
    stop listening on the school network, change the listen address at install
    time (GUNICORN_BIND and the nginx listen lines, both in install.sh).

    Cost: config.json is read once per request, the same choice as the read of
    users.json in _refresh_user_permissions further down.
    """
    if Settings.load().lan_toegang:
        return
    if _client_is_loopback():
        return
    # A plain text answer on purpose, not the styled 403 page: that page is
    # made for logged-in users who miss a tab, and there is no reason to show a
    # menu to a visitor we refuse at the front door.
    return _("Toegang via het netwerk is uitgeschakeld (zie Voorkeuren op het apparaat zelf)."), 403


@app.before_request
def csrf_protect():
    """Refuse form submissions without a valid security token.

    This is called a CSRF check (Cross-Site Request Forgery: another website
    secretly sends a form to our site in the name of a logged-in user). It
    makes sure that a submitted form (a POST request) really came from our own
    page, and not from a malicious website that tricks a logged-in user into
    clicking a button.

    Every form in the app has a hidden ``_csrf`` field with a secret token.
    This function checks that the token matches.
    """
    # Only check POST requests (requests that send or change something). The
    # daemon's /api/effectief-rooster needs no exception: it only answers GET
    # requests (requests that just read), so it never gets here. An older
    # exception for it did nothing and was removed.
    if request.method != "POST":
        return
    # Accept the token as a form field (the forms on the pages) and as a header
    # (the requests from settings.html, which send JSON: the text format this
    # app uses for its data).
    sess_token = session.get("csrf", "")
    form_token = request.form.get("_csrf") or request.headers.get("X-CSRF-Token", "")
    # compare_digest instead of != : a normal comparison stops at the first
    # letter that differs, so a wrong token that starts with the right letters
    # takes a tiny bit longer to reject. An attacker who measures the response
    # times very precisely could in theory use that to guess the token letter
    # by letter. compare_digest always takes the same time, wherever the
    # difference is. A standard fix that costs nothing.
    if not sess_token or not form_token or not hmac.compare_digest(form_token, sess_token):
        return "CSRF token invalid or missing", 400


@app.after_request
def _security_headers(resp):
    """Add protective HTTP headers to every response.

    Headers are extra lines of information that are sent along with a page. We
    set them here in Flask and not in the nginx settings, so they also work on
    installs without nginx (for example the test server). setdefault instead of
    a plain assignment: when a page sets its own value on purpose, that value
    wins.

    - X-Content-Type-Options: nosniff. Stops browsers from guessing
      ('sniffing') what kind of file they got, for example treating an uploaded
      file as a web page with code in it, just because it starts with '<'.
    - X-Frame-Options: SAMEORIGIN. Other websites may not show our pages inside
      their own page (in an iframe). That blocks 'clickjacking': a trick where
      an attacker's page puts our page invisibly on top of a harmless-looking
      button, so your click lands on our page without you knowing.
    - Referrer-Policy: same-origin. When you click a link, browsers normally
      tell the next site which page you came from. Our web addresses can
      contain rooster names and ?next= paths; there is no need to share those
      with other sites if someone ever adds a link to an outside site.

    A Content-Security-Policy (CSP: a list of rules for which scripts and
    styles a page may use) is deliberately NOT set here. The templates have
    <script> and <style> blocks inside the page, so a useful CSP needs extra
    work first. A CSP that allows everything anyway would only add noise, not
    protection.
    """
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp


@app.errorhandler(413)
def too_large(_e):
    """Show a friendly error message when an uploaded file is too large.

    Flask automatically calls this handler when a request body exceeds
    ``MAX_CONTENT_LENGTH``. We flash a message and send the user back
    to the audio-files page.
    """
    flash(_("Upload te groot (controleer de ingestelde limiet bij Voorkeuren)."))
    return redirect(url_for("geluiden.geluiden"))


@app.errorhandler(403)
def forbidden(_e):
    """Show a styled '403 Forbidden' page instead of Flask's plain text one.

    A 403 response means the user is logged in but not allowed to visit
    the page they requested. For example, a user without the 'roosters'
    tab gets a 403 when they try to open /roosters.
    """
    # Replaces Flask's plain 403 page with a styled one that fits the rest of
    # the site. abort(403) in tab_required or admin_page_required shows it when
    # the visitor is logged in but lacks the tab or role. Visitors who are not
    # logged in are sent to /login by those functions, so this page only shows
    # for logged-in users who are not allowed in.
    from flask import render_template
    return render_template("403.html"), 403

def ensure_dirs():
    """Create the data and audio folders if they do not exist yet.

    ``exist_ok=True`` means Python will not crash if the folder is
    already there — it just does nothing in that case.
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(AUDIO_DIR, exist_ok=True)

def load_json(path, default):
    """Read a JSON file and return its contents as a Python object.

    If the file does not exist or cannot be parsed, return ``default``
    instead of crashing. That way the app still works on a fresh install
    where the data files have not been created yet.
    """
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        print(f"[WARN] Could not load {path}: {e}")
    return default

def save_json(path, obj):
    """Save a Python object to a JSON file in a safe way.

    We first write to a temporary file (``path.tmp``), make sure the
    data is fully on disk, and then rename it over the real file.
    This means the original file is never half-written: you always end
    up with either the old version or the complete new version.
    """
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)

@contextmanager
def locked_json(path, default):
    """Read, change and save a JSON data file, while no one else may touch it.

    Why this exists: save_json() always writes a complete file (see above), but
    a page usually does three steps: read the file, change the data, save it.
    Two requests at the same moment can both read the same data, each change
    their own copy, and both save. The second save then overwrites the first,
    and one change is lost without any error. Gunicorn runs 2 workers with 4
    threads each (so up to 8 requests at the same time), so this "race
    condition" (two actions at almost the same moment that get in each other's
    way) really happens: two people clicking 'Moment toevoegen' at the same
    time could lose one of the moments.

    How to use it:

            with locked_json(ROOSTERS_PATH, default_roosters_obj()) as (data, save):
                data["new"] = []
                save(data)

    The lock (a "do not touch" sign) is removed when the with-block ends,
    whether or not save() was called. If a check fails, just return without
    calling save() and the file stays as it was.

    Notes on how it works:
    - We lock a separate `.lock` file next to the data file, not the data file
      itself. Reason: save_json() puts a whole new file in place with
      os.replace(). A lock on the old file would then still point to the old
      version, which is no longer used. The `.lock` file is never replaced, so
      the lock keeps working.
    - fcntl.flock is a lock "on trust": it does not physically stop writing; it
      only makes other code wait that also asks for the lock first. That is
      fine here, because all code that writes these files goes through this
      helper.
    - The lock works between threads inside one worker AND between the separate
      Gunicorn workers, which is exactly the mix we have on the school machine.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lock_path = path + ".lock"
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        data = load_json(path, default)

        def _save(new_data):
            """Save ``new_data`` to the data file (only inside the with-block).
            """
            # The caller passes the data to save, so writing `data = ...`
            # inside the with-block also works. If they change the data in
            # place, they just call save(data).
            save_json(path, new_data)

        yield data, _save
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

def list_audio():
    """Return the names of the sound files in the audio folder, in alphabetical
    order. Only files whose extension (the end of the name, like .mp3) is
    allowed in Settings are included.
    """
    ensure_dirs()
    s = Settings.load()
    allowed_exts = tuple(e.lower() for e in s.allowed_extensions)
    files = []
    for name in sorted(os.listdir(AUDIO_DIR)):
        p = os.path.join(AUDIO_DIR, name)
        if os.path.isfile(p) and name.lower().endswith(allowed_exts):
            files.append(name)
    return files

# Small helper functions moved to core/; see the imports at the top of this
# file:
#     safe_audio_filename, normalize_time, normalize_and_sort_moments,
#     default_roosters_obj, default_dagplanning_obj, default_standaardweek_obj,
#     default_weken_uit_obj, weekday_key, iso_week_key,
#     iso_weeks_with_weekday_in_range, effective_rooster_for_date,
#     effectieve_rooster_naam_for_date, prune_past_dates, _next_local_midnight


def next_bell_for_now(now: datetime) -> dict | None:
    """Return the next bell after ``now``, or None if there is no bell left today.

    Used by the public /now page and its data address /api/now, so a screen in
    the staff room can show "Volgende bel: ... over 3:42" without anyone
    logging in.

    Only today, on purpose: "next bell at 8:30 tomorrow" on a Friday afternoon
    would be confusing over the weekend. The page shows None as "geen bel meer
    vandaag".

    The result has the same fields that /api/now returns:

        naam:          name of the bell, from the rooster
        tijd:          HH:MM or HH:MM:SS, as stored
        bestand:       name of the sound file
        seconds_until: seconds until the bell, never negative; 0 means now
        datum:         YYYY-MM-DD, handy in tests around midnight

    It reads the same JSON files as /api/effectief-rooster and remembers
    nothing between calls, so a change in the planning shows on /now the next
    time the screen asks for new data.
    """
    d = now.date()

    # A week that is switched off: if the whole week is marked "uit" (a holiday
    # week, or a week the user switched off), no bell rings, whatever the
    # rooster says. Weeks are ISO weeks: the week numbers used in the
    # Netherlands, starting on Monday.
    weken_uit = load_json(WEEKDISABLE_PATH, default_weken_uit_obj())
    if weken_uit.get(iso_week_key(d)):
        return None

    dagplanning = load_json(DAGPLANNING_PATH, default_dagplanning_obj())
    standaardweek = load_json(STANDAARDWEEK_PATH, default_standaardweek_obj())
    rooster_naam, _bron = effective_rooster_for_date(d, dagplanning, standaardweek)
    if not rooster_naam:
        return None

    roosters = load_json(ROOSTERS_PATH, default_roosters_obj())
    momenten = roosters.get(rooster_naam) or []
    if not momenten:
        return None

    # Compare times as text. tijd is "HH:MM" or "HH:MM:SS"; we make it 8
    # characters long, so a moment at "08:30" comes before "08:30:01".
    now_tijd = now.strftime("%H:%M:%S")

    def _pad(t: str) -> str:
        """Make a time 8 characters long: "08:30" becomes "08:30:00"."""
        return t if len(t) == 8 else t + ":00"

    # Skip moments with a missing or wrong tijd, instead of letting the public
    # /now page crash on them. Saving through the web pages always gives clean
    # data (normalize_and_sort_moments), but someone could edit roosters.json
    # by hand, and that should not break the page. compute_upcoming also skips
    # such moments, so both give the same answers.
    valid = [
        m for m in momenten
        if TIME_RE.match((m.get("tijd") or "").strip())
    ]
    upcoming = [m for m in valid if _pad(m["tijd"]) > now_tijd]
    if not upcoming:
        return None

    # momenten is already sorted by time, but we don't rely on it: a later
    # change to normalize_and_sort_moments could break that.
    upcoming.sort(key=lambda m: _pad(m["tijd"]))
    nxt = upcoming[0]

    # Calculate seconds_until with a real date and time, instead of doing our
    # own sums for the HH:MM and HH:MM:SS forms. int() cannot fail here:
    # TIME_RE has already checked the format above.
    h, mn, *rest = _pad(nxt["tijd"]).split(":")
    sec = int(rest[0]) if rest else 0
    bell_dt = datetime.combine(d, time(int(h), int(mn), sec))
    secs = max(0, int((bell_dt - now).total_seconds()))

    return {
        "naam": nxt.get("naam", ""),
        "tijd": nxt["tijd"],
        "bestand": nxt.get("bestand", ""),
        "seconds_until": secs,
        "datum": d.isoformat(),
    }


def _ts_now_iso():
    """Return the current date and time as a text string in UTC.

    Example result: ``'2025-10-18T14:30:00.123456+00:00'``.
    UTC means the time is not adjusted for a local timezone, so the
    log timestamps are always comparable regardless of where the Pi is.
    """
    return datetime.now(timezone.utc).isoformat()

def log_event(ev_type: str, data: dict):
    """Write one event to the shared log file (events.jsonl).

    ``ev_type`` is a short category like ``"bell"`` or ``"ui"``.
    ``data`` is a dict with any extra details about what happened.
    Each event is stored as one JSON line so the file is easy to read
    back one line at a time.
    """
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        rec = {"ts": _ts_now_iso(), "type": ev_type, "data": data}
        with open(EVENTS_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[WARN] log_event failed: {e}")

def read_events(limit=200, max_bytes=256_000):
    """Return the last ``limit`` events from the log file, without reading the
    whole file.

    Only the last ``max_bytes`` bytes of the file are read: the log can grow
    large, and the Logboek page only needs the newest lines.
    """
    try:
        with open(EVENTS_LOG_PATH, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max_bytes)
            # Look at the byte just before `start`. If it is a newline (the
            # end-of-line character), our piece of the file starts exactly at
            # the beginning of a line, so the first line is complete. Otherwise
            # we started in the middle of a line and must skip that first,
            # incomplete line. Older code always skipped the first line, and so
            # sometimes lost a complete line.
            prev_is_newline = False
            if start > 0:
                f.seek(start - 1)
                prev_is_newline = f.read(1) == b"\n"
            f.seek(start)
            chunk = f.read()

        lines = chunk.splitlines()
        if start > 0 and not prev_is_newline and lines:
            lines = lines[1:]

        out = []
        for bline in lines:
            try:
                line = bline.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                out.append(json.loads(line))
            except Exception:
                pass

        return out[-limit:]
    except FileNotFoundError:
        return []
    except Exception as e:
        print(f"[WARN] read_events failed: {e}")
        return []

def compute_upcoming(limit=20):
    """Return a list of the next upcoming bell moments.

    Looks forward up to 14 days and collects all scheduled bell times.
    Skips days that are in a 'week off' and days without an active
    rooster. Returns at most ``limit`` results, sorted by date and time.
    Used by the Logboek page to show what is coming up next.
    """
    roosters = load_json(ROOSTERS_PATH, default_roosters_obj())
    dagplanning = load_json(DAGPLANNING_PATH, default_dagplanning_obj())
    standaardweek = load_json(STANDAARDWEEK_PATH, default_standaardweek_obj())
    weken_uit = load_json(WEEKDISABLE_PATH, default_weken_uit_obj())

    now = datetime.now()
    results = []

    day = date.today()
    for _i in range(14):
        wk_key = iso_week_key(day)
        if not weken_uit.get(wk_key):
            d_iso = day.isoformat()
            # Use the one shared helper, so a day that the user silenced on
            # purpose ('— geen bel —' in the agenda, stored as None in
            # dagplanning) is respected. Without it, such a day would still
            # show up in the list of upcoming bells.
            rname = effectieve_rooster_naam_for_date(day, dagplanning, standaardweek)
            moments = roosters.get(rname, []) if rname else []
            for m in moments:
                try:
                    hh, mm = map(int, (m.get("tijd") or "00:00").split(":")[:2])
                except Exception:
                    continue
                dt = datetime(day.year, day.month, day.day, hh, mm)
                if dt >= now:
                    results.append({
                        "dt": dt,
                        "datum": d_iso,
                        "tijd": m.get("tijd"),
                        "naam": m.get("naam",""),
                        "bestand": m.get("bestand",""),
                        "rooster": rname or ""
                    })
        day = day + timedelta(days=1)
        if len(results) >= limit: break

    results.sort(key=lambda x: x["dt"])
    return results[:limit]


# ---------- Blueprints ----------
# Every page of the app lives in a blueprint (a group of related pages in their
# own file) under blueprints/:
#     blueprints/auth.py        - /login, /logout
#     blueprints/agenda.py      - /agenda, /agenda/import-vakanties, /agenda/refresh-vakanties
#     blueprints/geluiden.py    - /audio/<file>, /geluiden, /geluiden/{upload,play,delete}
#     blueprints/monitoring.py  - /, /logs, /healthz, /now, /api/now, /api/effectief-rooster
#     blueprints/roosters.py    - /roosters/*, /standaardweek
#     blueprints/settings.py    - /settings, /api/settings (GET + POST)
#
# We register them at the bottom of this file, so everything above (all
# settings and helpers) exists before a blueprint file imports this file. That
# avoids errors from a half-loaded file, like 'AttributeError: module has no
# attribute AUDIO_DIR'.
#
# _apply_settings_payload is imported here again so older tests can still use
# it as ``webinterface._apply_settings_payload``.
from blueprints.agenda import agenda_bp  # noqa: E402
from blueprints.auth import auth_bp  # noqa: E402
from blueprints.gebruikers import gebruikers_bp  # noqa: E402
from blueprints.geluiden import geluiden_bp  # noqa: E402
from blueprints.monitoring import monitoring_bp  # noqa: E402
from blueprints.roosters import roosters_bp  # noqa: E402
from blueprints.settings import (  # noqa: E402, F401
    _apply_settings_payload,
    settings_bp,
)

app.register_blueprint(agenda_bp)
app.register_blueprint(auth_bp)
app.register_blueprint(gebruikers_bp)
app.register_blueprint(geluiden_bp)
app.register_blueprint(monitoring_bp)
app.register_blueprint(roosters_bp)
app.register_blueprint(settings_bp)


# ---------- Setting up the list of users ----------
# Older installs (from before there could be more users) only had
# SCHOOLBELL_WEB_USER and SCHOOLBELL_WEB_PWHASH in /etc/schoolbell/web.env. Now
# data/users.json is the one place where users are stored. The environment
# variables are only used to make the very first user.
#
# We can't call bootstrap_from_env() as soon as this file is loaded. The tests
# first point core.users.USERS_PATH to a temporary file (with monkeypatch, a
# pytest tool that swaps a value during a test), and that has to happen
# *before* anything is written. Running it before each request keeps the right
# order: the test prepares, the test sends a request, and only then the user
# list is set up, in the temporary file.
#
# bootstrap_from_env() can safely run many times: it first does a quick read,
# and only takes the lock when something needs doing. So calling it on every
# request costs almost nothing once the first user exists.
from core import users as _users  # noqa: E402

@app.before_request
def _bootstrap_users():
    """Create the first user from environment variables, on the very first
    request.

    On a fresh install, no ``users.json`` file exists yet. This function checks
    whether the file is empty and, if so, creates the first admin account from
    the ``SCHOOLBELL_WEB_USER`` and ``SCHOOLBELL_WEB_PWHASH`` environment
    variables. After that it returns almost immediately.
    """
    _users.bootstrap_from_env(ADMIN_USER, ADMIN_HASH)


@app.before_request
def _refresh_user_permissions():
    """Update the role and tabs in the session from users.json, on every request.

    Before, the login stored the role and tabs in the session cookie, and a
    change only took effect after the user logged in again. Worse: a *deleted*
    user kept full access until their cookie ran out (up to 30 minutes). This
    function fixes both: when an admin changes a user's role or tabs, it counts
    from that user's very next request, and a deleted user's session ends right
    away.

    Cost: users.json is read once per request from a logged-in user. The file
    is only a few hundred bytes, and the operating system keeps recently read
    files in memory anyway, so this costs far less than building the page that
    follows. The session is only saved back when something really changed, so
    the browser does not get a new cookie with every page.
    """
    username = session.get("user")
    if not username:
        return
    rec = _users.get_user(username)
    if rec is None:
        # The user was deleted (or users.json was reset): end the session. The
        # checks for tabs and admin rights then see a visitor who is not logged
        # in, and send them to /login.
        session.clear()
        return
    rol = rec.get("rol", "gebruiker")
    tabs = list(rec.get("tabs") or [])
    if session.get("rol") != rol:
        session["rol"] = rol
    if session.get("tabs") != tabs:
        session["tabs"] = tabs


# ---------- Test server ----------
# An older version of this block also made empty roosters.json,
# dagplanning.json, standaardweek.json and weken_uit.json files. On the school
# machine that never ran: Gunicorn does not run `__main__`, it only loads the
# app. So there the files were only made by the first save anyway. We removed
# it because:
#
# 1. load_json() already returns the right default when a file is missing, so
#    the pages work without the files.
# 2. Moving that code to the top level of this file would run it on every
#    `import webinterface` (also from pytest), leaving stray files in the
#    project's data/ folder.
#
# Result: a missing data file is fine everywhere. The first save creates it
# (safely, via a temporary file and os.replace).
if __name__ == "__main__":
    # On the school machine the app runs through Gunicorn (see install.sh and
    # the systemd service file; systemd starts programs when the computer
    # starts). This block is only for running `python3 webinterface.py` on your
    # own computer, while you work on the code.
    app.run(host="127.0.0.1", port=5000) #, ssl_context=("certs/cert.pem", "certs/key.pem"))
