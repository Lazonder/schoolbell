#!/usr/bin/env python3
"""Health check: a small script that tests a running schoolbell from the outside.

It logs in, opens a few pages, calls the two APIs (web addresses meant for
programs, not for people) and, if you want, uploads and deletes a test sound.
It stops at the first problem with exit code 1.

Settings, via environment variables:

    SCHOOLBELL_BASE           address of the web app (default https://127.0.0.1,
                              which is nginx on this machine)
    SCHOOLBELL_WEB_USER       user name of an admin (default admin)
    SCHOOLBELL_WEB_PASS       that admin's password (required)
    SCHOOLBELL_HEALTH_UPLOAD  set to 1 to also test uploading a sound

Example:

    SCHOOLBELL_WEB_PASS=... python3 health_check.py
"""

import os, re, sys
import requests
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
from requests.auth import HTTPBasicAuth

# === Config ===
BASE_URL = os.getenv("SCHOOLBELL_BASE", "https://127.0.0.1")
VERIFY_TLS = False  # False for a self-made (self-signed) certificate; True for a real one
ADMIN_USER = os.getenv("SCHOOLBELL_WEB_USER", "admin")
ADMIN_PASS = os.getenv("SCHOOLBELL_WEB_PASS", None)  # plain password (the app only stores a hash)
DO_UPLOAD_TEST = os.getenv("SCHOOLBELL_HEALTH_UPLOAD", "0") == "1"  # 1 = also test uploading
TEST_FILENAME = "healthcheck_test_tone.mp3"  # the extension (.mp3) must be allowed in Voorkeuren
TEST_FILE_BYTES = b"ID3" + b"\x00" * 256  # tiny file that looks a bit like an mp3

sess = requests.Session()
sess.verify = VERIFY_TLS

def fail(msg):
    """Print a failure message and stop the script with an error exit code."""
    print(f"[FAIL] {msg}", file=sys.stderr)
    sys.exit(1)

def ok(msg):
    """Print a success message to standard output."""
    print(f"[ OK ] {msg}")

