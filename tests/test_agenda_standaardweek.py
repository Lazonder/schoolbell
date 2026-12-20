"""Tests: the agenda must follow the standaardweek.

The bug these tests guard against: the agenda page showed the
standaardweek rooster as the *chosen* option for every day without a
deviation. Saving the page then stored that rooster for every day on
the screen (about 260 dates). After that, changing the standaardweek
no longer reached those dates: they were "frozen".

What we test:
- the helper functions in core/dates.py (repeats_standaardweek,
  keep_only_deviations, follow_standaardweek_change)
- GET /agenda: days without a deviation have the 'standaardweek'
  option chosen, and real deviations are marked
- saving the agenda without changes stores nothing, so a later change
  of the standaardweek reaches every day
- saving the agenda removes frozen copies from older versions
- saving the standaardweek makes frozen copies of the old rooster
  follow the new one, while real deviations stay
- POST /agenda/afwijkingen-wissen removes all deviations but keeps
  the 'Bel uit' weeks

Following CONTRIBUTING.md, the tests check data files, URLs and the
event log, not the literal text on the page. That text changes when
someone edits a translation.
"""

import json
import re
from datetime import date, timedelta

import webinterface as wi
from core.dates import (
    effective_rooster_for_date,
    follow_standaardweek_change,
    keep_only_deviations,
    repeats_standaardweek,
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

WISSEN_URL = "/agenda/afwijkingen-wissen"


def _next(weekday: int, weeks_ahead: int = 0) -> date:
    """First date after today on the given weekday (0 = Monday).

    Tests use future dates, because the app removes dates in the past.
    """
    d = date.today() + timedelta(days=1)
    while d.weekday() != weekday:
        d += timedelta(days=1)
    return d + timedelta(weeks=weeks_ahead)


def _seed(standaardweek=None, dagplanning=None, weken_uit=None):
    """Write the data files a test starts from."""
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
    """Read a JSON file and return its contents."""
    with open(path) as f:
        return json.load(f)


def _last_ui_event(action: str) -> dict:
    """The data of the newest 'ui' event with this action in events.jsonl."""
    found = None
    with open(wi.EVENTS_LOG_PATH, encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line)
            if rec.get("type") == "ui" and rec["data"].get("action") == action:
                found = rec["data"]
    assert found is not None, f"no ui event with action {action!r}"
    return found


_SELECT_RE = re.compile(
    r'<select name="day\[(\d{4}-\d{2}-\d{2})\]"(.*?)>(.*?)</select>', re.DOTALL
)
_SELECTED_RE = re.compile(r'<option value="([^"]*)" selected>\s*(.*?)\s*</option>', re.DOTALL)


def _rendered_choices(html: str) -> dict:
    """Read the agenda page like a browser would.

    Returns {date: (chosen value, text of the chosen option)} for every
    day dropdown. Dropdowns that are switched off ('disabled') are
    skipped, because a browser does not send them when you save.
    """
    out = {}
    for iso, attrs, body in _SELECT_RE.findall(html):
        if "disabled" in attrs:
            continue
        m = _SELECTED_RE.search(body)
        assert m, f"no chosen option for {iso}"
        out[iso] = (m.group(1), m.group(2))
    return out


def _post_standaardweek(client, csrf, week):
    """Save the standaardweek via the web page; ``week`` maps weekday keys to
    rooster names.
    """
    form = {"_csrf": csrf}
    form.update({f"rooster_{k}": v for k, v in week.items()})
    return client.post("/standaardweek", data=form)


# ---------------------------------------------------------------------------
# Helper functions (no web server needed)
# ---------------------------------------------------------------------------


def test_repeats_standaardweek_cases():
    di = _next(1)  # Tuesday: standaardweek plays dinsdagrooster
    za = _next(5)  # Saturday: standaardweek has no bell
    assert repeats_standaardweek(di, "dinsdagrooster", STD)
    assert not repeats_standaardweek(di, "normaal", STD)
    assert repeats_standaardweek(di, "", STD)          # old way of writing 'no deviation'
    assert not repeats_standaardweek(di, None, STD)    # 'geen bel' on a school day
    assert repeats_standaardweek(za, None, STD)        # 'geen bel' on a day without bell


def test_keep_only_deviations_keeps_real_deviations_and_strange_keys():
    ma, di, wo = _next(0), _next(1), _next(2)
    dag = {
        ma.isoformat(): "normaal",           # copy of the standaardweek
        di.isoformat(): "normaal",           # real deviation
        wo.isoformat(): None,                # real deviation: no bell
        "not-a-date": "normaal",             # strange key: keep it, so people see it
    }
    assert keep_only_deviations(dag, STD) == {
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


def test_follow_change_removes_entries_equal_to_new_rooster_without_counting():
    di = _next(1)
    dag = {di.isoformat(): "normaal"}        # deviation that becomes the standaardweek
    new_std = dict(STD, Tue="normaal")
    new_dag, followed = follow_standaardweek_change(dag, STD, new_std)
    assert new_dag == {}
    assert followed == 0                     # the same rooster keeps playing on this date


def test_follow_change_without_change_keeps_deviations():
    di = _next(1)
    dag = {di.isoformat(): "studiedag"}
    assert follow_standaardweek_change(dag, STD, dict(STD)) == (dag, 0)


# ---------------------------------------------------------------------------
# Web pages
# ---------------------------------------------------------------------------


def test_agenda_chooses_standaardweek_for_days_without_deviation(logged_in_client):
    _seed()
    html = logged_in_client.get("/agenda").get_data(as_text=True)
    value, label = _rendered_choices(html)[_next(1).isoformat()]
    assert value == ""                       # the 'follow standaardweek' option
    assert "dinsdagrooster" in label         # and it names the rooster that plays
    assert "agenda-cell--afwijking" not in html
    assert WISSEN_URL not in html            # nothing to remove, so no button


def test_agenda_marks_real_deviations(logged_in_client):
    di = _next(1)
    _seed(dagplanning={di.isoformat(): "studiedag"})
    html = logged_in_client.get("/agenda").get_data(as_text=True)
    assert _rendered_choices(html)[di.isoformat()][0] == "studiedag"
    assert html.count("agenda-cell--afwijking") == 1
    assert WISSEN_URL in html


def test_saving_unchanged_agenda_does_not_freeze_standaardweek(logged_in_client, csrf_token):
    """The original bug: open the agenda, click 'Alles opslaan',
    then change the standaardweek. Every Tuesday must follow."""
    _seed()
    html = logged_in_client.get("/agenda").get_data(as_text=True)
    form = {"_csrf": csrf_token, "_action": "bulk_save"}
    form.update({f"day[{iso}]": value for iso, (value, _l) in _rendered_choices(html).items()})
    r = logged_in_client.post("/agenda", data=form)
    assert r.status_code in (302, 303)
    assert _read(wi.DAGPLANNING_PATH) == {}

    _post_standaardweek(logged_in_client, csrf_token, dict(STD, Tue="normaal"))

    dag = _read(wi.DAGPLANNING_PATH)
    std = _read(wi.STANDAARDWEEK_PATH)
    for weeks_ahead in range(10):
        di = _next(1, weeks_ahead)
        assert effective_rooster_for_date(di, dag, std)[0] == "normaal"


def test_saving_agenda_removes_frozen_copies(logged_in_client, csrf_token):
    ma, di, vr = _next(0), _next(1), _next(4)
    _seed(dagplanning={
        ma.isoformat(): "normaal",            # frozen copy
        di.isoformat(): "dinsdagrooster",     # frozen copy
        vr.isoformat(): None,                 # real deviation: Friday without a bell
    })
    r = logged_in_client.post("/agenda", data={"_csrf": csrf_token, "_action": "bulk_save"})
    assert r.status_code in (302, 303)
    assert _read(wi.DAGPLANNING_PATH) == {vr.isoformat(): None}


def test_standaardweek_change_makes_frozen_agenda_follow(logged_in_client, csrf_token):
    di1, di2, wo = _next(1), _next(1, 1), _next(2)
    _seed(dagplanning={
        di1.isoformat(): "dinsdagrooster",    # frozen copy of the old Tuesday
        di2.isoformat(): "dinsdagrooster",    # frozen copy of the old Tuesday
        wo.isoformat(): "studiedag",          # real deviation
    })
    r = _post_standaardweek(logged_in_client, csrf_token, dict(STD, Tue="normaal"))
    assert r.status_code in (302, 303)
    assert _read(wi.DAGPLANNING_PATH) == {wo.isoformat(): "studiedag"}
    assert _read(wi.STANDAARDWEEK_PATH)["Tue"] == "normaal"
    assert _last_ui_event("save_standaardweek")["agenda_gevolgd"] == 2


def test_standaardweek_save_without_change_keeps_deviations(logged_in_client, csrf_token):
    wo = _next(2)
    _seed(dagplanning={wo.isoformat(): "studiedag"})
    _post_standaardweek(logged_in_client, csrf_token, STD)
    assert _read(wi.DAGPLANNING_PATH) == {wo.isoformat(): "studiedag"}
    assert _last_ui_event("save_standaardweek")["agenda_gevolgd"] == 0


def test_afwijkingen_wissen_removes_deviations_and_keeps_weeks_off(logged_in_client, csrf_token):
    di, wo = _next(1), _next(2)
    week_key = "2099-W01"
    _seed(
        dagplanning={di.isoformat(): "studiedag", wo.isoformat(): None},
        weken_uit={week_key: True},
    )
    r = logged_in_client.post(WISSEN_URL, data={"_csrf": csrf_token})
    assert r.status_code in (302, 303)
    assert r.headers["Location"].endswith("/agenda")
    assert _read(wi.DAGPLANNING_PATH) == {}
    assert _read(wi.WEEKDISABLE_PATH) == {week_key: True}
    assert _last_ui_event("agenda_afwijkingen_wissen")["aantal"] == 2


def test_afwijkingen_wissen_needs_csrf_token(logged_in_client):
    """Without the CSRF token (Cross-Site Request Forgery protection)
    the request is refused and nothing is removed."""
    _seed(dagplanning={_next(1).isoformat(): "studiedag"})
    r = logged_in_client.post(WISSEN_URL, data={})
    assert r.status_code == 400
    assert _read(wi.DAGPLANNING_PATH) != {}
