"""Shared fixtures for the tests: things that many tests need, set up in one
place.

Some words from pytest (the program that runs the tests) that you will see in
all test files:

- fixture: a function marked with @pytest.fixture that prepares something for a
  test, like a logged-in browser (``logged_in_client``). A test asks for it by
  using its name as a parameter. autouse=True means: every test gets it,
  without asking.
- monkeypatch: a fixture that temporarily replaces a value (for example a file
  path) during one test, and puts the old value back afterwards.
- tmp_path: a fixture that gives each test its own new, empty temporary folder.
- test client: a fake browser from Flask. It sends requests straight to the
  app, without a real network or server.

webinterface reads several environment variables and the BASE_DIR setting at
the moment it is imported. So everything the tests want to control (admin
login, session secret, data folder) must be set *before* the first `import
webinterface`. pytest loads conftest.py before any test file in this folder, so
this is the right place to do that.
"""

import os

import pytest
from werkzeug.security import generate_password_hash

from tests._helpers import TEST_PASSWORD, csrf_from_html

# ---------------------------------------------------------------------------
# Setup when this file loads
# ---------------------------------------------------------------------------

# TEST_PASSWORD lives in _helpers, so test files can import it too. The
# matching hash is made below, when this file loads, and put in
# SCHOOLBELL_WEB_PWHASH, so webinterface uses it. The real hash that install.sh
# made on a school machine never matches, which is exactly what we want during
# tests: the login a page sees comes entirely from this file.

os.environ.setdefault("SCHOOLBELL_WEB_USER", "admin")
# The password the daemon uses for Basic Auth. webinterface itself doesn't use
# it, but importing schoolbelldaemon (for example in test_daemon_*.py) stops
# with an error without it, so we set it for those test files.
os.environ.setdefault("SCHOOLBELL_WEB_PASS", "daemon-pass")
os.environ["SCHOOLBELL_WEB_PWHASH"] = generate_password_hash(TEST_PASSWORD)
os.environ.setdefault("SCHOOLBELL_SECRET", "test-secret-key-for-flask-session-only")
# The test client uses plain HTTP, so cookies marked Secure (HTTPS only) would
# never come back. Switch that off for the tests.
os.environ["SCHOOLBELL_SECURE_COOKIES"] = "0"

# Import only now that the environment is ready.
import webinterface  # noqa: E402

# The list of users. The tests point its USERS_PATH to the same temporary
# folder as webinterface.DATA_DIR, so creating the first user (before each
# request) never writes to the real data/users.json on the developer's
# computer.
from core import users as core_users  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_config(tmp_path, monkeypatch):
    """Give every test its own empty config.json in a temporary folder.

    Settings are stored in config.json (settings_store.CONFIG_PATH).
    Without this fixture that path pointed at the real config.json in
    the project folder, and some tests (for example the language tests
    and the CSRF test that POSTs /api/settings) overwrote it on every
    run. Test modules that set up their own temporary config still
    work: their fixture runs after this one and wins.
    """
    import settings_store
    monkeypatch.setattr(settings_store, "CONFIG_PATH", tmp_path / "config.json")


@pytest.fixture(autouse=True)
def _reset_login_rate_limiter():
    """Empty the memory of failed logins between tests.

    The limit on login attempts (in blueprints.auth) remembers failed attempts
    per IP address, in memory, for the whole program. Every test client sends
    from the same 127.0.0.1, so without this the failed logins of unrelated
    tests would add up and suddenly hit the limit. Tests that test the limit
    itself make their own failed attempts inside one test.
    """
    from blueprints import auth as auth_blueprint
    auth_blueprint._failed_logins.clear()
    yield
    auth_blueprint._failed_logins.clear()


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Test client that is not logged in, with its own empty data folders.

    Every test starts with empty data/ and audio/ folders, so tests can't
    influence each other and never touch the real files. Every path setting in
    webinterface that a page might write to is pointed to the temporary folder
    with monkeypatch, which puts the old value back after the test.
    """
    data_dir = tmp_path / "data"
    audio_dir = tmp_path / "audio"
    data_dir.mkdir()
    audio_dir.mkdir()

    monkeypatch.setattr(webinterface, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(webinterface, "AUDIO_DIR", str(audio_dir))
    monkeypatch.setattr(
        webinterface, "ROOSTERS_PATH", str(data_dir / "roosters.json")
    )
    monkeypatch.setattr(
        webinterface, "STANDAARDWEEK_PATH", str(data_dir / "standaardweek.json")
    )
    monkeypatch.setattr(
        webinterface, "DAGPLANNING_PATH", str(data_dir / "dagplanning.json")
    )
    monkeypatch.setattr(
        webinterface, "WEEKDISABLE_PATH", str(data_dir / "weken_uit.json")
    )
    monkeypatch.setattr(
        webinterface, "EVENTS_LOG_PATH", str(data_dir / "events.jsonl")
    )
    monkeypatch.setattr(
        webinterface, "VAKANTIES_PATH", str(data_dir / "vakanties.json")
    )
    monkeypatch.setattr(
        webinterface,
        "DAEMON_HEARTBEAT_PATH",
        str(data_dir / "daemon_heartbeat.json"),
    )
    monkeypatch.setattr(
        webinterface, "STOP_FLAG_PATH", str(data_dir / "stop_playback")
    )
    # core.users keeps its own path setting (it doesn't import webinterface on
    # purpose, to avoid two files importing each other; see the top of
    # core/users.py). Point it to the same temporary folder, so creating the
    # first user writes to data_dir/users.json instead of the real file on
    # disk.
    monkeypatch.setattr(
        core_users, "USERS_PATH", str(data_dir / "users.json")
    )

    return webinterface.app.test_client()


@pytest.fixture
def logged_in_client(client):
    """Test client that is already logged in.

    It really sends the /login form, so the session is the same as for a normal
    browser (cookie set, CSRF token made, session['user'] filled in). Tests
    that test the login itself should use the plain `client` fixture, so they
    can send the form themselves.
    """
    r = client.get("/login")
    csrf = csrf_from_html(r.get_data(as_text=True))
    r = client.post(
        "/login",
        data={"_csrf": csrf, "username": "admin", "password": TEST_PASSWORD},
        follow_redirects=False,
    )
    assert r.status_code in (302, 303), f"login fixture failed: {r.status_code}"
    return client


@pytest.fixture
def csrf_token(logged_in_client):
    """A CSRF token that belongs to the `logged_in_client` session.

    The token is the same for the whole session (not one per page), so any page
    that needs a login will do. We take it from /roosters, because that page
    also works when no data files exist yet. That keeps this fixture quick and
    independent.
    """
    r = logged_in_client.get("/roosters")
    return csrf_from_html(r.get_data(as_text=True))
