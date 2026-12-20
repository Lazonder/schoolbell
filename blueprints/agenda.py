"""Blueprint (a group of related pages) for the Agenda page and the school
holidays.

On the agenda the admin can choose another rooster than the standaardweek for a
specific date ('today is a study day', 'this Friday no bell', etc.), and switch
off whole weeks for school holidays. Two extra addresses (POST only) fetch the
holiday data from rijksoverheid.nl and use it.

    GET/POST /agenda                    - show the page + save all changes
    POST     /agenda/afwijkingen-wissen - remove all deviations, so every
                                          date follows the standaardweek again
    POST     /agenda/import-vakanties   - turn vakanties.json into weeks
                                          in weken_uit
    POST     /agenda/refresh-vakanties  - fetch the holidays from
                                          rijksoverheid.nl

Important: ``_load_vakanties_file`` and the import and refresh functions do
heavy work: they load beautifulsoup4 (a library that reads web pages) and may
use the network. They import it inside the function, only when needed, so
showing the agenda itself stays fast.
"""

import os
from datetime import date, timedelta
from typing import Optional

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_babel import format_date, gettext as _

import webinterface as wi
from core.dates import (
    iso_week_key,
    iso_weeks_with_weekday_in_range,
    keep_only_deviations,
    prune_past_dates,
    repeats_standaardweek,
    weekday_key,
)
from core.rooster import (
    DAGPLANNING_SILENT_FORM_VALUE,
    default_dagplanning_obj,
    default_roosters_obj,
    default_standaardweek_obj,
    default_weken_uit_obj,
)
from settings_store import Settings


agenda_bp = Blueprint("agenda", __name__)


