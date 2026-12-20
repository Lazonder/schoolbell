"""Tests: a number field with text in it gives 400, not 500.

POST /api/settings used int() directly on the incoming values. Text
like "abc" then crashed with a 500 "server error". Now it is a 400
"bad request", and the settings file stays as it was.
"""

import json

import pytest

import settings_store
from settings_store import Settings


@pytest.fixture(autouse=True)
def temp_config(tmp_path, monkeypatch):
    """Use a temporary config.json, never the real one."""
    cfg = tmp_path / "config.json"
    monkeypatch.setattr(settings_store, "CONFIG_PATH", cfg)
    yield cfg


def _post(client, csrf, payload):
    """Send new settings as JSON to /api/settings, like the settings page does.
    """
    return client.post(
        "/api/settings",
        data=json.dumps(payload),
        content_type="application/json",
        headers={"X-CSRF-Token": csrf},
    )


@pytest.mark.parametrize("veld", ["volume_percent", "max_file_size_mb", "poll_interval_sec"])
@pytest.mark.parametrize("waarde", ["abc", None, [1, 2]])
def test_non_number_gives_400(logged_in_client, csrf_token, veld, waarde):
    voor = Settings.load()
    r = _post(logged_in_client, csrf_token, {veld: waarde})
    assert r.status_code == 400
    assert getattr(Settings.load(), veld) == getattr(voor, veld)


def test_number_as_text_still_works(logged_in_client, csrf_token):
    r = _post(logged_in_client, csrf_token, {"volume_percent": "55"})
    assert r.status_code == 200
    assert Settings.load().volume_percent == 55
