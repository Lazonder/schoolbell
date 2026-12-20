"""The list of users, stored in ``data/users.json``.

This file uses plain Python on purpose: no Flask, and no import of
``webinterface``. That keeps the tests simple (no running app needed). It also
avoids a circular import (two files that each import the other): ``core.auth``
imports this file, and ``webinterface`` imports ``core.auth`` while it loads.

What ``data/users.json`` looks like on disk:

    {
      "alice": {
        "pwhash":     "pbkdf2:sha256:...",
        "rol":        "admin",          # "admin" | "gebruiker"
        "tabs":       ["*"],            # tab names, or ["*"] for all
        "aangemaakt": "2026-05-14T10:00:00Z"
      },
      ...
    }

pwhash is a hash of the password: a scrambled version from which the password
itself can't be read back, but which can be used to check a password.

The roles are simple: ``admin`` may open every tab. An admin record still keeps
its ``tabs`` field, so when an admin is turned back into a normal user, the
earlier tabs come back instead of being wiped. ``["*"]`` is the fixed marker
for "all tabs".

User names don't care about capital letters when you look them up, and are
stored in lower case. So ``"Alice"`` and ``"alice"`` can never both exist.
"""

import fcntl
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Optional

from werkzeug.security import check_password_hash, generate_password_hash


# ---- Paths -----------------------------------------------------------
#
# Same way of finding the folder as ``webinterface.BASE_DIR`` (first the
# environment variable, otherwise the folder of this file). We can't import
# DATA_DIR from there: ``core.auth`` (which webinterface imports while it
# loads) imports this file, and importing webinterface back here would make the
# files import each other. Working out the path here keeps this file
# independent.
_BASE_DIR = os.environ.get("SCHOOLBELL_BASE_DIR") or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))
)
DATA_DIR = os.path.join(_BASE_DIR, "data")
USERS_PATH = os.path.join(DATA_DIR, "users.json")


# ---- Fixed values and checks -----------------------------------------

# The tab names come from the ``tab=...`` value that every blueprint passes to
# render_template (see the menu in base.html). When a new tab is added to the
# website, add its name here too, so the checks accept it. ``"gebruikers"`` is
# the user management page itself.
#
# ``TAB_ORDER`` follows the order of the menu in base.html.
# :func:`first_accessible_tab` uses it to choose a sensible start page when a
# user who is not an admin opens ``/``. ``KNOWN_TABS`` is the same set without
# an order, which the checks use. Keep both the same when you add or rename a
# tab.
TAB_ORDER: tuple = (
    "agenda",
    "roosters",
    "standaardweek",
    "geluiden",
    "logs",
    "settings",
    "gebruikers",
)
KNOWN_TABS: frozenset = frozenset(TAB_ORDER)

# Roles. ``ADMIN`` may open every tab. We keep the role names in fixed
# variables, so other code doesn't type "admin" or "gebruiker" by hand
# everywhere. Then a typo like ``rol == "amdin"`` gives an error straight away,
# instead of quietly being False.
ADMIN = "admin"
GEBRUIKER = "gebruiker"
KNOWN_ROLES: frozenset = frozenset({ADMIN, GEBRUIKER})

# Allowed characters in a user name: lower-case letters, digits, underscore and
# dash. Length 2..32. User names are made lower case before this check, so
# capital letters don't need to be in the pattern.
USERNAME_RE = re.compile(r"^[a-z0-9_-]{2,32}$")

MIN_PASSWORD_LEN = 8


# ---- Locking the file --------------------------------------------------


@contextmanager
def _locked_users():
    """Keep users.json locked while you read, change and save it.

    Same idea as ``webinterface.locked_json`` and ``settings_store.locked``: a
    separate ``users.json.lock`` file next to it is locked with
    ``fcntl.flock(LOCK_EX)`` (only one holder at a time, everyone else waits)
    for as long as the with-block runs. You get ``(data, save)``, so you decide
    whether to save your changes. Not calling ``save()`` leaves the file as it
    was; handy when a check fails halfway.

    When several programs work at the same time: two that want to write wait
    for each other at the lock. A third one that only reads (via
    :func:`load_users`) sees either the old or the new version, never something
    in between, because ``os.replace`` puts the new file in place in one step.
    """
    os.makedirs(os.path.dirname(USERS_PATH), exist_ok=True)
    lock_path = USERS_PATH + ".lock"
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        data = _read()

        def save(new_data: dict) -> None:
            """Save ``new_data`` to users.json (only inside the with-block)."""
            _write(new_data)

        yield data, save
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def _read() -> dict:
    """Read users.json. Returns ``{}`` when the file is missing.

    A missing file is normal on a fresh install: webinterface fills it with the
    admin from the environment variables on the first request. So a missing
    file counts as an empty user list, not as an error.
    """
    try:
        with open(USERS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _write(data: dict) -> None:
    """Replace users.json with ``data``, all at once.

    Writes a temporary file in the same folder, uses ``fsync`` to make sure it
    is really on the disk, and then puts it in place with ``os.replace``. That
    last step happens in one go, so after a crash you see either the old file
    or the complete new one, never half a file.
    """
    os.makedirs(os.path.dirname(USERS_PATH), exist_ok=True)
    tmp = USERS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, USERS_PATH)


