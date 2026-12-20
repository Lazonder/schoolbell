"""Blueprint for pages that only show information and for monitoring.

Six web addresses that don't change anything:

    GET  /                       - start: sends you to your first tab
    GET  /logs                   - Logboek page for admins
    GET  /healthz                - health check in JSON (no login needed)
    GET  /now                    - public 'volgende bel' countdown page
    GET  /api/now                - JSON data that /now asks for again and again
    GET  /api/effectief-rooster  - what the daemon asks for the schedule

The four public or for-programs addresses (/healthz, /now, /api/now,
/api/effectief-rooster) belong together, because they all serve visitors that
are not a logged-in admin: a TV, a monitoring tool, or the daemon (the
background program that rings the bells). Keeping them in one file makes it
easy to check what can be seen without logging in.
"""

import os
from datetime import date, datetime

from flask import (
    Blueprint,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

# The main file (webinterface) still holds the path settings, helpers
# (load_json, ensure_dirs, get_csrf_token, the log helpers,
# get_daemon_heartbeat, next_bell_for_now), the auth object (HTTPBasicAuth) and
# the ui_login_required decorator. We reach them via wi.*.
import webinterface as wi
from core import users as users_mod
from core.dates import (
    _next_local_midnight,
    effective_rooster_for_date,
    iso_week_key,
)
from core.rooster import (
    default_dagplanning_obj,
    default_roosters_obj,
    default_standaardweek_obj,
    default_weken_uit_obj,
)
from settings_store import Settings


# For each tab: the Flask name of the function that shows that page. The ``/``
# address uses it to send each user to the first page they may open, instead of
# always to /agenda (which would give error 403 to a user who only has the
# Geluiden tab). Admins land on the agenda, because TAB_ORDER lists it first.
TAB_ENDPOINTS = {
    "agenda": "agenda.agenda",
    "roosters": "roosters.roosters",
    "standaardweek": "roosters.standaardweek",
    "geluiden": "geluiden.geluiden",
    "logs": "monitoring.logs_page",
    "settings": "settings.settings_page",
    "gebruikers": "gebruikers.lijst",
}


# The blueprint name 'monitoring' becomes the first part of the names for
# url_for(): url_for('monitoring.logs_page'), etc.
monitoring_bp = Blueprint("monitoring", __name__)


@monitoring_bp.route("/")
def home():
    """The main address of the site: send each visitor to their first tab.

    Not logged in: to /login. Logged-in admin: to /agenda (first in TAB_ORDER).
    Logged-in user with limited tabs: to the first tab they may open. A user
    without any tab (a mistake in the user settings) is logged out, so they end
    up somewhere sensible instead of being stuck on error 403.
    """
    if not wi.ui_logged_in():
        return redirect(url_for("auth.login"))
    tabs = session.get("tabs") or []
    first = users_mod.first_accessible_tab(tabs)
    endpoint = TAB_ENDPOINTS.get(first) if first else None
    if endpoint is None:
        # The user can't see anything: better to log them out than to leave
        # them stuck. An admin can give them tabs and they can try again. We
        # empty the session here, instead of sending them to /logout: /logout
        # only accepts POST, so sending the browser there would give error 405
        # (method not allowed).
        session.clear()
        return redirect(url_for("auth.login"))
    return redirect(url_for(endpoint))


@monitoring_bp.route("/logs", methods=["GET"])
@wi.tab_required("logs")
def logs_page():
    """Show the Logboek page with recent events and upcoming bells.

    Reads the last 200 events from the log file and splits them into
    bell events (the daemon played a sound) and UI events (an admin
    changed something). Also shows the next 20 scheduled bell moments.
    """
    wi.ensure_dirs()
    upcoming = wi.compute_upcoming(20)
    evs = list(reversed(wi.read_events(200)))
    recent_bell = [e for e in evs if e.get("type") == "bell"][:20]
    recent_ui   = [e for e in evs if e.get("type") == "ui"][:20]
    return render_template(
        "logs.html",
        tab="logs",
        csrf_token=wi.get_csrf_token(),
        upcoming=upcoming,
        recent_bell=recent_bell,
        recent_ui=recent_ui,
    )


@monitoring_bp.route("/healthz", methods=["GET"])
def healthz():
    """Health check: an address a monitoring tool can visit to ask "are you OK?".

    Returns 200 with a JSON status when everything basic works, and 503 when
    something is broken.

    No login needed, on purpose: monitoring tools (programs that check every
    minute or so whether a website still works) usually can't log in with a
    session cookie.

    Because anyone can call this address, the answer must not give away inside
    information. For a failed check we only return the *type* of error (for
    example "PermissionError"): enough for a monitoring tool to sort the
    problem. The full message, which may contain folder paths, goes to the
    server log (journalctl), where the admin can read it.

    What is checked:
    - DATA_DIR exists and we can write in it (we quickly create and remove a
      test file)
    - AUDIO_DIR exists and we can read it
    - the settings can be loaded
    - the daemon's heartbeat is recent (via get_daemon_heartbeat)

    Any failed check gives 'degraded' (503). The 'checks' part of the answer
    always lists every check, so a monitoring tool can show *which* part has a
    problem, not just that something does.
    """
    checks: dict = {}
    overall_ok = True

    # 1) Can we write in the data folder? Create and delete a test file. Done
    # before ensure_dirs(), so a problem with the file permissions shows up
    # here, instead of being hidden by os.makedirs(exist_ok=True).
    try:
        os.makedirs(wi.DATA_DIR, exist_ok=True)
        probe = os.path.join(wi.DATA_DIR, ".healthz_probe")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
        checks["data_dir_writable"] = True
    except Exception as e:
        checks["data_dir_writable"] = False
        # Only the type of error: the full text (which may contain paths) goes
        # to the server log, not to a visitor we don't know.
        checks["data_dir_error"] = type(e).__name__
        print(f"[WARN] healthz: data dir check failed: {e}")
        overall_ok = False

    # 2) Can we read the audio folder? Without it no bell can ring; the daemon
    # would log 'File not found' for every moment.
    try:
        os.listdir(wi.AUDIO_DIR)
        checks["audio_dir_readable"] = True
    except Exception as e:
        checks["audio_dir_readable"] = False
        checks["audio_dir_error"] = type(e).__name__
        print(f"[WARN] healthz: audio dir check failed: {e}")
        overall_ok = False

    # 3) Can the settings be loaded? A broken config.json would make pages fail
    # one by one; better to report it here.
    try:
        Settings.load()
        checks["settings_loadable"] = True
    except Exception as e:
        checks["settings_loadable"] = False
        checks["settings_error"] = type(e).__name__
        print(f"[WARN] healthz: settings check failed: {e}")
        overall_ok = False

    # 4) Daemon heartbeat: the most useful signal in practice. If the website
    # works but the daemon is dead, no bells ring, even though the site looks
    # fine. So report it clearly.
    hb = wi.get_daemon_heartbeat()
    checks["daemon_alive"] = hb["alive"]
    checks["daemon_last_poll_at"] = hb["last_poll_at"]
    checks["daemon_age_seconds"] = hb["age_seconds"]
    checks["daemon_threshold_seconds"] = hb["threshold_seconds"]
    if not hb["alive"]:
        overall_ok = False

    body = {
        "status": "ok" if overall_ok else "degraded",
        "checks": checks,
    }
    return jsonify(body), (200 if overall_ok else 503)


# --- /now: public "next bell" page that only shows information ---------------
#
# Made to fill the screen of a TV in the staff room. No login on purpose, so
# anyone in the building can glance at it. It only shows the name of the next
# bell and a countdown, never the full schedule and no buttons that change
# anything. /api/now returns the same data as JSON, so the page can update
# itself without reloading.

@monitoring_bp.route("/now", methods=["GET"])
def now_page():
    """Show the public 'next bell' countdown page.

    Made to be shown on a TV screen in the staff room. No login is needed. The
    page uses JavaScript to ask /api/now for new data every few seconds, and
    updates the countdown.
    """
    return render_template("now.html")


@monitoring_bp.route("/api/now", methods=["GET"])
def api_now():
    """Return the next bell of today as JSON, for the /now page.

    For the fields, see next_bell_for_now(). 'bell' is null when there is no
    bell left today; the page shows that as 'geen bel meer vandaag'. The answer
    is always 200 (OK), so the JavaScript doesn't have to handle "network
    error" and "no bell" as two different cases.
    """
    bell = wi.next_bell_for_now(datetime.now())
    return jsonify({
        "now": datetime.now().isoformat(timespec="seconds"),
        "bell": bell,
    }), 200


@monitoring_bp.route("/api/effectief-rooster", methods=["GET"])
@wi.auth.login_required
def api_effectief_rooster():
    """Return the schedule that counts for a given day (the daemon asks for this).

    Options in the web address (query parameters):
    - datum=YYYY-MM-DD (optional; today if left out)
    - empty_204=1: answer 204 (no content) when there are no bells or the week
      is switched off
    """
    wi.ensure_dirs()

    datum_qs = (request.args.get("datum") or "").strip()
    empty_204 = (request.args.get("empty_204") == "1")

    if datum_qs:
        try:
            d = datetime.strptime(datum_qs, "%Y-%m-%d").date()
        except ValueError:
            return {"error": "Invalid date. Use YYYY-MM-DD."}, 400
    else:
        d = date.today()
    d_iso = d.isoformat()

    roosters = wi.load_json(wi.ROOSTERS_PATH, default_roosters_obj())
    dagplanning = wi.load_json(wi.DAGPLANNING_PATH, default_dagplanning_obj())
    standaardweek = wi.load_json(wi.STANDAARDWEEK_PATH, default_standaardweek_obj())
    weken_uit = wi.load_json(wi.WEEKDISABLE_PATH, default_weken_uit_obj())

    next_check_str = _next_local_midnight(datetime.now()).isoformat()
    # 'private', not 'public': this address needs a login (Basic Auth). A
    # 'shared cache' is a computer between the visitor and the server (for
    # example a school proxy) that keeps copies of answers and gives them to
    # later visitors, to save traffic. The HTTP rules (RFC 9111) say such a
    # cache may keep an answer to a logged-in request when it is marked
    # 'public'. The proxy could then hand our schedule to visitors who never
    # logged in. 'private' still lets the visitor itself keep a copy for 5
    # minutes, but forbids shared caches to keep one.
    headers = {"Cache-Control": "private, max-age=300",
               "X-Next-Check": next_check_str}

    wk_key = iso_week_key(d)
    if weken_uit.get(wk_key):
        if empty_204:
            return ("", 204, headers)
        return ({
            "datum": d_iso,
            "bron": "week-uit",
            "rooster_naam": "",
            "momenten": [],
            "next_check_suggested": next_check_str,
        }, 200, headers)

    # Use the one shared helper. Without it, this address and the agenda page
    # gave different answers for an old-style "" value in dagplanning (here:
    # silence, on the agenda page: the standaardweek). Through the helper both
    # see the same answer.
    rooster_naam, bron = effective_rooster_for_date(d, dagplanning, standaardweek)

    momenten = []
    if rooster_naam and rooster_naam in roosters:
        momenten = roosters[rooster_naam]

    if not momenten:
        if empty_204:
            return ("", 204, headers)
        return ({
            "datum": d_iso,
            "bron": bron,
            "rooster_naam": rooster_naam,
            "momenten": [],
            "next_check_suggested": next_check_str,
        }, 200, headers)

    return ({
        "datum": d_iso,
        "bron": bron,
        "rooster_naam": rooster_naam,
        "momenten": momenten,
        "next_check_suggested": next_check_str,
    }, 200, headers)
