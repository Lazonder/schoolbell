"""Tests for logging in and the CSRF protection, through the real web pages.

The tests of the helper functions (test_helpers.py, test_vakanties_fetcher.py,
...) cover the data well, but they don't catch the kind of mistake that breaks
logging in: forgetting an @ui_login_required decorator, making the CSRF check
less strict, or breaking the protection against session fixation in /login.
This file goes through the real Flask pages with the test client, so such
mistakes show up as failing tests instead of as a broken website.

Names used (all three come from tests/conftest.py):
    - `client`           = test client that is not logged in, with its own temporary folders.
    - `logged_in_client` = the same client, already logged in via POST /login.
    - `csrf_token`       = a CSRF token that belongs to the session of `logged_in_client`.
"""

from tests._helpers import TEST_PASSWORD, csrf_from_html


# ---------------------------------------------------------------------------
# Anonymous access / redirects
# ---------------------------------------------------------------------------


def test_root_redirects_when_anonymous(client):
    # A browser hitting / without a session cookie should land on /login.
    # 302 (or 303) with a Location pointing somewhere under /login is
    # enough — the exact tail (?next=...) is implementation detail.
    r = client.get("/", follow_redirects=False)
    assert r.status_code in (301, 302, 303)
    assert "/login" in r.headers["Location"]


def test_protected_route_redirects_to_login(client):
    # /roosters needs a login (@tab_required). Without a login, a GET must be
    # sent to /login, instead of showing the page or answering 401. This test
    # notices it when that check is made weaker or removed by accident.
    r = client.get("/roosters", follow_redirects=False)
    assert r.status_code in (301, 302, 303)
    assert "/login" in r.headers["Location"]


def test_login_page_renders_for_anonymous(client):
    r = client.get("/login")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    # The CSRF token must be in the form, so the next POST can send it along.
    # If this fails, logging in doesn't work at all.
    assert csrf_from_html(body)


def test_api_settings_get_requires_auth(client):
    # /api/settings returns JSON, so without a login it answers 401 as JSON
    # instead of sending you to /login: the fetch() requests on the settings
    # page need an answer they can read. This test notices an accidental change
    # back to a redirect, which would break the JavaScript of the settings
    # page.
    r = client.get("/api/settings", follow_redirects=False)
    assert r.status_code == 401
    assert r.get_json() == {"error": "auth_required"}


# ---------------------------------------------------------------------------
# Login flow
# ---------------------------------------------------------------------------


def test_login_with_wrong_password_re_renders_form(client):
    # Wrong password should NOT 200 onto agenda; it should re-render
    # /login (still 200, but the page itself, not a redirect).
    r = client.get("/login")
    csrf = csrf_from_html(r.get_data(as_text=True))
    r = client.post(
        "/login",
        data={"_csrf": csrf, "username": "admin", "password": "obviously-wrong"},
        follow_redirects=False,
    )
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    # The login form must be shown again. We don't check the exact message
    # text, only that we are back on the login page (it has a password field).
    assert 'name="password"' in body


def test_login_with_correct_password_redirects(client):
    r = client.get("/login")
    csrf = csrf_from_html(r.get_data(as_text=True))
    r = client.post(
        "/login",
        data={"_csrf": csrf, "username": "admin", "password": TEST_PASSWORD},
        follow_redirects=False,
    )
    assert r.status_code in (302, 303)
    # Where you go after logging in comes from `next_url`; without ?next= it is
    # the main address '/', which then sends you to your first tab. We don't
    # check the exact address, because the default is a design choice, but it
    # must NOT be /login.
    assert "/login" not in r.headers["Location"]


# ---------------------------------------------------------------------------
# Open-redirect defense: ?next=... is only honoured for local paths
# ---------------------------------------------------------------------------


def test_login_honours_safe_next_param(client):
    # A normal ?next=/agenda must survive the login: after logging in you must
    # land on /agenda, not on the default page.
    r = client.get("/login?next=/agenda")
    csrf = csrf_from_html(r.get_data(as_text=True))
    r = client.post(
        "/login",
        data={
            "_csrf": csrf,
            "username": "admin",
            "password": TEST_PASSWORD,
            "next": "/agenda",
        },
        follow_redirects=False,
    )
    assert r.status_code in (302, 303)
    assert r.headers["Location"].endswith("/agenda")


def _post_login_with_next(client, next_value):
    """Log in as admin with the given ?next= value, and return the answer."""
    r = client.get("/login")
    csrf = csrf_from_html(r.get_data(as_text=True))
    return client.post(
        "/login",
        data={
            "_csrf": csrf,
            "username": "admin",
            "password": TEST_PASSWORD,
            "next": next_value,
        },
        follow_redirects=False,
    )


def test_login_rejects_absolute_url_in_next(client):
    # Open-redirect defense: ?next=https://evil.example must be
    # silently discarded. The post-login redirect should NOT lead
    # off-site.
    r = _post_login_with_next(client, "https://evil.example/phishing")
    assert r.status_code in (302, 303)
    loc = r.headers["Location"]
    assert "evil.example" not in loc, (
        "Absolute external URL was accepted as ?next= target — "
        "open-redirect protection regressed."
    )


