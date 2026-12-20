"""Plain helpers for the tests.

They are in their own file, outside conftest.py, so test files can simply write
`from tests._helpers import ...`. pytest loads conftest.py by itself, but you
can't import from it like from a normal file.
"""

import re

# Known password of the test admin (the plain text). The matching hash is made
# in conftest.py and put in SCHOOLBELL_WEB_PWHASH.
TEST_PASSWORD = "test-pass-1234"


_CSRF_META_RE = re.compile(r'name=["\']csrf-token["\'][^>]*content=["\']([^"\']+)')
_CSRF_FORM_RE = re.compile(r'name=["\']_csrf["\'][^>]*value=["\']([^"\']+)')


def csrf_from_html(html: str) -> str:
    """Get the CSRF token from a page.

    First tries the <meta> tag (on every page that needs a login, via
    base.html), then the hidden <input> in the login form. If neither is found
    it raises an error, so a test fails clearly instead of quietly sending an
    empty token.
    """
    m = _CSRF_META_RE.search(html) or _CSRF_FORM_RE.search(html)
    if not m:
        raise AssertionError("No CSRF token found in HTML")
    return m.group(1)
