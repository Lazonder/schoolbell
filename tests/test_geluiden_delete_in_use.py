"""Tests: a sound that a rooster still uses cannot be deleted.

A moment can use a sound in two ways: as the bell itself ('bestand')
and as the warning bell a few minutes earlier ('warn_bestand'). An
earlier version only checked the first, so a warning sound could be
deleted while still in use, and that warning bell stopped ringing.
"""

import json
import os

import webinterface as wi


def _seed():
    """Write three sound files, and a rooster that uses two of them (main bell and
    warning bell).
    """
    for naam in ("bel.mp3", "waarschuwing.mp3", "los.mp3"):
        with open(os.path.join(wi.AUDIO_DIR, naam), "wb") as f:
            f.write(b"ID3")
    with open(wi.ROOSTERS_PATH, "w") as f:
        json.dump({"normaal": [{
            "tijd": "08:30", "naam": "Start", "bestand": "bel.mp3",
            "warn_min": 2, "warn_bestand": "waarschuwing.mp3",
        }]}, f)


def _delete(client, csrf, naam):
    """Try to delete a sound file via the web page."""
    r = client.post("/geluiden/delete", data={"_csrf": csrf, "filename": naam})
    assert r.status_code in (302, 303)


def _exists(naam):
    """True when the sound file still exists."""
    return os.path.exists(os.path.join(wi.AUDIO_DIR, naam))


def test_sound_used_as_warning_bell_is_not_deleted(logged_in_client, csrf_token):
    _seed()
    _delete(logged_in_client, csrf_token, "waarschuwing.mp3")
    assert _exists("waarschuwing.mp3")


def test_sound_used_as_main_bell_is_not_deleted(logged_in_client, csrf_token):
    _seed()
    _delete(logged_in_client, csrf_token, "bel.mp3")
    assert _exists("bel.mp3")


def test_unused_sound_is_deleted(logged_in_client, csrf_token):
    _seed()
    _delete(logged_in_client, csrf_token, "los.mp3")
    assert not _exists("los.mp3")