def get_csrf_from_meta(html: str) -> str:
    """Find the CSRF token in an HTML page and return it.

    CSRF stands for Cross-Site Request Forgery: another website secretly
    sending a form to our site. The token proves that a form came from our own
    page. It is in a ``<meta name="csrf-token">`` tag. Returns an empty string
    if the tag is not found.
    """
    m = re.search(r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
    return m.group(1) if m else ""

def login():
    """Log in to the app using the configured admin credentials.

    First fetches the login page to get a fresh CSRF token, then
    submits the login form. Calls ``fail()`` if either step goes wrong.
    """
    # 1) GET /login (read the page) to get a CSRF token
    r = sess.get(f"{BASE_URL}/login", timeout=10)
    if r.status_code != 200:
        fail(f"Login page unreachable: {r.status_code}")
    csrf = get_csrf_from_meta(r.text)
    if not csrf:
        fail("CSRF token not found on login page.")
    # 2) POST /login (send the login form)
    data = {
        "_csrf": csrf,
        "username": ADMIN_USER,
        "password": ADMIN_PASS or "",
    }
    r = sess.post(f"{BASE_URL}/login", data=data, timeout=10, allow_redirects=False)
    if r.status_code not in (302, 303):
        fail(f"Login failed: status {r.status_code}")
    ok("Login succeeded")

def check_page(path: str, must_contain: str | None = None):
    """Fetch a page and verify it returns a 200 OK response.

    If ``must_contain`` is given, also checks that the text appears
    somewhere in the response body. Calls ``fail()`` on any problem.
    """
    r = sess.get(f"{BASE_URL}{path}", timeout=10)
    if r.status_code != 200:
        fail(f"GET {path} → {r.status_code}")
    if must_contain and must_contain not in r.text:
        fail(f"GET {path} does not contain expected text: {must_contain}")
    ok(f"Page {path} loads")

def check_api_settings():
    """Check that /api/settings answers and has the expected keys."""
    r = sess.get(f"{BASE_URL}/api/settings", timeout=10)
    if r.status_code != 200:
        fail(f"/api/settings → {r.status_code}")
    data = r.json()
    # expected keys
    for k in ("volume_percent", "max_file_size_mb", "poll_interval_sec", "allowed_extensions"):
        if k not in data:
            fail(f"/api/settings missing key: {k}")
    ok("API /api/settings works")

def check_api_effectief_rooster():
    """Check that the schedule address for the daemon (/api/effectief-rooster)
    answers correctly.

    It uses HTTP Basic Auth (user name and password sent with every request)
    instead of a session cookie, because that is how the daemon calls it. 200
    (schedule found) and 204 (no schedule today) are both OK.
    """
    # Basic Auth — same admin credentials
    r = requests.get(
        f"{BASE_URL}/api/effectief-rooster?empty_204=1",
        auth=HTTPBasicAuth(ADMIN_USER, ADMIN_PASS or ""),
        timeout=10,
        verify=VERIFY_TLS,
    )
    if r.status_code not in (200, 204):
        fail(f"/api/effectief-rooster → {r.status_code}")
    ok("API /api/effectief-rooster works")

def get_csrf_from_page(path: str) -> str:
    """Load a page and extract its CSRF token. Calls ``fail()`` if not found."""
    r = sess.get(f"{BASE_URL}{path}", timeout=10)
    if r.status_code != 200:
        fail(f"Cannot fetch CSRF: GET {path} → {r.status_code}")
    csrf = get_csrf_from_meta(r.text)
    if not csrf:
        fail(f"CSRF meta token not found on {path}")
    return csrf

def upload_and_delete():
    """Test uploading and deleting a sound, from start to finish.

    Uploads a tiny fake MP3 file to /geluiden/upload and then deletes it again
    right away via /geluiden/delete, and checks that both work. Only runs when
    ``DO_UPLOAD_TEST`` is set to 1.
    """
    # Read the allowed extensions and the CSRF token from the page
    csrf = get_csrf_from_page("/geluiden")

    files = {
        "file": (TEST_FILENAME, TEST_FILE_BYTES, "audio/mpeg")
    }
    data = {
        "_csrf": csrf,
        "naam": os.path.splitext(TEST_FILENAME)[0],
    }
    r = sess.post(f"{BASE_URL}/geluiden/upload", data=data, files=files, timeout=10, allow_redirects=False)
    if r.status_code not in (302, 303):
        fail(f"Upload failed: status {r.status_code}")

    ok("Upload of test file succeeded")

    # Delete it again immediately
    csrf_del = get_csrf_from_page("/geluiden")
    r = sess.post(f"{BASE_URL}/geluiden/delete", data={"_csrf": csrf_del, "filename": TEST_FILENAME}, timeout=10, allow_redirects=False)
    if r.status_code not in (302, 303):
        fail(f"Delete of test file failed: status {r.status_code}")
    ok("Delete of test file succeeded")

def main():
    """Run all health checks in order and print the results.

    Checks the root redirect, logs in, visits a few pages, calls both
    APIs, and optionally tests upload + delete. Exits with code 1 if
    any check fails (via ``fail()``), or prints a success message when
    everything passes.
    """
    # Basic check: the start page must send a visitor who is not logged in to
    # the login page
    r = sess.get(f"{BASE_URL}/", timeout=10, allow_redirects=False)
    if r.status_code not in (301, 302, 303):
        fail(f"Expected root redirect to /login, got {r.status_code}")
    ok("Root redirect ok")

    login()

    # Pages
    check_page("/geluiden", "Geluiden")
    check_page("/roosters", "Roosters")
    check_page("/logs", "Logboek")

    # APIs
    check_api_settings()
    check_api_effectief_rooster()

    # Optionally test upload
    if DO_UPLOAD_TEST:
        upload_and_delete()

    print("\n✅ Health check passed.")

if __name__ == "__main__":
    try:
        main()
    except requests.exceptions.SSLError as e:
        fail(f"TLS/cert problem: {e}")
    except requests.exceptions.RequestException as e:
        fail(f"HTTP problem: {e}")