def test_login_rejects_protocol_relative_url_in_next(client):
    # //evil.example is a protocol-relative URL: the browser resolves
    # it with the current scheme but a different host. Must be
    # rejected as firmly as a fully absolute URL.
    r = _post_login_with_next(client, "//evil.example/phishing")
    assert r.status_code in (302, 303)
    loc = r.headers["Location"]
    assert "evil.example" not in loc


def test_login_rejects_javascript_scheme_in_next(client):
    # javascript: URLs would execute in the browser when followed.
    # Reject the same way.
    r = _post_login_with_next(client, "javascript:alert(1)")
    assert r.status_code in (302, 303)
    loc = r.headers["Location"]
    assert "javascript" not in loc.lower()


def test_login_clears_old_csrf_token(client):
    # Session-fixation defense: anything in the session before login
    # gets discarded. A token captured from /login should NOT match
    # the token issued on the post-login page, because session.clear()
    # ran in between.
    r = client.get("/login")
    csrf_before = csrf_from_html(r.get_data(as_text=True))
    client.post(
        "/login",
        data={"_csrf": csrf_before, "username": "admin", "password": TEST_PASSWORD},
        follow_redirects=False,
    )
    r = client.get("/roosters")
    csrf_after = csrf_from_html(r.get_data(as_text=True))
    assert csrf_before != csrf_after, (
        "Pre- and post-login CSRF tokens are equal — session.clear() "
        "may have been removed from the login route, reopening the "
        "session-fixation hole."
    )


def test_logout_requires_post(logged_in_client):
    # GET /logout is gone: it made logout CSRF-able via a simple
    # <img src="/logout"> on any third-party page.
    r = logged_in_client.get("/logout")
    assert r.status_code == 405


def test_logout_drops_session(logged_in_client, csrf_token):
    # /logout is wired as POST-only. POST goes
    # through the same CSRF gate as every other state-changing route,
    # so we send the token. After the redirect, hitting a protected
    # route should bounce back to /login — i.e. the session was
    # actually cleared, not just marked-but-still-valid.
    r = logged_in_client.post(
        "/logout", data={"_csrf": csrf_token}, follow_redirects=False
    )
    assert r.status_code in (301, 302, 303)
    r = logged_in_client.get("/roosters", follow_redirects=False)
    assert r.status_code in (301, 302, 303)
    assert "/login" in r.headers["Location"]


# ---------------------------------------------------------------------------
# Authed access
# ---------------------------------------------------------------------------


def test_logged_in_client_can_get_roosters(logged_in_client):
    # Quick check that the login fixture really worked. If this fails, all
    # tests below that need a login can't be trusted.
    r = logged_in_client.get("/roosters")
    assert r.status_code == 200


def test_api_settings_returns_json_when_authed(logged_in_client):
    r = logged_in_client.get("/api/settings")
    assert r.status_code == 200
    body = r.get_json()
    # The expected keys: the same ones health_check.py checks. If one
    # disappears, those checks break, and this test notices it first.
    for key in (
        "volume_percent",
        "max_file_size_mb",
        "poll_interval_sec",
        "allowed_extensions",
    ):
        assert key in body, f"missing key in /api/settings response: {key}"


# ---------------------------------------------------------------------------
# CSRF protection on POST
# ---------------------------------------------------------------------------


def test_post_without_csrf_returns_400(logged_in_client):
    # csrf_protect runs before_request and rejects POSTs whose token
    # is missing or wrong. /api/settings is a convenient target: it's
    # POST, it's authed, and we don't need to construct a valid body
    # because the CSRF check fires before the handler runs.
    r = logged_in_client.post("/api/settings", json={})
    assert r.status_code == 400


def test_post_with_wrong_csrf_returns_400(logged_in_client):
    r = logged_in_client.post(
        "/api/settings",
        data={"_csrf": "not-the-right-token"},
    )
    assert r.status_code == 400


def test_post_with_correct_csrf_passes_csrf_check(logged_in_client, csrf_token):
    # The CSRF check itself returns 400 on failure; on success, the
    # request reaches the handler. /api/settings POST validates the
    # JSON body and returns 400 if it's missing/invalid — but with a
    # *different* meaning. To keep this test purely about CSRF, send
    # a syntactically valid (if empty) settings update via header.
    # The expected outcome is "anything except 400 csrf" — so as long
    # as the response body doesn't say 'CSRF', we're past the gate.
    r = logged_in_client.post(
        "/api/settings",
        json={},
        headers={"X-CSRF-Token": csrf_token},
    )
    body_text = r.get_data(as_text=True)
    assert "CSRF" not in body_text, (
        f"Request with valid token got rejected as CSRF: {r.status_code} {body_text!r}"
    )


def test_csrf_check_skipped_for_basic_auth_api(client):
    # /api/effectief-rooster is the address for the daemon: Basic Auth from
    # this machine, no browser session, so CSRF doesn't apply. The route only
    # accepts GET, and the CSRF check only looks at POST requests, so no
    # exception is needed. What we check is that the answer is not the general
    # CSRF error 400.
    r = client.get("/api/effectief-rooster")
    body = r.get_data(as_text=True)
    assert "CSRF" not in body