# ---- Reading users ---------------------------------------------------


def load_users() -> dict:
    """Return all users as one dict.

    Only reads. If you need to check several names, or go through all names,
    use this instead of calling :func:`get_user` many times, which reads the
    disk every time.
    """
    return _read()


def get_user(username: str) -> Optional[dict]:
    """Return the record of ``username``, or None if there is no such user.

    Capital letters don't matter (names are stored in lower case):
    ``get_user("Alice")`` and ``get_user("alice")`` return the same record.
    """
    return _read().get(username.strip().lower())


def is_admin(user: dict) -> bool:
    """True if this user record has the admin role.

    Safe with missing or broken records: a dict without a ``rol`` field gives
    False instead of an error.
    """
    return user.get("rol") == ADMIN


def user_can_access(user: dict, tab: str) -> bool:
    """True if ``user`` may see and change the tab called ``tab``.

    The admin role may open every tab. Normal users may only open the tabs in
    their list. ``"*"`` is short for "all tabs": admins have it, normal users
    never do (the save functions take care of that).
    """
    if is_admin(user):
        return True
    tabs = user.get("tabs") or []
    return "*" in tabs or tab in tabs


def first_accessible_tab(tabs: list) -> Optional[str]:
    """Return the first tab, in menu order, that the user may see.

    Used to give a user who is not an admin a sensible start page after logging
    in. An admin (``tabs == ["*"]``) starts on the first tab in
    :data:`TAB_ORDER`. A normal user with, say, ``["geluiden"]`` starts on
    Geluiden. A user without any tab (which shouldn't happen, unless an admin
    made a broken record) gets ``None``, and the caller decides what to do
    (usually log them out).
    """
    if "*" in tabs:
        return TAB_ORDER[0]
    for t in TAB_ORDER:
        if t in tabs:
            return t
    return None


def admin_count() -> int:
    """Number of admin accounts in the user list.

    :func:`update_user` and :func:`delete_user` use it to refuse removing the
    last admin. Without that safety net you could lock yourself out of the user
    management page for good.
    """
    return sum(1 for u in _read().values() if u.get("rol") == ADMIN)


def verify_user(username: str, password: str) -> Optional[dict]:
    """Return the user record when the password is right, otherwise None.

    When the result is not None, ``password`` matched the stored hash, so the
    caller can fill the session with it without checking again.

    Note: "user does not exist" and "wrong password" both give None, without
    saying which one it was. That is on purpose: a login page should not tell
    strangers which user names exist.
    """
    user = get_user(username)
    if user is None:
        return None
    if not check_password_hash(user["pwhash"], password):
        return None
    return user


# ---- Checks ------------------------------------------------------------


def _validate(
    username: str,
    *,
    password: Optional[str],
    rol: str,
    tabs: list,
) -> None:
    """Raise ValueError if any field breaks the rules.

    Called from :func:`create_user` and :func:`update_user`. Pass
    ``password=None`` to skip the password check (used when only the role or
    tabs change).
    """
    if not USERNAME_RE.match(username):
        raise ValueError(
            "Ongeldige gebruikersnaam: alleen kleine letters, cijfers, "
            "'_' en '-' toegestaan (2-32 tekens)"
        )
    if password is not None and len(password) < MIN_PASSWORD_LEN:
        raise ValueError(
            f"Wachtwoord moet minstens {MIN_PASSWORD_LEN} tekens hebben"
        )
    if rol not in KNOWN_ROLES:
        raise ValueError(f"Onbekende rol: {rol!r}")
    for t in tabs:
        if t != "*" and t not in KNOWN_TABS:
            raise ValueError(f"Onbekende tab: {t!r}")


# ---- Adding, changing and removing users -------------------------------


