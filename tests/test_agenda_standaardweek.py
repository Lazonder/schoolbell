"""Agenda and standaardweek must stay in step.

The bug these tests pin down: the agenda page rendered the
standaardweek rooster as the *selected* option for every day without
an override. Saving the page then stored that rooster as an override
for every visible day (about 260 dates). Once frozen like that, a
later change of the standaardweek no longer reached those dates.

Covers:
- the pure helpers in core.dates (is_redundant_override,
  drop_redundant_overrides, follow_standaardweek_change)
- GET /agenda selects 'standaardweek' for days without a deviation
  and marks real deviations
- saving the agenda unchanged stores nothing, and a later
  standaardweek change reaches every day
- saving the agenda cleans up frozen copies from older versions
- saving the standaardweek lets frozen copies of the old rooster
  follow the new one, while real deviations stay
- POST /agenda/afwijkingen-wissen clears every override but keeps
  the 'Bel uit' weeks
"""

import json
import re
from datetime import date, timedelta

import webinterface as wi
from core.dates import (
    drop_redundant_overrides,
    effective_rooster_for_date,
    follow_standaardweek_change,
    is_redundant_override,
)


STD = {
    "Mon": "normaal",
    "Tue": "dinsdagrooster",
    "Wed": "normaal",
    "Thu": "normaal",
    "Fri": "normaal",
    "Sat": "",
    "Sun": "",
}


def _next(weekday: int, weeks_ahead: int = 0) -> date:
    """First date after today with the given weekday (0 = Monday)."""
    d = date.today() + timedelta(days=1)
    while d.weekday() != weekday:
        d += timedelta(days=1)
    return d + timedelta(weeks=weeks_ahead)


def _seed(standaardweek=None, dagplanning=None, weken_uit=None):
    moment = [{"tijd": "08:30", "naam": "Start", "bestand": "bel.mp3"}]
    with open(wi.ROOSTERS_PATH, "w") as f:
        json.dump({"normaal": moment, "dinsdagrooster": moment, "studiedag": moment}, f)
    with open(wi.STANDAARDWEEK_PATH, "w") as f:
        json.dump(standaardweek if standaardweek is not None else STD, f)
    with open(wi.DAGPLANNING_PATH, "w") as f:
        json.dump(dagplanning or {}, f)
    with open(wi.WEEKDISABLE_PATH, "w") as f:
        json.dump(weken_uit or {}, f)


def _read(path):
    with open(path) as f:
        return json.load(f)


_SELECT_RE = re.compile(
    r'<select name="day\[(\d{4}-\d{2}-\d{2})\]"(.*?)>(.*?)</select>', re.DOTALL
)
_SELECTED_RE = re.compile(r'<option value="([^"]*)" selected>\s*(.*?)\s*</option>', re.DOTALL)


def _rendered_choices(html: str) -> dict:
    """{iso_date: (selected_value, selected_label)} for every enabled day select."""
    out = {}
    for iso, attrs, body in _SELECT_RE.findall(html):
        if "disabled" in attrs:
            continue  # browsers don't submit disabled selects
        m = _SELECTED_RE.search(body)
        assert m, f"no selected option for {iso}"
        out[iso] = (m.group(1), m.group(2))
    return out


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_is_redundant_override_cases():
    di = _next(1)  # Tuesday, standaardweek: dinsdagrooster
    za = _next(5)  # Saturday, standaardweek: no bell
    assert is_redundant_override(di, "dinsdagrooster", STD)
    assert not is_redundant_override(di, "normaal", STD)
    assert is_redundant_override(di, "", STD)          # legacy 'no override'
    assert not is_redundant_override(di, None, STD)    # 'geen bel' on a school day
    assert is_redundant_override(za, None, STD)        # 'geen bel' on a day without bell


def test_drop_redundant_overrides_keeps_real_deviations_and_garbage():
    ma, di, wo = _next(0), _next(1), _next(2)
    dag = {
        ma.isoformat(): "normaal",           # copy of the standaardweek
        di.isoformat(): "normaal",           # real deviation
        wo.isoformat(): None,                # real deviation: silent day
        "not-a-date": "normaal",             # garbage is surfaced, not hidden
    }
    assert drop_redundant_overrides(dag, STD) == {
        di.isoformat(): "normaal",
        wo.isoformat(): None,
        "not-a-date": "normaal",
    }


def test_follow_change_lets_copies_of_old_rooster_follow():
    di1, di2, wo = _next(1), _next(1, 1), _next(2)
    dag = {
        di1.isoformat(): "dinsdagrooster",   # frozen copy of the old Tuesday
        di2.isoformat(): "studiedag",        # real deviation on a Tuesday
        wo.isoformat(): "dinsdagrooster",    # real deviation on a Wednesday
    }
    new_std = dict(STD, Tue="normaal")
    new_dag, followed = follow_standaardweek_change(dag, STD, new_std)
    assert followed == 1
    assert new_dag == {
        di2.isoformat(): "studiedag",
        wo.isoformat(): "dinsdagrooster",
    }
    assert effective_rooster_for_date(di1, new_dag, new_std) == ("normaal", "standaardweek")


def test_follow_change_drops_entries_equal_to_new_rooster_without_counting():
    di = _next(1)
    dag = {di.isoformat(): "normaal"}        # deviation that becomes the default
    new_std = dict(STD, Tue="normaal")
    new_dag, followed = follow_standaardweek_change(dag, STD, new_std)
    assert new_dag == {}
    assert followed == 0                     # nothing changes for this date


