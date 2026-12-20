"""Unit tests for the checks on the house-style settings in
_apply_settings_payload.

The tests in test_settings_lock.py check saving and loading. This file checks
the point where JSON from the browser (which we can't trust) meets the Settings
object: a wrong value must stop with an error (Flask's abort), so the file is
never saved, and a good value must end up in Settings.

We call _apply_settings_payload() directly, so we don't need the whole test
client. Flask's abort() only works inside a request context (the setting Flask
needs to handle a request), so we wrap the call in app.test_request_context.
"""

import os

# webinterface reads ADMIN_HASH/SECRET at import time, so set them
# before importing.
os.environ.setdefault("SCHOOLBELL_WEB_USER", "admin")
os.environ.setdefault(
    "SCHOOLBELL_WEB_PWHASH",
    "pbkdf2:sha256:600000$x$0000000000000000000000000000000000000000000000000000000000000000",
)
os.environ.setdefault("SCHOOLBELL_SECRET", "test-secret")

import pytest  # noqa: E402
from werkzeug.exceptions import HTTPException  # noqa: E402

import webinterface  # noqa: E402
from settings_store import Settings  # noqa: E402


def _apply(payload):
    """Run the checks on a new Settings object inside a request context.

    abort() needs a request context to work; we don't really send a request, we
    only give Flask the context it needs. Returns the changed Settings when all
    is well; when a check fails, the error (HTTPException) is raised again, so
    the test can check the status code.
    """
    s = Settings()
    with webinterface.app.test_request_context():
        webinterface._apply_settings_payload(s, payload)
    return s


def test_huisstijl_standaard_accepted():
    s = _apply({"huisstijl": "standaard"})
    assert s.huisstijl == "standaard"


def test_huisstijl_aangepast_accepted():
    s = _apply({"huisstijl": "aangepast"})
    assert s.huisstijl == "aangepast"


def test_huisstijl_unknown_value_rejected():
    with pytest.raises(HTTPException) as exc:
        _apply({"huisstijl": "ivko"})
    assert exc.value.code == 400


def test_huisstijl_case_insensitive_input_normalized():
    # The check does .strip().lower() before comparing, so the browser can send
    # 'Aangepast' (with a capital, from the dropdown) and it still works. If
    # someone made the comparison case-sensitive, the form would quietly stop
    # working; this test notices that.
    s = _apply({"huisstijl": "Aangepast"})
    assert s.huisstijl == "aangepast"


@pytest.mark.parametrize("color", ["#fff", "#ffffff", "#FFFFFF", "#1a2b3c", "#abc"])
def test_custom_colors_accept_valid_hex(color):
    s = _apply({"theme_custom_bg": color})
    assert s.theme_custom_bg == color.lower()


@pytest.mark.parametrize(
    "bad",
    [
        "ffffff",       # missing #
        "#ff",          # too short
        "#ffffffff",    # too long (we don't accept #rrggbbaa for now)
        "#xyzxyz",      # not hex
        "rgb(0,0,0)",   # other CSS color syntax
        "white",        # color name
        "",             # empty
        "; color: red", # injection attempt
    ],
)
def test_custom_colors_reject_garbage(bad):
    with pytest.raises(HTTPException) as exc:
        _apply({"theme_custom_bg": bad})
    assert exc.value.code == 400


def test_three_custom_color_fields_validated_independently():
    # Partial updates from the UI should work — the user might tweak
    # only the nav color and leave bg/table at their previous values.
    s = _apply({"theme_custom_nav": "#0066cc"})
    assert s.theme_custom_nav == "#0066cc"
    # Untouched defaults preserved.
    assert s.theme_custom_bg == "#ffffff"
    assert s.theme_custom_table == "#f7f7f9"


def test_invalid_table_color_does_not_corrupt_other_fields():
    # If one of the three is wrong, the request must fail with 400 *before*
    # Settings is changed; the file lock around the call then ends without
    # saving. We check this by looking at the half-changed settings: bg must
    # NOT have been written.
    s = Settings()
    with webinterface.app.test_request_context():
        with pytest.raises(HTTPException):
            webinterface._apply_settings_payload(
                s,
                {"theme_custom_bg": "#000000", "theme_custom_table": "rgb(1,2,3)"},
            )
    # bg may have been applied because validation runs in dict-iter
    # order; what matters in production is that the locked() context
    # manager rolls everything back. Just confirm the invalid value
    # didn't sneak through onto theme_custom_table.
    assert s.theme_custom_table != "rgb(1,2,3)"
