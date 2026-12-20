"""Tests: an old page can't change or delete the wrong moment.

Edit and delete find a moment by its position in the list. If someone
added a moment in the meantime (or the user works in an old browser
tab), that position can point to a different moment. The page now
also sends the time and name of the row ('oud_tijd', 'oud_naam'), and
the server refuses when they don't match.
"""

import json
import os

import webinterface as wi


def _seed(moments):
    """Write a rooster 'School' with the given (time, name) moments."""
    with open(os.path.join(wi.AUDIO_DIR, "bel.mp3"), "wb") as f:
        f.write(b"ID3")
    with open(wi.ROOSTERS_PATH, "w") as f:
        json.dump({"School": [
            {"tijd": t, "naam": n, "bestand": "bel.mp3"} for t, n in moments
        ]}, f)


def _moments():
    """The (time, name) pairs of the moments that are stored now."""
    with open(wi.ROOSTERS_PATH) as f:
        return [(m["tijd"], m["naam"]) for m in json.load(f)["School"]]


def test_page_sends_time_and_name_of_each_row(logged_in_client):
    _seed([("08:30", "Start"), ("10:00", "Pauze")])
    html = logged_in_client.get("/roosters").get_data(as_text=True)
    assert 'name="oud_tijd" value="10:00"' in html
    assert 'name="oud_naam" value="Pauze"' in html
    html = logged_in_client.get("/roosters?edit_r=School&edit_i=1").get_data(as_text=True)
    assert 'name="oud_tijd" value="10:00"' in html


def test_delete_with_matching_row_deletes(logged_in_client, csrf_token):
    _seed([("08:30", "Start"), ("10:00", "Pauze")])
    logged_in_client.post("/roosters/School/delete-moment/1", data={
        "_csrf": csrf_token, "oud_tijd": "10:00", "oud_naam": "Pauze"})
    assert _moments() == [("08:30", "Start")]


def test_delete_from_old_page_is_refused(logged_in_client, csrf_token):
    # The user saw [Start, Pauze] and clicks ✕ on Pauze (position 1).
    # Meanwhile a colleague added 09:00 'Wissel', now at position 1.
    _seed([("08:30", "Start"), ("09:00", "Wissel"), ("10:00", "Pauze")])
    logged_in_client.post("/roosters/School/delete-moment/1", data={
        "_csrf": csrf_token, "oud_tijd": "10:00", "oud_naam": "Pauze"})
    assert _moments() == [("08:30", "Start"), ("09:00", "Wissel"), ("10:00", "Pauze")]


def test_edit_from_old_page_is_refused(logged_in_client, csrf_token):
    _seed([("08:30", "Start"), ("09:00", "Wissel"), ("10:00", "Pauze")])
    logged_in_client.post("/roosters/School/edit-moment/1", data={
        "_csrf": csrf_token, "oud_tijd": "10:00", "oud_naam": "Pauze",
        "tijd": "10:15", "naam": "Pauze", "bestand": "bel.mp3"})
    assert _moments() == [("08:30", "Start"), ("09:00", "Wissel"), ("10:00", "Pauze")]


def test_edit_with_matching_row_saves(logged_in_client, csrf_token):
    _seed([("08:30", "Start"), ("10:00", "Pauze")])
    logged_in_client.post("/roosters/School/edit-moment/1", data={
        "_csrf": csrf_token, "oud_tijd": "10:00", "oud_naam": "Pauze",
        "tijd": "10:15", "naam": "Pauze", "bestand": "bel.mp3"})
    assert _moments() == [("08:30", "Start"), ("10:15", "Pauze")]
