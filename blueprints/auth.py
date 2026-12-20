"""Blueprint (a group of related pages) for logging in and out with a session
cookie.

Two pages:

    GET/POST /login   - show the form / check the login details
    POST     /logout  - empty the session cookie

The real check of the user name and password is in :mod:`core.users`
(:func:`core.users.verify_user`); this file only connects it to the web pages.
After a successful login the session holds three values:

    * user - the user name, in lower case
    * rol  - "admin" or "gebruiker"
    * tabs - list of tabs the user may open, or ["*"] for admins

Logging out only works with POST (the button in the menu, with a CSRF token).
See logout() for why.
"""

import threading
import time
from urllib.parse import urlparse

from flask import (
    Blueprint,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_babel import gettext as _

from core import users as users_mod
from core.auth import (
    ADMIN_USER,
    get_csrf_token,
    ui_logged_in,
)


auth_bp = Blueprint("auth", __name__)


# ---- Limiting login attempts ---------------------------------------------
#
# A simple block against "brute force": a script that tries thousands of
# passwords one after another until one works. For every IP address (the number
# of a computer on the network) we remember the times of recent *failed*
# attempts. Once there are LOGIN_MAX_FAILURES within LOGIN_WINDOW_SEC, further
# attempts are refused until the oldest ones are old enough to be forgotten.
#
# Kept simple on purpose:
# - The counts are kept in memory, so each Gunicorn worker (a copy of the web
#   app) has its own counter, and an attacker effectively gets (workers x
#   limit) tries. With 2 workers and 10 tries per 15 minutes that is still only
#   about 2 guesses per minute: plenty to stop someone trying a list of common
#   passwords on a school network, without needing an extra database program
#   (like Redis).
# - We use request.remote_addr, which is the real visitor's IP address, because
#   ProxyFix reads the X-Forwarded-For header from nginx.
# - A successful login clears the counter for that IP address, so a teacher who
#   mistypes their password twice doesn't lock out the shared computer in the
#   staff room.
LOGIN_MAX_FAILURES = 10
LOGIN_WINDOW_SEC = 15 * 60

_failed_logins: dict[str, list[float]] = {}
_failed_logins_lock = threading.Lock()


def _login_throttled(ip: str) -> bool:
    """True when this IP address has too many recent failed login attempts.

    It also removes the times that are too old to count, so the list for this
    IP address shrinks again over time.
    """
    now = time.monotonic()
    with _failed_logins_lock:
        recent = [
            t for t in _failed_logins.get(ip, ())
            if now - t < LOGIN_WINDOW_SEC
        ]
        if recent:
            _failed_logins[ip] = recent
        else:
            _failed_logins.pop(ip, None)
        return len(recent) >= LOGIN_MAX_FAILURES


def _record_failed_login(ip: str) -> None:
    """Remember one failed attempt, and clean up IP addresses we no longer need.
    """
    now = time.monotonic()
    with _failed_logins_lock:
        _failed_logins.setdefault(ip, []).append(now)
        # Keep the list from growing forever: remove IP addresses whose
        # attempts are all too old. Only done when the list gets unusually
        # long.
        if len(_failed_logins) > 1000:
            for k in list(_failed_logins):
                if all(now - t >= LOGIN_WINDOW_SEC for t in _failed_logins[k]):
                    del _failed_logins[k]


def _clear_failed_logins(ip: str) -> None:
    """Forget the failed attempts of an IP address after a successful login."""
    with _failed_logins_lock:
        _failed_logins.pop(ip, None)


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    """Show the login form and handle a login attempt.

    On GET: render the login page with an empty form.
    On POST: check the username and password. If they are correct,
    store the user info in the session and redirect to the next page.
    If they are wrong, show an error message and stay on the login page.
    """
    if ui_logged_in():
        return redirect(url_for("agenda.agenda"))

    # Protection against an "open redirect": a link like
    # /login?next=https://evil.example that would send you to another website
    # after logging in. Unsafe ?next= values are quietly dropped, and you go to
    # the normal start page instead. The check below is exactly the one from
    # CodeQL's documentation (CodeQL is a tool that checks code for security
    # problems; see its rule py/url-redirection): only accept the value when
    # urlparse finds no scheme (like https:) and no website name, so it is a
    # plain path on our own site. Backslashes are removed first, because
    # browsers treat them like normal slashes but urlparse does not, so
    # '\evil.example' would otherwise slip through.
    #
    # The check is written out here (not in a separate helper function) so that
    # CodeQL sees the check right next to the redirect() it protects.
    raw_next = request.args.get("next") or request.form.get("next") or ""
    candidate = raw_next.replace("\\", "")
    parsed = urlparse(candidate)
    if candidate and not parsed.scheme and not parsed.netloc:
        next_url = candidate
    else:
        # No ?next= given: go to the main address of the site. monitoring.home
        # then sends the user to the first tab they may open. This used to be
        # /roosters, which gave error 403 for every user without the "roosters"
        # tab: fine when there was only one admin, but wrong now that users can
        # have limited access.
        next_url = url_for("monitoring.home")

    if request.method == "POST":
        ip = request.remote_addr or "?"
        if _login_throttled(ip):
            # Don't even check the password: that's the whole point. The
            # message is vague on purpose (no "N minutes left"), so it tells an
            # attacker as little as possible.
            flash(_("Te veel mislukte pogingen. Probeer het later opnieuw."))
            return render_template(
                "login.html",
                next_url=next_url,
                admin_user=ADMIN_USER,
                csrf_token=get_csrf_token(),
                tab=None,
            ), 429

        # Make the user name lower case: the user list doesn't care about
        # capitals, so "Alice" and "alice" are the same account. Removing
        # spaces at the start and end helps when someone types a space by
        # accident.
        u = (request.form.get("username") or "").strip().lower()
        p = request.form.get("password") or ""
        user = users_mod.verify_user(u, p)
        if user is not None:
            _clear_failed_logins(ip)
            # Stop 'session fixation': an attack where someone puts a session
            # cookie they know into your browser *before* you log in, hoping
            # the site keeps using it afterwards. Then their copy of the cookie
            # would be logged in too. Defence: throw away everything that was
            # in the session before the login (including the CSRF token made on
            # the login page), so a planted cookie is worthless right away.
            # get_csrf_token() then makes a new token for the next page.
            session.clear()
            session.permanent = True
            session["user"] = u
            # rol and tabs are filled in here for the page that comes next, but
            # users.json is the real source: _refresh_user_permissions in
            # webinterface updates them from users.json on every request. So
            # changes to a user's rights (and deleting a user) count right
            # away, not only at the next login.
            session["rol"] = user.get("rol", "gebruiker")
            session["tabs"] = list(user.get("tabs") or [])
            return redirect(next_url)
        _record_failed_login(ip)
        flash(_("Onjuiste inloggegevens."))

    return render_template(
        "login.html",
        next_url=next_url,
        admin_user=ADMIN_USER,
        csrf_token=get_csrf_token(),
        tab=None,  # no active tab on the login page
    )


@auth_bp.route("/logout", methods=["POST"])
def logout():
    """Log the current user out by emptying their session.

    Only POST (the button in the menu, with a CSRF token). The old GET version
    meant that any other website could log a user out with a hidden <img
    src="/logout">. That does no harm to the data, but there is no reason to
    allow it. Admins who used to type /logout in the address bar can use the
    button in the menu.
    """
    # session.clear() instead of only pop("user"): this also throws away the
    # CSRF token and the session.permanent setting. At the next login
    # everything is made fresh.
    session.clear()
    return redirect(url_for("auth.login"))
