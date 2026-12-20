"""Tests: saving the agenda must not lose 'Bel uit' weeks.

The agenda page shows 52 weeks, each with a 'Bel uit' checkbox.
'Vakanties importeren' marks the holidays of about five school years,
so weken_uit.json also holds weeks far beyond those 52. An earlier
version rebuilt the whole file from the checkboxes on every save, so
all weeks after week 52 disappeared and the bell would ring during
those holidays.
"""

import json
from datetime import date, timedelta

import webinterface as wi
from core.dates import iso_week_key


def _week(weeks_ahead: int) -> str:
    """The week key (like '2026-W49') of the week ``weeks_ahead`` weeks from now.
    """
    return iso_week_key(date.today() + timedelta(weeks=weeks_ahead))


def _seed_weken_uit(data: dict):
    """Write ``data`` to weken_uit.json, as the starting situation of a test.
    """
    with open(wi.WEEKDISABLE_PATH, "w") as f:
        json.dump(data, f)


def _read_weken_uit() -> dict:
    """Read weken_uit.json back after the test did something."""
    with open(wi.WEEKDISABLE_PATH) as f:
        return json.load(f)


def _save_agenda(client, csrf, ticked_weeks):
    """Post the agenda form like a browser: only ticked boxes are sent."""
    form = {"_csrf": csrf, "_action": "bulk_save"}
    form.update({f"week_off[{wk}]": "1" for wk in ticked_weeks})
    r = client.post("/agenda", data=form)
    assert r.status_code in (302, 303)


def test_weeks_beyond_screen_are_kept(logged_in_client, csrf_token):
    near, far = _week(3), _week(80)
    _seed_weken_uit({near: True, far: True})
    _save_agenda(logged_in_client, csrf_token, ticked_weeks=[near])
    assert _read_weken_uit() == {near: True, far: True}


def test_unticking_a_week_on_screen_removes_it(logged_in_client, csrf_token):
    near, far = _week(3), _week(80)
    _seed_weken_uit({near: True, far: True})
    _save_agenda(logged_in_client, csrf_token, ticked_weeks=[])
    assert _read_weken_uit() == {far: True}


def test_ticking_a_week_adds_it(logged_in_client, csrf_token):
    near = _week(5)
    _seed_weken_uit({})
    _save_agenda(logged_in_client, csrf_token, ticked_weeks=[near])
    assert _read_weken_uit() == {near: True}


def test_weeks_in_the_past_are_removed(logged_in_client, csrf_token):
    past, far = _week(-3), _week(80)
    _seed_weken_uit({past: True, far: True})
    _save_agenda(logged_in_client, csrf_token, ticked_weeks=[])
    assert _read_weken_uit() == {far: True}
