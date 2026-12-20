"""Tests for /healthz (the health check address).

The page leaves each separate check to other code (the folder checks use os.*
directly, the settings use Settings.load, and the daemon check uses
get_daemon_heartbeat). This file checks the *form of the answer* and the
*choice between 200 and 503*: every check name is always in the answer, the
status text matches the HTTP code, and one failed check turns the whole answer
into 503.
"""

import os

import pytest

import webinterface


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Flask test client with state dirs pointed at a tmp tree.

    /healthz writes a probe file and lists the audio dir, so we
    redirect both DATA_DIR and AUDIO_DIR away from the real install
    to avoid leaving probes in the user's data folder during a test.
    """
    monkeypatch.setattr(webinterface, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(webinterface, "AUDIO_DIR", str(tmp_path / "audio"))
    monkeypatch.setattr(
        webinterface,
        "DAEMON_HEARTBEAT_PATH",
        str(tmp_path / "data" / "daemon_heartbeat.json"),
    )
    os.makedirs(str(tmp_path / "data"))
    os.makedirs(str(tmp_path / "audio"))
    return webinterface.app.test_client()


def test_healthz_without_heartbeat_returns_503(client):
    # No heartbeat file -> daemon_alive=false -> overall degraded.
    # The other three checks should all be OK in this fixture.
    r = client.get("/healthz")
    assert r.status_code == 503
    body = r.get_json()
    assert body["status"] == "degraded"
    checks = body["checks"]
    assert checks["data_dir_writable"] is True
    assert checks["audio_dir_readable"] is True
    assert checks["settings_loadable"] is True
    assert checks["daemon_alive"] is False


def test_healthz_with_fresh_heartbeat_returns_200(client, tmp_path):
    from datetime import datetime, timezone
    import json
    hb = tmp_path / "data" / "daemon_heartbeat.json"
    hb.write_text(json.dumps({"last_poll_at": datetime.now(timezone.utc).isoformat()}))

    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.get_json()
    assert body["status"] == "ok"
    assert body["checks"]["daemon_alive"] is True


def test_healthz_does_not_require_login(client):
    # Monitoring tools don't log in with a session cookie. Make sure the
    # address works without a login. (Adding @ui_login_required to a page like
    # this would have broken outside uptime checks.)
    r = client.get("/healthz")
    # Any of 200/503 means the route ran. A 302 redirect to /login
    # would mean we accidentally locked it down.
    assert r.status_code in (200, 503), f"unexpected status {r.status_code}"


def test_healthz_reports_audio_dir_failure(client, tmp_path, monkeypatch):
    # Point AUDIO_DIR somewhere os.listdir will fail. The healthz
    # response should still come back 503 (rather than 500) and the
    # audio_dir check key should be present and false — a monitoring
    # tool can then alert on the specific failure.
    monkeypatch.setattr(webinterface, "AUDIO_DIR", str(tmp_path / "does-not-exist"))
    r = client.get("/healthz")
    assert r.status_code == 503
    body = r.get_json()
    assert body["checks"]["audio_dir_readable"] is False
    assert "audio_dir_error" in body["checks"]


def test_healthz_error_leaks_no_paths(client, tmp_path, monkeypatch):
    # /healthz works without a login, so a failed check must not show the raw
    # error text (which contains folder paths) to the caller. Only the *type*
    # of error may appear; the full message goes to the server log. This is the
    # fix for the CodeQL warning 'Information exposure through an exception'.
    monkeypatch.setattr(webinterface, "AUDIO_DIR", str(tmp_path / "does-not-exist"))
    r = client.get("/healthz")
    body = r.get_json()
    err = body["checks"]["audio_dir_error"]
    assert err == "FileNotFoundError"
    assert "/" not in err and str(tmp_path) not in err


def test_healthz_response_has_all_check_keys(client):
    # As documented: every named check is in the answer, so a monitoring tool
    # can warn about one specific check, also when the overall status is 'ok'.
    r = client.get("/healthz")
    body = r.get_json()
    for key in (
        "data_dir_writable",
        "audio_dir_readable",
        "settings_loadable",
        "daemon_alive",
        "daemon_last_poll_at",
        "daemon_age_seconds",
        "daemon_threshold_seconds",
    ):
        assert key in body["checks"], f"missing check key: {key}"
