"""Login helpers, used by every page that needs a login.

There are two ways to log in:

1. **Session login**, for people in a browser. The ``/login`` page checks the
   user name and password in the user list (:mod:`core.users`), and then sets
   ``session["user"]``, ``session["rol"]`` and ``session["tabs"]``. Every
   protected page checks the session via :func:`ui_login_required`.
2. **HTTP Basic Auth**, for the daemon (the background program that rings the
   bells) when it asks ``/api/effectief-rooster`` for the schedule. The daemon
   sends its user name and password with every request (in a header: an extra
   line of information). ``flask_httpauth`` checks them with the ``auth``
   object below, which asks :func:`core.users.verify_user` and also requires
   the admin role.

The two ways are kept apart on purpose. A person in a browser who is not logged
in is sent to /login. The daemon can't fill in a login page, so it gets error
401 (not logged in) with a ``WWW-Authenticate`` header, so it knows it has to
send its login details.

This file also has :func:`require_admin` for the API addresses (web addresses
for programs, not people) that the page calls with ``fetch()`` (JavaScript
asking the server for data). Instead of sending the browser to /login (fetch()
would follow that without telling anyone), it returns error ``401`` or ``403``
as JSON (the text format of our data), so the JavaScript can show a useful
message.

Older installs (from before there could be more users) only had
``SCHOOLBELL_WEB_USER`` and ``SCHOOLBELL_WEB_PWHASH`` in
``/etc/schoolbell/web.env``. Those values are still read when this file loads.
:func:`core.users.bootstrap_from_env` uses them to create the first user in
``data/users.json`` on the first start, so existing installs keep working
without any manual steps.

A decorator, used a lot below, is a function you put above another function
with @. It wraps the function and adds something, here: a login check before
the page runs.
"""

import os
import secrets
from functools import wraps

from flask import abort, jsonify, redirect, request, session, url_for
from flask_httpauth import HTTPBasicAuth
from werkzeug.security import check_password_hash

from core import users as users_mod


# The old admin login details, read from the environment variables when this
# file loads. On the school machine /etc/schoolbell/web.env sets them. They are
# only used to create the first user in users.json on the first start (see
# core.users.bootstrap_from_env); after that, users.json is the one place where
# users are stored.
#
# FALLBACK_PLAIN (a plain password) is only used once, during a fresh
# install.sh run. As soon as a password hash exists, SCHOOLBELL_WEB_PASS should
# be removed from the environment file.
ADMIN_USER = os.getenv("SCHOOLBELL_WEB_USER", "admin")
ADMIN_HASH = os.getenv("SCHOOLBELL_WEB_PWHASH")      # a password hash, e.g. pbkdf2:sha256:...
FALLBACK_PLAIN = os.getenv("SCHOOLBELL_WEB_PASS")    # plain password, only for the very first start


# One HTTPBasicAuth object for the whole app. Pages that need Basic Auth use
# ``@auth.login_required``. flask_httpauth calls the function registered below
# (verify_password) to check the user name and password.
auth = HTTPBasicAuth()


# ---- Login for people (with a session cookie) ----------------------


def _check_password(username: str, plain: str) -> bool:
    """Old name, kept so older code keeps working: calls
    :func:`core.users.verify_user`.

    The old form with only a password, ``_check_password(plain)``, from before
    there could be more users, is gone; callers must now also pass the user
    name. This function only passes the call on. New code should call
    :func:`core.users.verify_user` directly, because that also returns the
    user's role and tabs.
    """
    return users_mod.verify_user(username, plain) is not None


def ui_logged_in() -> bool:
    """True when the current request comes from someone who is logged in.

    Works with several users: ``session["user"]`` being there is enough; we no
    longer compare with one admin name. Checks on the role (for example "is
    this user an admin?") use :func:`require_admin`, or look at
    ``session.get("rol")`` directly.
    """
    return bool(session.get("user"))


def ui_login_required(view):
    """Decorator that sends visitors who are not logged in to /login.

    It wraps a page function: when the visitor isn't logged in, Flask answers
    with a redirect (an instruction to the browser to go to another address) to
    ``/login?next=...``. The ``next`` part remembers where the user was going,
    so the login page can send them there after logging in.
    """
    @wraps(view)
    def wrapper(*args, **kwargs):
        """Run the page when the visitor is logged in; otherwise send them to
        /login.
        """
        if ui_logged_in():
            return view(*args, **kwargs)
        # remember where to go back to after logging in
        nxt = request.full_path if request.query_string else request.path
        return redirect(url_for("auth.login", next=nxt))
    return wrapper


def get_csrf_token() -> str:
    """Return the CSRF token of the current session, and make one if needed.

    CSRF (Cross-Site Request Forgery) is when another website secretly sends a
    form to our site. Each visitor gets one random token, stored in their
    session cookie. Forms send it as the field ``_csrf``; fetch() requests send
    it as the header ``X-CSRF-Token``. ``csrf_protect`` (in webinterface.py)
    checks it on every POST request (a request that sends or changes
    something).
    """
    tok = session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(32)
        session["csrf"] = tok
    return tok


