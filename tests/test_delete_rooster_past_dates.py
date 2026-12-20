"""Tests: deleting a rooster is only blocked by dates from today onwards.

Dates in the past stay in dagplanning.json until the next agenda save
removes them. An earlier version counted them as 'still in use', so a
rooster could not be deleted because of a day that was already over.
"""

import json
from datetime import date, timedelta

import webinterface as wi


def _seed(dagplanning):
    """Write two roosters, a standaardweek with 'normaal', and the given
    dagplanning.
    """
    with open(wi.ROOSTERS_PATH, "w") as f:
        json.dump({"normaal": [], "examen": []}, f)
    with open(wi.STANDAARDWEEK_PATH, "w") as f:
        json.dump({"Mon": "normaal", "Tue": "normaal", "Wed": "normaal",
                   "Thu": "normaal", "Fri": "normaal", "Sat": "", "Sun": ""}, f)
    with open(wi.DAGPLANNING_PATH, "w") as f:
        json.dump(dagplanning, f)


def _roosters():
    """The names of the roosters that are stored now."""
    with open(wi.ROOSTERS_PATH) as f:
        return set(json.load(f))


def _delete(client, csrf):
    """Try to delete the rooster 'examen' via the web page."""
    r = client.post("/roosters/examen/delete", data={"_csrf": csrf})
    assert r.status_code in (302, 303)


def test_only_past_use_does_not_block_delete(logged_in_client, csrf_token):
    gisteren = (date.today() - timedelta(days=1)).isoformat()
    _seed({gisteren: "examen"})
    _delete(logged_in_client, csrf_token)
    assert _roosters() == {"normaal"}


def test_future_use_still_blocks_delete(logged_in_client, csrf_token):
    morgen = (date.today() + timedelta(days=1)).isoformat()
    _seed({morgen: "examen"})
    _delete(logged_in_client, csrf_token)
    assert _roosters() == {"normaal", "examen"}


def test_use_today_still_blocks_delete(logged_in_client, csrf_token):
    _seed({date.today().isoformat(): "examen"})
    _delete(logged_in_client, csrf_token)
    assert _roosters() == {"normaal", "examen"}