def _load_vakanties_file() -> tuple[Optional[dict], Optional[str]]:
    """Read data/vakanties.json and bring it into the current form (see
    migrate_legacy_format).

    Returns (data, error_msg). When the file is missing, it returns (None,
    None): the caller decides whether that is an error for them (import: yes;
    showing the status: no). When the file can't be read, it returns (None,
    error message). When all is well, it returns the data (all school years)
    and None.
    """
    if not os.path.exists(wi.VAKANTIES_PATH):
        return None, None
    try:
        import json
        with open(wi.VAKANTIES_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:
        # JSONDecodeError shows as 'JSONDecodeError: ...', which is clear
        # enough for a message to the admin. OSError covers problems with file
        # permissions and the disk in one go.
        if isinstance(e, json.JSONDecodeError):
            return None, f"vakantiebestand is geen geldige JSON: {e}"
        return None, f"vakantiebestand kon niet worden gelezen: {e}"

    # Import here, not at the top, so webinterface doesn't need beautifulsoup4
    # unless someone really uses the holiday functions.
    import vakanties_fetcher
    return vakanties_fetcher.migrate_legacy_format(raw), None


# -- Agenda (another rooster than the standaardweek on a specific date) --
@agenda_bp.route("/agenda", methods=["GET", "POST"])
@wi.tab_required("agenda")
def agenda():
    """Show the agenda page and save all changes at once.

    On GET: show the page with a calendar that shows, for each day, which
    rooster plays, and which weeks are switched off. On POST
    (action=bulk_save): save the admin's changes to the days and the 'Bel uit'
    checkboxes, and then show the page again.
    """
    wi.ensure_dirs()
    roosters = wi.load_json(wi.ROOSTERS_PATH, default_roosters_obj())
    dagplanning = wi.load_json(wi.DAGPLANNING_PATH, default_dagplanning_obj())
    standaardweek = wi.load_json(wi.STANDAARDWEEK_PATH, default_standaardweek_obj())
    weken_uit = wi.load_json(wi.WEEKDISABLE_PATH, default_weken_uit_obj())

    # Options of the dropdown list as (value, text) pairs. Three kinds:
    #     ""    -> follow the standaardweek (removes any earlier choice)
    #     !off  -> on purpose no bell (saved as null in dagplanning)
    #     <r>   -> play rooster <r> on this date
    # The text of the "" option is different for every weekday (for example
    # 'normaal (standaardweek)'), so the template makes it from day.std. The
    # empty text here is only a placeholder. The rooster name comes first,
    # because a narrow dropdown cuts off the end of the text.
    opties = (
        [("", ""),
         (DAGPLANNING_SILENT_FORM_VALUE, _("— geen bel —"))]
        + [(r, r) for r in roosters.keys()]
    )

    # --- POST: save ---
    if request.method == "POST" and request.form.get("_action") == "bulk_save":
        # Two files are written here: dagplanning.json and weken_uit.json.
        # We acquire both locks. The order (dagplanning first, weken_uit
        # second) is fixed across all writers, so there's no risk of
        # deadlock between concurrent requests. (A deadlock is when two
        # requests each wait for a lock the other one holds, forever.)
        # Saving the standaardweek (blueprints/roosters.py) also writes
        # two files and also locks dagplanning first. Any new code that
        # writes more than one file must use the same order: alphabetical
        # by file name.
        with wi.locked_json(wi.DAGPLANNING_PATH, default_dagplanning_obj()) as (dag_state, save_dag), \
             wi.locked_json(wi.WEEKDISABLE_PATH, default_weken_uit_obj()) as (wk_state, save_wk):

            updated_dagplanning = dag_state.copy()
            for key in request.form.keys():
                if key.startswith("day[") and key.endswith("]"):
                    datum = key[4:-1]
                    waarde = (request.form.get(key) or "").strip()
                    if waarde == "":
                        # 'follow the standaardweek': remove any earlier choice
                        # for this date
                        updated_dagplanning.pop(datum, None)
                    elif waarde == DAGPLANNING_SILENT_FORM_VALUE:
                        # On purpose no bell: store as JSON null.
                        # api_effectief_rooster handles null correctly (it
                        # returns an empty list of moments, so the daemon stays
                        # silent).
                        updated_dagplanning[datum] = None
                    elif waarde in roosters:
                        updated_dagplanning[datum] = waarde
                    else:
                        flash(_("Ongeldig rooster voor %(datum)s: '%(waarde)s' bestaat niet. Overgeslagen.", datum=datum, waarde=waarde))

            # Update weeks off.
            # Only the 52 weeks on the screen have a checkbox, so only
            # those weeks can change here. Weeks further ahead are kept
            # as they are: 'Vakanties importeren' marks the holidays of
            # about five school years, and an earlier version of this
            # code threw away everything after week 52 on every save.
            # Weeks that are already over are removed; nobody needs them.
            # Week keys look like "2026-W49", so comparing them as text
            # puts them in the right order (year first, then week).
            today = date.today()
            first_monday = today - timedelta(days=today.weekday())
            weeks_list = [first_monday + timedelta(weeks=i) for i in range(52)]
            this_week = iso_week_key(today)

            new_weken_uit = {
                wk_key: True
                for wk_key, uit in wk_state.items()
                if uit and wk_key >= this_week
            }
            for wk_start in weeks_list:
                wk_key = iso_week_key(wk_start)
                if f"week_off[{wk_key}]" in request.form:
                    new_weken_uit[wk_key] = True
                else:
                    # Checkbox on the screen is not ticked: the bell rings
                    # in this week again.
                    new_weken_uit.pop(wk_key, None)

            # Remove dagplanning entries from the past, so the file doesn't
            # keep growing. We do this when saving (and not with a separate
            # scheduled job), because saving is the natural moment to tidy up:
            # the user just made a change, so this is the least surprising
            # moment to throw away old data.
            updated_dagplanning = prune_past_dates(updated_dagplanning, today)

            # Only keep real deviations from the standaardweek. If a day's
            # dropdown shows the same rooster as the standaardweek, that
            # day is not an exception. Storing it anyway would "freeze"
            # today's standaardweek into the agenda: if someone changes
            # the standaardweek later, these dates would keep the old
            # rooster. This line also removes such frozen copies that
            # older versions of this page saved. (Those versions showed
            # the standaardweek rooster as the chosen option, so every
            # save stored it for every day on the screen.)
            updated_dagplanning = keep_only_deviations(updated_dagplanning, standaardweek)

            save_dag(updated_dagplanning)
            save_wk(new_weken_uit)

        # Write to the log + show a message
        dagen_keys = sorted(updated_dagplanning.keys())
        weken_keys = sorted(new_weken_uit.keys())
        wi.log_event("ui", {
            "action": "save_agenda",
            "dagen_count": len(dagen_keys),
            "dagen_first": dagen_keys[0] if dagen_keys else "",
            "dagen_last": dagen_keys[-1] if dagen_keys else "",
            "weken_uit_count": len(weken_keys),
        })
        flash(_("Agenda opgeslagen."))
        return redirect(url_for("agenda.agenda"))

    # --- GET: collect the data for the template ---
    today = date.today()
    first_monday = today - timedelta(days=today.weekday())
    weeks_list = [first_monday + timedelta(weeks=i) for i in range(52)]

    def selected_for_date(d: date) -> str:
        """Which option of the dropdown should be 'selected' for date d?

        Follows the three kinds of options:
        - on purpose no bell (None in dagplanning) -> "!off"
        - another rooster on this date -> the rooster name
        - nothing special -> "" ('<rooster> (standaardweek)')

        An entry that only repeats the standaardweek counts as 'nothing
        special' (see repeats_standaardweek). If we showed it as a chosen
        rooster, the next save would store it again. That was the bug that
        stopped the agenda from following a changed standaardweek.

        Note: this function looks it up itself (not via the shared helper),
        because it must tell 'on purpose no bell' and 'nothing special' apart,
        and the helper gives '' for both.
        """
        d_iso = d.isoformat()
        if d_iso in dagplanning:
            v = dagplanning[d_iso]
            if not repeats_standaardweek(d, v, standaardweek):
                return DAGPLANNING_SILENT_FORM_VALUE if v is None else v
        return ""

    weeks = []
    for wk_start in weeks_list:
        y, w, _w = wk_start.isocalendar()
        wk_key = f"{y}-W{w:02d}"
        off = bool(weken_uit.get(wk_key, False))
        days = [wk_start + timedelta(days=i) for i in range(5)]  # Ma..Vr
        # Date format that fits the language: Dutch shows '10-05-2026', English
        # '5/10/26', German '10.05.2026', French '10/05/2026', all from one
        # call. format='short' picks the short form of that language. The
        # language itself is chosen per request by Flask-Babel (Settings.taal
        # -> select_locale()).
        weeks.append({
            "key": wk_key,
            "off": off,
            "range": f"{format_date(days[0], format='short')} .. {format_date(days[-1], format='short')}",
            "days": [
                {
                    "iso": d.isoformat(),
                    "selected": selected_for_date(d),
                    # Rooster the standaardweek plays on this weekday
                    # ("" = no bell). Used for the label of the
                    # 'follow standaardweek' option.
                    "std": standaardweek.get(weekday_key(d), "") or "",
                } for d in days
            ]
        })

    # How many dates from today onwards are different from the
    # standaardweek. Shown next to the 'Alle afwijkingen wissen' button.
    # We count the whole file, not only the 52 weeks on the screen.
    aantal_afwijkingen = len(
        keep_only_deviations(prune_past_dates(dagplanning, today), standaardweek)
    )

    s = Settings.load()
    return render_template(
        "agenda.html",
        tab="agenda",
        csrf_token=wi.get_csrf_token(),
        weeks=weeks,
        opties=opties,
        aantal_afwijkingen=aantal_afwijkingen,
        vakanties_path_exists=os.path.exists(wi.VAKANTIES_PATH),
        vakantieregio=s.vakantieregio,
        vakanties_scrape_enabled=s.vakanties_scrape_enabled,
    )


@agenda_bp.route("/agenda/afwijkingen-wissen", methods=["POST"])
@wi.tab_required("agenda")
def afwijkingen_wissen():
    """Remove all deviations, so every date follows the standaardweek again.

    Useful when the agenda is full of old entries, for example copies
    of an old standaardweek that earlier versions of the agenda page
    saved. Weeks marked 'Bel uit' are stored in another file
    (weken_uit.json) and are not touched.
    """
    wi.ensure_dirs()
    standaardweek = wi.load_json(wi.STANDAARDWEEK_PATH, default_standaardweek_obj())
    with wi.locked_json(wi.DAGPLANNING_PATH, default_dagplanning_obj()) as (dag_state, save_dag):
        # Count the deviations the same way the page does, so the
        # message after the click shows the same number as the page
        # showed before the click.
        aantal = len(
            keep_only_deviations(prune_past_dates(dag_state, date.today()), standaardweek)
        )
        save_dag(default_dagplanning_obj())

    wi.log_event("ui", {"action": "agenda_afwijkingen_wissen", "aantal": aantal})
    flash(_("%(n)s afwijking(en) gewist. Alle dagen volgen weer de standaardweek.", n=aantal))
    return redirect(url_for("agenda.agenda"))


@agenda_bp.route("/agenda/import-vakanties", methods=["POST"])
@wi.tab_required("agenda")
def import_vakanties():
    """Mark all stored school holidays from data/vakanties.json as 'Bel uit' weeks
    in weken_uit.

    The holiday file is kept up to date by the daemon (or the 'Vakanties
    verversen' button) and holds 1 to 5 school years of holidays, each for the
    three regions. This function goes through ALL stored school years, takes
    the region chosen in Voorkeuren (Settings.vakantieregio), finds the weeks
    (ISO weeks: the week numbers used in the Netherlands) that each holiday
    {start, eind} falls in, and marks those weeks as 'off'.

    What is already there stays: the button only ADDS weeks to the 'off' list;
    it never switches a week back on. So it is safe to press more than once
    (the result stays the same), and safe to combine with 'Bel uit' checkboxes
    that were ticked by hand.
    """
    # Respect the main switch (see refresh_vakanties for why).
    if not Settings.load().vakanties_scrape_enabled:
        flash(_("Vakantie-scraping is uitgeschakeld in Voorkeuren."))
        return redirect(url_for("agenda.agenda"))
    wi.ensure_dirs()

    data, err = _load_vakanties_file()
    if err is not None:
        flash(_("Importeren mislukt: %(err)s", err=err))
        return redirect(url_for("agenda.agenda"))
    if data is None:
        flash(_(
            "Geen vakantiebestand gevonden (%(path)s). "
            "Klik 'Verversen van rijksoverheid.nl' om het op te halen.",
            path=wi.VAKANTIES_PATH,
        ))
        return redirect(url_for("agenda.agenda"))

    schooljaren = data.get("schooljaren", {})
    if not isinstance(schooljaren, dict) or not schooljaren:
        flash(_(
            "Vakantiebestand bevat geen 'schooljaren'. Klik "
            "'Verversen van rijksoverheid.nl' om opnieuw op te halen."
        ))
        return redirect(url_for("agenda.agenda"))

    settings = Settings.load()
    regio = settings.vakantieregio

    new_weeks: set[str] = set()
    skipped: list[str] = []
    schooljaren_processed: list[str] = []
    schooljaren_zonder_regio: list[str] = []

    for sj_key, sj_block in sorted(schooljaren.items()):
        if not isinstance(sj_block, dict):
            skipped.append(f"{sj_key}: schooljaar-blok is geen object")
            continue
        regios_block = sj_block.get("regios", {})
        if not isinstance(regios_block, dict) or regio not in regios_block:
            schooljaren_zonder_regio.append(sj_key)
            continue
        vakanties_lijst = regios_block[regio]
        if not isinstance(vakanties_lijst, list):
            skipped.append(f"{sj_key}/{regio}: regios-entry is geen lijst")
            continue

        schooljaren_processed.append(sj_key)
        for v in vakanties_lijst:
            if not isinstance(v, dict):
                skipped.append(f"{sj_key}: ongeldige entry (geen object)")
                continue
            try:
                start = date.fromisoformat(v["start"])
                eind = date.fromisoformat(v["eind"])
            except (KeyError, TypeError, ValueError) as e:
                skipped.append(f"{sj_key}/{v.get('naam', '?')}: {e}")
                continue
            if eind < start:
                skipped.append(f"{sj_key}/{v.get('naam', '?')}: eind < start")
                continue
            new_weeks |= iso_weeks_with_weekday_in_range(start, eind)

    if not new_weeks:
        # Say exactly why we found nothing: the region is missing in all years,
        # the entries are broken, or the file is empty.
        if schooljaren_zonder_regio and not schooljaren_processed:
            schooljaren_lijst = ", ".join(sorted(schooljaren.keys()))
            flash(_(
                "Geen schooljaren in het bestand bevatten regio '%(regio)s'. "
                "Aanwezige schooljaren: %(schooljaren)s.",
                regio=regio,
                schooljaren=schooljaren_lijst,
            ))
        else:
            flash(_(
                "Geen weken om te markeren voor regio %(regio)s. "
                "Controleer het vakantiebestand (%(count)s ongeldige entries).",
                regio=regio,
                count=len(skipped),
            ))
        return redirect(url_for("agenda.agenda"))

    # Add to the existing weken_uit while the file is locked, so an agenda save
    # at the same moment can't lose either the changes made by hand or the
    # import.
    with wi.locked_json(wi.WEEKDISABLE_PATH, default_weken_uit_obj()) as (state, save):
        for wk in new_weeks:
            state[wk] = True
        save(state)

    wi.log_event("ui", {
        "action": "import_vakanties",
        "regio": regio,
        "schooljaren": schooljaren_processed,
        "weken_count": len(new_weeks),
        "skipped_count": len(skipped),
    })

    schooljaren_lijst = ", ".join(schooljaren_processed)
    msg = _(
        "%(weken)s week(weken) gemarkeerd als 'Bel uit' (regio %(regio)s, "
        "uit %(aantal)s schooljaar/jaren: %(schooljaren)s).",
        weken=len(new_weeks),
        regio=regio,
        aantal=len(schooljaren_processed),
        schooljaren=schooljaren_lijst,
    )
    if skipped:
        voorb = "; ".join(skipped[:3])
        meer = "" if len(skipped) <= 3 else _(" en %(count)s meer", count=len(skipped) - 3)
        msg += _(" Overgeslagen: %(voorb)s%(meer)s.", voorb=voorb, meer=meer)
    flash(msg)
    return redirect(url_for("agenda.agenda"))


@agenda_bp.route("/agenda/refresh-vakanties", methods=["POST"])
@wi.tab_required("agenda")
def refresh_vakanties():
    """Fetch the latest holidays from rijksoverheid.nl and overwrite
    data/vakanties.json.

    Does by hand what the daemon does about once a month. Useful (a) to fill
    the file the first time, (b) to check that reading the website still works
    when something seems wrong, and (c) to pick up changes rijksoverheid makes
    during the year.

    The fetcher reads and checks the data itself; if either step fails, the
    existing vakanties.json is left alone. The user gets a clear message, and
    the log records what went wrong.

    It fetches the current school year plus the next 4 (about 5 years). Each
    year stands on its own: if one year is not available (for example because
    rijksoverheid hasn't published it yet), the others are still saved. A year
    that worked before but fails now keeps its last good data; see
    vakanties_fetcher.combined_payload.
    """
    # Respect the main switch here on the server too. The page hides the button
    # when fetching is switched off, but an old page that is still open, or a
    # request sent by hand (for example with curl), must not be able to start a
    # refresh either.
    if not Settings.load().vakanties_scrape_enabled:
        flash(_("Vakantie-scraping is uitgeschakeld in Voorkeuren."))
        return redirect(url_for("agenda.agenda"))
    # Import here, not at the top: vakanties_fetcher loads beautifulsoup4 and
    # uses the network. Showing the agenda needs neither, so importing it only
    # here keeps all other requests (99% of them) fast.
    import vakanties_fetcher

    today = date.today()
    targets = vakanties_fetcher.schooljaren_to_fetch(today)

    # Read the existing file (if there is one), so a year that fails this time
    # keeps its last good data.
    previous, prev_err = _load_vakanties_file()
    if prev_err:
        # If the existing file can't be read, treat it as 'no earlier data'
        # instead of stopping: the whole point of the refresh is to write a
        # clean file. But tell the admin, so they know the old file was broken.
        flash(_("Bestaand vakantiebestand kon niet gelezen worden (%(err)s); wordt overschreven.", err=prev_err))
        previous = None

    successes, failures = vakanties_fetcher.fetch_and_parse_multi(targets)

    if not successes:
        # Everything failed: leave the existing file alone. Tell the admin what
        # happened, so they can find the cause (network? reading the page? the
        # page itself?).
        first_err = failures[0][1] if failures else "unknown"
        wi.log_event("ui", {
            "action": "refresh_vakanties_error",
            "targets": targets,
            "failures": [{"schooljaar": s, "error": e} for s, e in failures],
        })
        flash(_(
            "Verversen mislukt voor alle %(n)d schooljaren. Eerste fout: %(err)s",
            n=len(targets), err=first_err,
        ))
        return redirect(url_for("agenda.agenda"))

    payload = vakanties_fetcher.combined_payload(successes, previous=previous)
    vakanties_fetcher.write_atomically(wi.VAKANTIES_PATH, payload)

    wi.log_event("ui", {
        "action": "refresh_vakanties_ok",
        "schooljaren_ok": list(successes.keys()),
        "schooljaren_failed": [{"schooljaar": s, "error": e} for s, e in failures],
    })

    msg = (
        f"{len(successes)} schooljaar/jaren opgehaald van rijksoverheid.nl: "
        f"{', '.join(sorted(successes.keys()))}. "
        f"Klik 'Vakanties importeren' om ze toe te passen."
    )
    if failures:
        # Mention the failures, but don't hide the success.
        msg += (
            f" {len(failures)} mislukt: "
            f"{', '.join(s for s, _ in failures)}."
        )
    flash(msg)
    return redirect(url_for("agenda.agenda"))
