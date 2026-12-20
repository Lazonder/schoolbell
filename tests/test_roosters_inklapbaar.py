"""Tests for the fold-out rooster cards on the Roosters page.

Every rooster is a <details> card that starts closed, so a long list
of roosters takes little space. The summary line shows the name, the
number of moments and the first and last bell time.

A rooster opens on its own:
- when one of its moments is being edited (?edit_r=...), and
- after a change, because the save handlers send you back with
  ?open=<rooster>.
"""

import json
import os
import re
from urllib.parse import parse_qs, urlparse

import webinterface as wi


def _seed():
    """Write three roosters: one with three moments, one with one moment, and an
    empty one.
    """
    # add/edit-moment check that `bestand` really exists in AUDIO_DIR.
    with open(os.path.join(wi.AUDIO_DIR, "country.mp3"), "wb") as f:
        f.write(b"ID3")
    with open(wi.ROOSTERS_PATH, "w") as f:
        json.dump({
            "School": [
                {"tijd": "08:30", "naam": "Ochtend", "bestand": "country.mp3"},
                {"tijd": "15:45", "naam": "Einde", "bestand": "country.mp3"},
                {"tijd": "10:00", "naam": "Pauze", "bestand": "country.mp3"},
            ],
            "Kort": [
                {"tijd": "09:00", "naam": "Start", "bestand": "country.mp3"},
            ],
            "Leeg": [],
        }, f)


def _details_tags(body: str) -> list[str]:
    """All opening <details ...> tags of rooster cards, in page order."""
    return re.findall(r'<details class="sb-rooster"[^>]*>', body)


def _open_param(location: str) -> list[str]:
    """The value(s) of ?open=... in a redirect address (empty if none)."""
    return parse_qs(urlparse(location).query).get("open", [])


def _header_texts(body: str) -> dict[str, str]:
    """For each rooster: the short text in its header line.

    For example {"School": "3 momenten · 08:30–15:45"}. The tests only
    look at the numbers and times in it, not at words like "momenten",
    because those words change with the language (see CONTRIBUTING.md).
    """
    pairs = re.findall(
        r'<h2 class="sb-card__title sb-rooster__title">(.*?)</h2>\s*'
        r'<span class="sb-help sb-rooster__meta">(.*?)</span>',
        body,
        re.S,
    )
    return {naam: " ".join(tekst.split()) for naam, tekst in pairs}


def test_all_roosters_closed_by_default(logged_in_client):
    _seed()
    body = logged_in_client.get("/roosters").get_data(as_text=True)
    tags = _details_tags(body)
    assert len(tags) == 3
    assert all(" open" not in t for t in tags), tags


def test_summary_shows_count_and_time_range(logged_in_client):
    _seed()
    koppen = _header_texts(logged_in_client.get("/roosters").get_data(as_text=True))
    # "School" has 3 moments, saved out of order on purpose: the range
    # must still run from the earliest to the latest time.
    assert re.match(r"3\D", koppen["School"])
    assert koppen["School"].endswith("08:30–15:45")
    # One moment: just that one time, no range.
    assert re.match(r"1\D", koppen["Kort"])
    assert koppen["Kort"].endswith("09:00")
    assert "–" not in koppen["Kort"]
    # No moments: no number and no time.
    assert koppen["Leeg"]
    assert not re.search(r"\d", koppen["Leeg"])


def test_open_param_opens_only_that_rooster(logged_in_client):
    _seed()
    body = logged_in_client.get("/roosters?open=Kort").get_data(as_text=True)
    # The roosters are shown in alphabetical order: Kort, Leeg, School.
    assert [(" open" in t) for t in _details_tags(body)] == [True, False, False]


def test_unknown_open_param_opens_nothing(logged_in_client):
    _seed()
    body = logged_in_client.get("/roosters?open=Bestaatniet").get_data(as_text=True)
    assert all(" open" not in t for t in _details_tags(body))


def test_edit_mode_opens_that_rooster(logged_in_client):
    _seed()
    body = logged_in_client.get("/roosters?edit_r=School&edit_i=0").get_data(as_text=True)
    assert [(" open" in t) for t in _details_tags(body)] == [False, False, True]
    assert 'id="edit"' in body
    # "Annuleren" in the edit row goes back with this rooster still open.
    assert "/roosters?open=School" in body


def test_add_moment_returns_with_rooster_open(logged_in_client, csrf_token):
    _seed()
    r = logged_in_client.post("/roosters/School/add-moment", data={
        "_csrf": csrf_token,
        "tijd": "12:00",
        "naam": "Lunch",
        "bestand": "country.mp3",
    }, follow_redirects=False)
    assert r.status_code in (302, 303)
    assert _open_param(r.headers["Location"]) == ["School"]


def test_add_moment_error_also_returns_with_rooster_open(logged_in_client, csrf_token):
    _seed()
    r = logged_in_client.post("/roosters/School/add-moment", data={
        "_csrf": csrf_token,
        "tijd": "geen-tijd",
        "naam": "Lunch",
        "bestand": "country.mp3",
    }, follow_redirects=False)
    assert r.status_code in (302, 303)
    assert _open_param(r.headers["Location"]) == ["School"]


def test_edit_moment_returns_with_rooster_open(logged_in_client, csrf_token):
    _seed()
    r = logged_in_client.post("/roosters/Kort/edit-moment/0", data={
        "_csrf": csrf_token,
        "oud_tijd": "09:00",
        "oud_naam": "Start",
        "tijd": "09:05",
        "naam": "Start",
        "bestand": "country.mp3",
    }, follow_redirects=False)
    assert r.status_code in (302, 303)
    assert _open_param(r.headers["Location"]) == ["Kort"]


def test_delete_moment_returns_with_rooster_open(logged_in_client, csrf_token):
    _seed()
    r = logged_in_client.post("/roosters/Kort/delete-moment/0", data={
        "_csrf": csrf_token,
        "oud_tijd": "09:00",
        "oud_naam": "Start",
    }, follow_redirects=False)
    assert r.status_code in (302, 303)
    assert _open_param(r.headers["Location"]) == ["Kort"]


def test_new_rooster_opens_right_away(logged_in_client, csrf_token):
    _seed()
    r = logged_in_client.post("/roosters/add", data={
        "_csrf": csrf_token,
        "naam": "Toetsweek",
    }, follow_redirects=False)
    assert r.status_code in (302, 303)
    assert _open_param(r.headers["Location"]) == ["Toetsweek"]


def test_unknown_rooster_opens_nothing(logged_in_client, csrf_token):
    _seed()
    r = logged_in_client.post("/roosters/Nope/delete-moment/0", data={
        "_csrf": csrf_token,
    }, follow_redirects=False)
    assert r.status_code in (302, 303)
    assert _open_param(r.headers["Location"]) == []