def tab_required(tab_naam: str):
    """Make a decorator that only lets users with a certain tab through.

    What happens to whom:

    - A visitor who is not logged in:
      * normal page: sent to /login?next=... (so the browser comes back to this
        page after logging in).
      * API address: error 401 as JSON ``{"error": "auth_required"}``.
    - A logged-in user without the tab:
      * normal page: error 403 (forbidden); Flask shows our own "no access"
        page (see webinterface.forbidden).
      * API address: error 403 as JSON ``{"error": "tab_required"}``.
    - Admins always get through: an admin has ``tabs == ["*"]`` in the user
      list, and ``"*"`` counts as "every tab".

    How we recognise an API address: we look at ``request.path``. Everything
    under ``/api/`` counts as a request from fetch() or another program, so it
    gets a JSON answer instead of a redirect. fetch() would follow a redirect
    without telling anyone, so the page's JavaScript would never notice that
    the login failed.

    How to use it:

        @blueprint.route("/agenda")
        @tab_required("agenda")
        def agenda():
            ...
    """
    def deco(view):
        """The decorator itself: wrap the page function ``view``."""
        @wraps(view)
        def wrapper(*args, **kwargs):
            """Check login and tab, then run the page or refuse."""
            is_api = request.path.startswith("/api/")
            if not ui_logged_in():
                if is_api:
                    return jsonify(error="auth_required"), 401
                nxt = (
                    request.full_path
                    if request.query_string
                    else request.path
                )
                return redirect(url_for("auth.login", next=nxt))
            tabs = session.get("tabs") or []
            if "*" in tabs or tab_naam in tabs:
                return view(*args, **kwargs)
            if is_api:
                return jsonify(error="tab_required"), 403
            abort(403)
        return wrapper
    return deco


def admin_page_required(view):
    """Decorator for admin pages in the browser (the page version of
    :func:`require_admin`).

    Same goal (only admins get through), but for normal pages instead of
    fetch() requests:

    - A visitor who is not logged in: sent to ``/login?next=...``, so they come
      back to the admin page after logging in.
    - A logged-in user who is not an admin: ``abort(403)``; Flask then shows
      our own "no access" page.

    Use :func:`require_admin` for ``/api/...`` addresses that return JSON, and
    this one for admin pages like ``/gebruikers``.
    """
    @wraps(view)
    def wrapper(*args, **kwargs):
        """Check login and admin role, then run the page or refuse."""
        if not ui_logged_in():
            nxt = (
                request.full_path
                if request.query_string
                else request.path
            )
            return redirect(url_for("auth.login", next=nxt))
        if session.get("rol") != "admin":
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def require_admin(f):
    """Decorator for API addresses (JSON) that need a logged-in admin.

    Returns error 401 as JSON (not logged in) or 403 (logged in but not an
    admin) instead of sending the browser to /login. That way the fetch()
    requests on the page get an answer they can understand. fetch() would
    follow a redirect without telling anyone, and the page's JavaScript would
    never notice that the login failed.
    """
    @wraps(f)
    def wrapper(*args, **kwargs):
        """Check login and admin role, then run the function or return a JSON
        error.
        """
        if not ui_logged_in():
            return jsonify(error="auth_required"), 401
        if session.get("rol") != "admin":
            return jsonify(error="admin_required"), 403
        return f(*args, **kwargs)
    return wrapper


# ---- HTTP Basic Auth (only used by the daemon) ------------------


@auth.verify_password
def verify_password(username, password):
    """Check the user name and password that the daemon sends with HTTP Basic
    Auth.

    As planned in the design for more users (multi-user-plan.md section 3.4),
    the daemon may log in with any admin account in users.json. A normal user
    (not admin), even one with the ``roosters`` tab, can't use this way in: the
    daemon belongs to the admin role.

    The old admin from the environment variables (``SCHOOLBELL_WEB_USER`` /
    ``SCHOOLBELL_WEB_PWHASH`` / ``SCHOOLBELL_WEB_PASS``) still works as an
    emergency way in. So a freshly installed machine works before the first
    user has been created, and an admin who deletes ``users.json`` to fix a
    problem can still get back in.
    """
    user = users_mod.verify_user(username, password)
    if user is not None and users_mod.is_admin(user):
        return True

    # Emergency way in via the environment variables: only the configured admin
    # name gets here.
    if username != ADMIN_USER:
        return False
    if ADMIN_HASH:
        return check_password_hash(ADMIN_HASH, password)
    if FALLBACK_PLAIN:
        return password == FALLBACK_PLAIN  # plain password, only for the very first start
    return False