def test_follow_change_without_change_keeps_deviations():
    di = _next(1)
    dag = {di.isoformat(): "studiedag"}
    assert follow_standaardweek_change(dag, STD, dict(STD)) == (dag, 0)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def test_agenda_selects_standaardweek_for_days_without_deviation(logged_in_client):
    _seed()
    html = logged_in_client.get("/agenda").get_data(as_text=True)
    choices = _rendered_choices(html)
    di = _next(1).isoformat()
    value, label = choices[di]
    assert value == ""
    assert label == "dinsdagrooster (standaardweek)"
    assert "agenda-cell--afwijking" not in html
    assert "Alle afwijkingen wissen" not in html


def test_agenda_marks_real_deviations(logged_in_client):
    di = _next(1)
    _seed(dagplanning={di.isoformat(): "studiedag"})
    html = logged_in_client.get("/agenda").get_data(as_text=True)
    assert _rendered_choices(html)[di.isoformat()][0] == "studiedag"
    assert html.count("agenda-cell--afwijking") == 1
    assert "Alle afwijkingen wissen" in html


def test_saving_unchanged_agenda_does_not_freeze_standaardweek(logged_in_client, csrf_token):
    """Regression: open agenda, click 'Alles opslaan', change standaardweek."""
    _seed()
    html = logged_in_client.get("/agenda").get_data(as_text=True)
    form = {"_csrf": csrf_token, "_action": "bulk_save"}
    form.update({f"day[{iso}]": value for iso, (value, _l) in _rendered_choices(html).items()})
    r = logged_in_client.post("/agenda", data=form)
    assert r.status_code in (302, 303)
    assert _read(wi.DAGPLANNING_PATH) == {}

    form = {"_csrf": csrf_token}
    form.update({f"rooster_{k}": v for k, v in dict(STD, Tue="normaal").items()})
    logged_in_client.post("/standaardweek", data=form)

    dag = _read(wi.DAGPLANNING_PATH)
    std = _read(wi.STANDAARDWEEK_PATH)
    for weeks_ahead in range(10):
        di = _next(1, weeks_ahead)
        assert effective_rooster_for_date(di, dag, std)[0] == "normaal"


def test_saving_agenda_cleans_up_frozen_copies(logged_in_client, csrf_token):
    ma, di, vr = _next(0), _next(1), _next(4)
    _seed(dagplanning={
        ma.isoformat(): "normaal",            # frozen copy
        di.isoformat(): "dinsdagrooster",     # frozen copy
        vr.isoformat(): None,                 # real deviation: silent Friday
    })
    r = logged_in_client.post("/agenda", data={"_csrf": csrf_token, "_action": "bulk_save"})
    assert r.status_code in (302, 303)
    assert _read(wi.DAGPLANNING_PATH) == {vr.isoformat(): None}


def test_standaardweek_change_lets_frozen_agenda_follow(logged_in_client, csrf_token):
    di1, di2, wo = _next(1), _next(1, 1), _next(2)
    _seed(dagplanning={
        di1.isoformat(): "dinsdagrooster",    # frozen copy of the old Tuesday
        di2.isoformat(): "dinsdagrooster",    # frozen copy of the old Tuesday
        wo.isoformat(): "studiedag",          # real deviation
    })
    form = {"_csrf": csrf_token}
    form.update({f"rooster_{k}": v for k, v in dict(STD, Tue="normaal").items()})
    r = logged_in_client.post("/standaardweek", data=form, follow_redirects=True)
    body = r.get_data(as_text=True)
    assert "2 datum(s) in de agenda" in body
    assert _read(wi.DAGPLANNING_PATH) == {wo.isoformat(): "studiedag"}
    assert _read(wi.STANDAARDWEEK_PATH)["Tue"] == "normaal"


def test_standaardweek_save_without_change_keeps_dagplanning_file(logged_in_client, csrf_token):
    wo = _next(2)
    _seed(dagplanning={wo.isoformat(): "studiedag"})
    form = {"_csrf": csrf_token}
    form.update({f"rooster_{k}": v for k, v in STD.items()})
    r = logged_in_client.post("/standaardweek", data=form, follow_redirects=True)
    assert "volgen nu de nieuwe standaardweek" not in r.get_data(as_text=True)
    assert _read(wi.DAGPLANNING_PATH) == {wo.isoformat(): "studiedag"}


def test_afwijkingen_wissen_clears_overrides_and_keeps_weeks_off(logged_in_client, csrf_token):
    di, wo = _next(1), _next(2)
    week_key = "2099-W01"
    _seed(
        dagplanning={di.isoformat(): "studiedag", wo.isoformat(): None},
        weken_uit={week_key: True},
    )
    r = logged_in_client.post(
        "/agenda/afwijkingen-wissen", data={"_csrf": csrf_token}, follow_redirects=True
    )
    assert "2 afwijking(en) gewist" in r.get_data(as_text=True)
    assert _read(wi.DAGPLANNING_PATH) == {}
    assert _read(wi.WEEKDISABLE_PATH) == {week_key: True}


def test_afwijkingen_wissen_requires_csrf(logged_in_client):
    _seed(dagplanning={_next(1).isoformat(): "studiedag"})
    r = logged_in_client.post("/agenda/afwijkingen-wissen", data={})
    assert r.status_code == 400
    assert _read(wi.DAGPLANNING_PATH) != {}