def create_user(
    username: str, password: str, rol: str, tabs: list
) -> None:
    """Add a new user.

    Raises ValueError when a check fails or the user name already exists.
    Admins always get ``tabs=["*"]``, whatever the caller passed, so the saved
    record matches how :func:`is_admin` and :func:`user_can_access` read it.
    """
    username = username.strip().lower()
    _validate(username, password=password, rol=rol, tabs=tabs)
    with _locked_users() as (data, save):
        if username in data:
            raise ValueError(f"Gebruiker bestaat al: {username!r}")
        data[username] = {
            "pwhash": generate_password_hash(password),
            "rol": rol,
            "tabs": ["*"] if rol == ADMIN else list(tabs),
            "aangemaakt": datetime.now(timezone.utc).isoformat(),
        }
        save(data)


def update_user(
    username: str,
    *,
    password: Optional[str] = None,
    rol: Optional[str] = None,
    tabs: Optional[list] = None,
) -> None:
    """Change one or more fields of an existing user.

    Any mix of ``password``, ``rol`` and ``tabs`` is allowed; fields left at
    ``None`` stay as they are. Raises ValueError when:
    - the user doesn't exist,
    - a new value fails a check,
    - the change would turn the last admin into a normal user (then nobody
      could open the user management page any more).
    """
    username = username.strip().lower()
    with _locked_users() as (data, save):
        if username not in data:
            raise ValueError(f"Gebruiker niet gevonden: {username!r}")
        current = data[username]
        new_rol = rol if rol is not None else current["rol"]
        new_tabs = tabs if tabs is not None else current["tabs"]
        _validate(
            username, password=password, rol=new_rol, tabs=new_tabs
        )
        # Protect the last admin: refuse only when this user IS an admin now,
        # the new role is NOT admin, and there is no other admin. We count
        # inside the lock, so a delete at the same moment can't get in between.
        if current["rol"] == ADMIN and new_rol != ADMIN:
            other_admins = sum(
                1
                for u, rec in data.items()
                if u != username and rec.get("rol") == ADMIN
            )
            if other_admins == 0:
                raise ValueError(
                    "De laatste admin kan niet gedegradeerd worden"
                )
        current["rol"] = new_rol
        current["tabs"] = ["*"] if new_rol == ADMIN else list(new_tabs)
        if password is not None:
            current["pwhash"] = generate_password_hash(password)
        save(data)


def bootstrap_from_env(
    admin_user: Optional[str], admin_hash: Optional[str]
) -> None:
    """Create the first user from the old environment variables, once.

    Older installs (from before there could be more users) only had
    ``SCHOOLBELL_WEB_USER`` and ``SCHOOLBELL_WEB_PWHASH`` in
    ``/etc/schoolbell/web.env``. Now ``users.json`` is the one place where
    users are stored. This function connects the two: every time the app
    starts, it checks whether the user list is empty and, if so, adds one admin
    made from those values.

    Safe to run many times (running it twice has the same effect as once). As
    soon as ``users.json`` has any user, it does nothing, even if the
    environment variables change. From then on the admin can rename themselves,
    change their password, or add users on the website, without ever touching
    ``web.env`` again.

    Notes:
    - The password ``hash`` is copied as it is; we never see the password
      itself (and it may not even be in the environment: only the daemon's
      environment file keeps it, for HTTP Basic Auth).
    - If either value is empty, nothing happens. A fresh install without these
      variables just shows a login page where nobody can log in yet, until
      someone adds an admin (as install.sh always did).
    - A user name that breaks the rules is quietly skipped instead of crashing
      the app at start: a mistake in the environment file shouldn't take the
      whole website down.
    """
    if not admin_user or not admin_hash:
        return
    # Quick check first: skip the lock when the file already has users. This
    # runs on every request (via before_request), so skipping the lock here
    # saves work on every request.
    if _read():
        return
    with _locked_users() as (data, save):
        # Check again inside the lock: another worker might have created the
        # first user between our quick check and getting the lock.
        if data:
            return
        username = admin_user.strip().lower()
        if not USERNAME_RE.match(username):
            return
        data[username] = {
            "pwhash": admin_hash,
            "rol": ADMIN,
            "tabs": ["*"],
            "aangemaakt": datetime.now(timezone.utc).isoformat(),
        }
        save(data)


def delete_user(username: str) -> None:
    """Remove a user from the list.

    Deleting a user name that doesn't exist does nothing (no error). Raises
    ValueError when it would remove the last admin; see :func:`update_user` for
    the same protection.
    """
    username = username.strip().lower()
    with _locked_users() as (data, save):
        if username not in data:
            return
        if data[username].get("rol") == ADMIN:
            other_admins = sum(
                1
                for u, rec in data.items()
                if u != username and rec.get("rol") == ADMIN
            )
            if other_admins == 0:
                raise ValueError(
                    "De laatste admin kan niet verwijderd worden"
                )
        del data[username]
        save(data)
