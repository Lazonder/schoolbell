"""Tests for logging in with more users (step 2 of docs/multi-user-plan.md).

These tests make sure that:

* the admin from the environment variables is put into ``users.json`` on the
  first request (by the setup that runs before each request);
* logging in fills ``session["rol"]`` and ``session["tabs"]``, not only
  ``session["user"]``;
* ``ui_logged_in`` accepts any user, not only the old single admin.

The checks per tab are tested in test_tab_required.py.
"""

import json

from core import users as core_users
from tests._helpers import TEST_PASSWORD, csrf_from_html


# ---- Creating the first user from the environment variables ----------


def test_bootstrap_creates_admin_on_first_request(client, tmp_path):
    """The first request to any page creates users.json from the environment
    admin.

    conftest.py sets SCHOOLBELL_WEB_USER=admin and a password hash for
    TEST_PASSWORD. After visiting /login (a public page), users.json must exist
    with one admin in it.
    """
    # Check first: users.json doesn't exist yet (new temporary folder).
    users_path = core_users.USERS_PATH
    # Drive any request to fire the before_request hook.
    client.get("/login")
    # Now the store should be populated.
    with open(users_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    assert "admin" in data
    assert data["admin"]["rol"] == "admin"
    assert data["admin"]["tabs"] == ["*"]


def test_bootstrap_is_idempotent(client):
    """Two requests don't create the admin twice, and don't change the record.
    """
    client.get("/login")
    users_path = core_users.USERS_PATH
    with open(users_path, "r", encoding="utf-8") as f:
        first = json.load(f)
    client.get("/login")
    with open(users_path, "r", encoding="utf-8") as f:
        second = json.load(f)
    # Exactly the same dict. If the setup had rewritten anything (for example a
    # new 'aangemaakt' time on every call), the times would differ.
    assert first == second


def test_bootstrap_skips_when_store_already_populated(client):
    """An existing user list wins over the environment admin.

    Example: an admin renamed the environment user but left the old admin in
    users.json. The setup must not add a second admin from the environment.
    """
    # Pre-seed: write one regular admin under a different name.
    core_users.create_user("kees", "passw0rd!", "admin", ["*"])
    initial = core_users.load_users()
    # Now send a request. The environment admin is "admin", which is NOT in the
    # list yet, but the setup must still do nothing, because the list is not
    # empty.
    client.get("/login")
    assert core_users.load_users() == initial
    assert "admin" not in core_users.load_users()


# ---- Login populates the session ----------------------------------


def test_login_sets_user_rol_tabs(client):
    """A successful login stores user + rol + tabs in the session."""
    r = client.get("/login")
    csrf = csrf_from_html(r.get_data(as_text=True))
    r = client.post(
        "/login",
        data={"_csrf": csrf, "username": "admin", "password": TEST_PASSWORD},
        follow_redirects=False,
    )
    assert r.status_code in (302, 303), r.get_data(as_text=True)
    with client.session_transaction() as sess:
        assert sess["user"] == "admin"
        assert sess["rol"] == "admin"
        assert sess["tabs"] == ["*"]


def test_login_lowercases_username(client):
    """Typing "Admin" matches the stored "admin" record.

    Both create_user and the login page make the name lower case. This test
    checks the login page part: without it, the login would fail and the user
    would see "Onjuiste inloggegevens".
    """
    r = client.get("/login")
    csrf = csrf_from_html(r.get_data(as_text=True))
    r = client.post(
        "/login",
        data={"_csrf": csrf, "username": "ADMIN", "password": TEST_PASSWORD},
        follow_redirects=False,
    )
    assert r.status_code in (302, 303)
    with client.session_transaction() as sess:
        # Stored as lowercase, not the typed-in form.
        assert sess["user"] == "admin"


def test_login_with_wrong_password_does_not_create_session(client):
    r = client.get("/login")
    csrf = csrf_from_html(r.get_data(as_text=True))
    r = client.post(
        "/login",
        data={"_csrf": csrf, "username": "admin", "password": "wrong"},
        follow_redirects=False,
    )
    # No redirect to a protected page, the login form re-renders.
    assert r.status_code == 200
    with client.session_transaction() as sess:
        assert "user" not in sess
        assert "rol" not in sess
        assert "tabs" not in sess


# ---- Non-admin users can also log in -------------------------------


def test_gebruiker_can_log_in_and_session_reflects_tabs(client):
    """A non-admin user logs in and gets their restricted tab list."""
    # Put a normal user in the list first. Creating the environment admin
    # happens on the first request, but it does nothing because the list is no
    # longer empty when we get to /login.
    core_users.create_user(
        "anna", "passw0rd!", "gebruiker", ["agenda", "roosters"]
    )

    r = client.get("/login")
    csrf = csrf_from_html(r.get_data(as_text=True))
    r = client.post(
        "/login",
        data={"_csrf": csrf, "username": "anna", "password": "passw0rd!"},
        follow_redirects=False,
    )
    assert r.status_code in (302, 303)
    with client.session_transaction() as sess:
        assert sess["user"] == "anna"
        assert sess["rol"] == "gebruiker"
        assert sess["tabs"] == ["agenda", "roosters"]


# ---- Settings API gating -------------------------------------------


def test_settings_api_blocks_user_without_settings_tab(client):
    """A user without the "settings" tab can't use /api/settings.

    Step 3 replaced @require_admin with @tab_required("settings") on the
    settings addresses. So an admin still gets through (their tabs list is
    ["*"]), but a normal user only reaches the API when they were given the
    "settings" tab.
    """
    # Create a regular user without "settings" and log them in.
    core_users.create_user("anna", "passw0rd!", "gebruiker", ["agenda"])
    r = client.get("/login")
    csrf = csrf_from_html(r.get_data(as_text=True))
    r = client.post(
        "/login",
        data={"_csrf": csrf, "username": "anna", "password": "passw0rd!"},
        follow_redirects=False,
    )
    assert r.status_code in (302, 303)

    # GET (no CSRF needed) is easier to assert on. The body shape
    # is part of the tab_required contract: fetch() callers can show
    # a specific error message based on this string.
    r = client.get("/api/settings")
    assert r.status_code == 403
    assert r.get_json() == {"error": "tab_required"}


# ---- Logout ----------------------------------------------------------


def test_logout_clears_role_and_tabs(logged_in_client, csrf_token):
    # POST /logout is CSRF-protected like every other POST; pass the
    # token alongside the session cookie that logged_in_client
    # already carries.
    r = logged_in_client.post("/logout", data={"_csrf": csrf_token})
    assert r.status_code in (302, 303)
    with logged_in_client.session_transaction() as sess:
        assert "user" not in sess
        assert "rol" not in sess
        assert "tabs" not in sess
