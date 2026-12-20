"""Blueprint (a group of related pages) for the Roosters and Standaardweek pages.

A "rooster" is a list of bell moments with a name (each moment has a time and a
sound). The standaardweek chooses a rooster for each weekday, and the agenda
can choose another rooster for a single date. This file handles:

    GET   /roosters                            - overview page
    POST  /roosters/add                        - create a new rooster
    POST  /roosters/<r>/delete                 - delete a rooster
    POST  /roosters/<r>/add-moment             - add a moment
    POST  /roosters/<r>/edit-moment/<index>    - change a moment
    POST  /roosters/<r>/delete-moment/<index>  - remove a moment
    GET   /standaardweek                       - choose a rooster per weekday
    POST  /standaardweek                       - save those choices (and let
                                                 the agenda follow the change)

The standaardweek is stored in a separate file, but it belongs to "managing
roosters": while setting up a school week, the user goes back and forth between
the two pages all the time. That is why they share one blueprint.
"""

import os
from datetime import date

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_babel import gettext as _

import webinterface as wi
from core.audio_files import safe_audio_path
from core.rooster import (
    NAME_RE,
    default_dagplanning_obj,
    default_roosters_obj,
    default_standaardweek_obj,
    normalize_and_sort_moments,
    normalize_time,
)
from core.dates import WEEKDAYS, follow_standaardweek_change, prune_past_dates


roosters_bp = Blueprint("roosters", __name__)


def _bestand_bestaat(name: str) -> bool:
    """True when ``name`` is a safe sound file name that exists in AUDIO_DIR.

    The upload, play and delete functions already check file names via
    safe_audio_path, but the moment forms used to accept any text for
    ``bestand`` and ``warn_bestand``. The dropdown on the page only offers real
    files, so a name that doesn't match means either a request that someone
    made by hand, or a file that was deleted between showing the page and
    sending the form. The hand-made case matters for safety: the daemon sticks
    this value onto the path of the audio folder, and a name like ``../../x``
    (path traversal: each ``..`` means "one folder up") would point outside
    that folder. Both cases should be refused with a clear message, instead of
    being saved as a bell that can never ring.
    """
    p = safe_audio_path(name, wi.AUDIO_DIR)
    return p is not None and os.path.isfile(p)


def _is_same_moment(moment: dict) -> bool:
    """Is this still the moment the user saw on their page?

    Edit and delete find a moment by its position in the list
    (``index``). If someone added or removed a moment in the meantime,
    or the user works in an old browser tab, that position can point to
    a different moment now. So the page also sends the time and name of
    the row the user clicked (``oud_tijd`` and ``oud_naam``). If they
    don't match the moment at that position, we refuse instead of
    changing or deleting the wrong moment.

    A form without these fields (a page opened before this check
    existed) is let through, so it keeps working as before.
    """
    oud_tijd = request.form.get("oud_tijd")
    oud_naam = request.form.get("oud_naam")
    if oud_tijd is None and oud_naam is None:
        return True
    return (
        (moment.get("tijd") or "") == (oud_tijd or "").strip()
        and (moment.get("naam") or "") == (oud_naam or "").strip()
    )


def _terug_naar(rooster: str):
    """Go back to the Roosters page with ``rooster`` folded open.

    On the Roosters page every rooster is a fold-out card that starts
    closed. After adding, changing or deleting a moment you want to see
    the result and carry on in the same rooster, so we pass its name as
    ``?open=...`` and the page opens that card. A name that doesn't
    exist (any more) simply matches no card, so nothing opens.
    """
    return redirect(url_for("roosters.roosters", open=rooster))


# -- Roosters --
@roosters_bp.route("/roosters", methods=["GET"])
@wi.tab_required("roosters")
def roosters():
    """Show the roosters overview page.

    Lists all existing roosters with their bell moments. Each rooster
    is a fold-out card that starts closed. If the URL contains
    ``?edit_r=`` and ``?edit_i=``, the matching moment row is shown as
    an editable form instead of read-only text (and its rooster is
    open). ``?open=<naam>`` opens that one rooster. The functions below
    that save a change send you back to this page with it (see
    _terug_naar).
    """
    wi.ensure_dirs()
    roosters = wi.load_json(wi.ROOSTERS_PATH, default_roosters_obj())
    geluiden = wi.list_audio()

    # Edit mode: the ✎ button on a row links back here with
    # ?edit_r=<naam>&edit_i=<index>. We pass these straight to the template,
    # which then shows that one row as a form instead of the normal text cells.
    # We don't check the values here: the template just compares them with each
    # row, and a wrong combination simply matches no row, so no form appears.
    edit_r = request.args.get("edit_r") or ""
    try:
        edit_i = int(request.args.get("edit_i", ""))
    except (TypeError, ValueError):
        edit_i = -1
    open_r = request.args.get("open") or ""

    return render_template(
        "roosters.html",
        tab="roosters",
        csrf_token=wi.get_csrf_token(),
        roosters=roosters,
        geluiden=geluiden,
        edit_r=edit_r,
        edit_i=edit_i,
        open_r=open_r,
    )


@roosters_bp.route("/roosters/add", methods=["POST"])
@wi.tab_required("roosters")
def add_rooster():
    """Create a new rooster with the given name.

    Validates the name against the allowed character set. If the
    checkbox 'kopieer van eerste' is checked, the new rooster starts
    with a copy of the first existing rooster's moments instead of
    an empty list.
    """
    wi.ensure_dirs()
    naam = (request.form.get("naam") or "").strip()
    if not naam:
        flash(_("Naam van rooster is verplicht."))
        return redirect(url_for("roosters.roosters"))
    # Check the name against NAME_RE, so the rooster name is safe everywhere it
    # ends up (dropdown values, JSON keys, log lines). Without this, a user
    # could create a rooster called '!off', which is the same as the 'no bell'
    # value in the agenda's dropdown. The rooster would appear as an option,
    # but choosing it would be read as 'on purpose no bell'. The pattern (a
    # regular expression, a pattern for text) also blocks strange names like
    # '../', '<script>', line breaks, etc.
    if not NAME_RE.match(naam):
        flash(_("Ongeldige naam. Gebruik 1–35 tekens: letters, cijfers, spatie, _ of -."))
        return redirect(url_for("roosters.roosters"))

    with wi.locked_json(wi.ROOSTERS_PATH, default_roosters_obj()) as (roosters, save):
        if naam in roosters:
            flash(_("Er bestaat al een rooster met deze naam."))
            return redirect(url_for("roosters.roosters"))

        kopieer = "kopieer_van_eerste" in request.form
        if kopieer and roosters:
            first_name = next(iter(roosters.keys()))
            roosters[naam] = normalize_and_sort_moments(roosters[first_name])
        else:
            roosters[naam] = []

        save(roosters)

    wi.log_event("ui", {"action": "add_rooster", "rooster": naam})
    flash(_("Rooster '%(naam)s' aangemaakt.", naam=naam))
    # Open the new rooster right away, so you can add its moments.
    return _terug_naar(naam)


@roosters_bp.route("/roosters/<rooster>/delete", methods=["POST"])
@wi.tab_required("roosters")
def delete_rooster(rooster):
    """Delete a rooster, but only if nothing else still uses it.

    Before deleting, checks whether the rooster appears in the
    standaardweek or in any day override in the agenda. If it does,
    the deletion is blocked and the admin sees a message explaining
    which places still reference it.
    """
    wi.ensure_dirs()
    with wi.locked_json(wi.ROOSTERS_PATH, default_roosters_obj()) as (roosters, save):
        if rooster not in roosters:
            flash(_("Onbekend rooster."))
            return redirect(url_for("roosters.roosters"))

        # Before deleting: check whether the rooster is still used somewhere.
        # Without this check, standaardweek.json and dagplanning.json would
        # still point to a deleted rooster. On the pages you'd still see the
        # name, but no bell would ring, and nobody would notice. We choose on
        # purpose to refuse with a warning, instead of also removing everything
        # that uses the rooster: a click on the Roosters page should not
        # quietly remove days from the agenda. The user must first remove those
        # uses in Standaardweek and Agenda, and then try again. These two reads
        # don't need their own lock: save_json always puts a complete file in
        # place, so a reader sees either the old or the new file, never half a
        # file. The check is as good as possible, but a change made at the very
        # same moment could slip past it.
        stdweek = wi.load_json(wi.STANDAARDWEEK_PATH, default_standaardweek_obj())
        # Only dates from today onwards count. Dates in the past stay in
        # dagplanning.json until the next agenda save removes them, but
        # nobody needs them any more: they must not block the delete.
        dagplanning = prune_past_dates(
            wi.load_json(wi.DAGPLANNING_PATH, default_dagplanning_obj()), date.today()
        )

        gebruikt_in_stdweek = [dag for dag, r in stdweek.items() if r == rooster]
        gebruikt_in_dagplanning = sorted(d for d, r in dagplanning.items() if r == rooster)

        if gebruikt_in_stdweek or gebruikt_in_dagplanning:
            delen = []
            if gebruikt_in_stdweek:
                delen.append(_("Standaardweek (%(dagen)s)", dagen=", ".join(gebruikt_in_stdweek)))
            if gebruikt_in_dagplanning:
                voorb = ", ".join(gebruikt_in_dagplanning[:3])
                meer = "" if len(gebruikt_in_dagplanning) <= 3 else _(" en %(n)d meer", n=len(gebruikt_in_dagplanning) - 3)
                delen.append(_("Agenda (%(voorb)s%(meer)s)", voorb=voorb, meer=meer))
            flash(_(
                "Rooster '%(rooster)s' is nog in gebruik bij: %(delen)s. "
                "Haal deze verwijzingen eerst weg voordat je het rooster verwijdert.",
                rooster=rooster, delen="; ".join(delen),
            ))
            return redirect(url_for("roosters.roosters"))

        del roosters[rooster]
        save(roosters)

    wi.log_event("ui", {"action": "delete_rooster", "rooster": rooster})
    flash(_("Rooster '%(rooster)s' verwijderd.", rooster=rooster))
    return redirect(url_for("roosters.roosters"))


@roosters_bp.route("/roosters/<rooster>/add-moment", methods=["POST"])
@wi.tab_required("roosters")
def add_moment(rooster):
    """Add a new bell moment to a rooster.

    Reads the time, name, and audio file from the form. Optionally
    also reads a warning bell (a sound that plays N minutes before
    the main bell). Validates all fields before saving.
    """
    wi.ensure_dirs()

    # Check the form outside the lock: there is no need to make others wait
    # while we check for empty fields.
    tijd_raw = request.form.get("tijd", "")
    tijd = normalize_time(tijd_raw)
    naam = (request.form.get("naam") or "").strip()
    bestand = (request.form.get("bestand") or "").strip()

    if not tijd:
        flash(_("Tijd moet in formaat UU:MM (bijv. 8:05 of 08:05)."))
        return _terug_naar(rooster)
    if not naam:
        flash(_("Naam is verplicht."))
        return _terug_naar(rooster)
    if not bestand:
        flash(_("Kies een geluidsbestand."))
        return _terug_naar(rooster)
    if not _bestand_bestaat(bestand):
        flash(_("Geluidsbestand '%(bestand)s' bestaat niet.", bestand=bestand))
        return _terug_naar(rooster)

    # Optional warning fields. Empty or 0 means no warning. The form always
    # sends both; a user who doesn't want a warning just leaves them empty. We
    # check the ranges here, so the user gets a clear message.
    # normalize_and_sort_moments() checks them again later, to be safe.
    warn_min_raw = (request.form.get("warn_min") or "").strip()
    warn_bestand = (request.form.get("warn_bestand") or "").strip()
    warn_min: int = 0
    if warn_min_raw:
        try:
            warn_min = int(warn_min_raw)
        except ValueError:
            flash(_("Waarschuwing: minuten moeten een getal zijn."))
            return _terug_naar(rooster)
        if not (0 <= warn_min <= 60):
            flash(_("Waarschuwing: minuten moeten tussen 0 en 60 liggen."))
            return _terug_naar(rooster)
    if warn_min > 0 and not warn_bestand:
        flash(_("Kies een geluid voor de waarschuwingsbel, of zet 'minuten eerder' op 0."))
        return _terug_naar(rooster)
    if warn_min > 0 and not _bestand_bestaat(warn_bestand):
        flash(_("Geluidsbestand '%(bestand)s' bestaat niet.", bestand=warn_bestand))
        return _terug_naar(rooster)

    new_moment = {"tijd": tijd, "naam": naam, "bestand": bestand}
    if warn_min > 0 and warn_bestand:
        new_moment["warn_min"] = warn_min
        new_moment["warn_bestand"] = warn_bestand

    with wi.locked_json(wi.ROOSTERS_PATH, default_roosters_obj()) as (roosters, save):
        if rooster not in roosters:
            flash(_("Onbekend rooster."))
            return redirect(url_for("roosters.roosters"))

        roosters[rooster].append(new_moment)
        roosters[rooster] = normalize_and_sort_moments(roosters[rooster])
        save(roosters)

    wi.log_event(
        "ui",
        {
            "action": "add_moment",
            "rooster": rooster,
            "tijd": tijd,
            "naam": naam,
            "bestand": bestand,
            "warn_min": warn_min if warn_min > 0 else None,
            "warn_bestand": warn_bestand if warn_min > 0 else None,
        },
    )
    flash(_("Moment toegevoegd aan '%(rooster)s'.", rooster=rooster))
    return _terug_naar(rooster)


@roosters_bp.route("/roosters/<rooster>/edit-moment/<int:index>", methods=["POST"])
@wi.tab_required("roosters")
def edit_moment(rooster, index):
    """Replace one moment in <rooster> with the values from the form.

    The form fields are the same as in ``add_moment``: ``tijd``, ``naam``,
    ``bestand`` and the optional pair ``warn_min`` / ``warn_bestand``. The
    checks are the same too: anything wrong gives a message and sends you back
    to the rooster page, with the row still open for editing, so you don't lose
    what you were doing. After saving, the moments are cleaned up and sorted
    again, so a changed ``tijd`` can move the moment to another position in the
    list.
    """
    wi.ensure_dirs()

    # Same checks as in add_moment. Done outside the lock, so others don't have
    # to wait while we check the form.
    tijd_raw = request.form.get("tijd", "")
    tijd = normalize_time(tijd_raw)
    naam = (request.form.get("naam") or "").strip()
    bestand = (request.form.get("bestand") or "").strip()

    # On any validation error we redirect back into edit mode for this
    # row, so the user doesn't lose what they were doing.
    edit_redirect = redirect(
        url_for("roosters.roosters", edit_r=rooster, edit_i=index) + "#edit"
    )

    if not tijd:
        flash(_("Tijd moet in formaat UU:MM (bijv. 8:05 of 08:05)."))
        return edit_redirect
    if not naam:
        flash(_("Naam is verplicht."))
        return edit_redirect
    if not bestand:
        flash(_("Kies een geluidsbestand."))
        return edit_redirect
    if not _bestand_bestaat(bestand):
        flash(_("Geluidsbestand '%(bestand)s' bestaat niet.", bestand=bestand))
        return edit_redirect

    warn_min_raw = (request.form.get("warn_min") or "").strip()
    warn_bestand = (request.form.get("warn_bestand") or "").strip()
    warn_min: int = 0
    if warn_min_raw:
        try:
            warn_min = int(warn_min_raw)
        except ValueError:
            flash(_("Waarschuwing: minuten moeten een getal zijn."))
            return edit_redirect
        if not (0 <= warn_min <= 60):
            flash(_("Waarschuwing: minuten moeten tussen 0 en 60 liggen."))
            return edit_redirect
    if warn_min > 0 and not warn_bestand:
        flash(_("Kies een geluid voor de waarschuwingsbel, of zet 'minuten eerder' op 0."))
        return edit_redirect
    if warn_min > 0 and not _bestand_bestaat(warn_bestand):
        flash(_("Geluidsbestand '%(bestand)s' bestaat niet.", bestand=warn_bestand))
        return edit_redirect

    new_moment = {"tijd": tijd, "naam": naam, "bestand": bestand}
    if warn_min > 0 and warn_bestand:
        new_moment["warn_min"] = warn_min
        new_moment["warn_bestand"] = warn_bestand

    with wi.locked_json(wi.ROOSTERS_PATH, default_roosters_obj()) as (roosters, save):
        if rooster not in roosters:
            flash(_("Onbekend rooster."))
            return redirect(url_for("roosters.roosters"))
        moments = roosters[rooster]
        if not (0 <= index < len(moments)):
            flash(_("Onbekende regel."))
            return _terug_naar(rooster)
        if not _is_same_moment(moments[index]):
            flash(_("Dit rooster is intussen gewijzigd. Bekijk de bijgewerkte lijst en probeer het opnieuw."))
            return _terug_naar(rooster)

        old_moment = moments[index]
        moments[index] = new_moment
        roosters[rooster] = normalize_and_sort_moments(moments)
        save(roosters)

    wi.log_event(
        "ui",
        {
            "action": "edit_moment",
            "rooster": rooster,
            "oud_tijd": old_moment.get("tijd", ""),
            "oud_naam": old_moment.get("naam", ""),
            "tijd": tijd,
            "naam": naam,
            "bestand": bestand,
            "warn_min": warn_min if warn_min > 0 else None,
            "warn_bestand": warn_bestand if warn_min > 0 else None,
        },
    )
    flash(_("Moment '%(naam)s' bijgewerkt in '%(rooster)s'.", naam=naam, rooster=rooster))
    return _terug_naar(rooster)


@roosters_bp.route("/roosters/<rooster>/delete-moment/<int:index>", methods=["POST"])
@wi.tab_required("roosters")
def delete_moment(rooster, index):
    """Remove one bell moment from a rooster.

    ``index`` is the position of the moment in the list (0 = first).
    If the index is out of range, or the moment at that position is not
    the one the user saw (see _is_same_moment), a warning is shown and
    nothing is deleted.
    """
    wi.ensure_dirs()
    with wi.locked_json(wi.ROOSTERS_PATH, default_roosters_obj()) as (roosters, save):
        if rooster not in roosters:
            flash(_("Onbekend rooster."))
            return redirect(url_for("roosters.roosters"))
        moments = roosters[rooster]
        if 0 <= index < len(moments) and not _is_same_moment(moments[index]):
            flash(_("Dit rooster is intussen gewijzigd. Bekijk de bijgewerkte lijst en probeer het opnieuw."))
        elif 0 <= index < len(moments):
            removed = moments.pop(index)
            roosters[rooster] = normalize_and_sort_moments(moments)
            save(roosters)
            wi.log_event("ui", {"action": "delete_moment", "rooster": rooster, "tijd": removed.get("tijd",""), "naam": removed.get("naam","")})
            flash(_("Moment '%(naam)s' verwijderd uit '%(rooster)s'.", naam=removed.get("naam",""), rooster=rooster))
        else:
            flash(_("Onbekende regel."))
    return _terug_naar(rooster)


# -- Standaardweek --
@roosters_bp.route("/standaardweek", methods=["GET", "POST"])
@wi.tab_required("standaardweek")
def standaardweek():
    """Show or save the standard week settings.

    On GET: render the page where the admin can choose which rooster
    plays on each weekday (Monday through Sunday).
    On POST: save the chosen roosters for each day, update the agenda
    so it follows the change, then redirect back.
    """
    wi.ensure_dirs()

    if request.method == "POST":
        # Read the roosters without a lock: we only check the choices against
        # the roosters that exist right now, as well as we can. The lock on the
        # standaardweek is what stops two saves of the standaardweek at the
        # same moment from getting in each other's way.
        roosters = wi.load_json(wi.ROOSTERS_PATH, default_roosters_obj())
        # We write two files: the standaardweek itself, and
        # dagplanning.json so the agenda can follow the change. Lock
        # dagplanning first and the standaardweek second (alphabetical by
        # file name). All code that writes more than one file uses this
        # order. That way two requests can never each wait for a lock the
        # other one holds (a "deadlock").
        with wi.locked_json(wi.DAGPLANNING_PATH, default_dagplanning_obj()) as (dag_state, save_dag), \
             wi.locked_json(wi.STANDAARDWEEK_PATH, default_standaardweek_obj()) as (std, save):
            # Copy the old week before we change std, so we still know
            # what it was.
            oude_std = dict(std)
            for key, label in WEEKDAYS:
                keuze = (request.form.get(f"rooster_{key}") or "").strip()
                if keuze and keuze not in roosters:
                    flash(_("'%(keuze)s' bestaat niet als rooster; overslaan voor %(dag)s.", keuze=keuze, dag=label))
                    continue
                std[key] = keuze
            save(std)

            # Dates in the agenda that only held a copy of the old
            # standaardweek now follow the new one. Real deviations (a
            # study day, a Friday without a bell, ...) stay. Dates in the
            # past are removed first; nobody needs them any more.
            # See follow_standaardweek_change in core/dates.py.
            nieuwe_dag, gevolgd = follow_standaardweek_change(
                prune_past_dates(dag_state, date.today()), oude_std, std
            )
            if nieuwe_dag != dag_state:
                save_dag(nieuwe_dag)

            wi.log_event("ui", {
                "action": "save_standaardweek",
                "keuzes": std,
                "agenda_gevolgd": gevolgd,
            })
        flash(_("Standaardweek opgeslagen."))
        if gevolgd:
            flash(_(
                "%(n)s datum(s) in de agenda stonden nog vast op het oude "
                "standaardrooster en volgen nu de nieuwe standaardweek.",
                n=gevolgd,
            ))
        return redirect(url_for("roosters.standaardweek"))

    roosters = wi.load_json(wi.ROOSTERS_PATH, default_roosters_obj())
    std = wi.load_json(wi.STANDAARDWEEK_PATH, default_standaardweek_obj())
    opties = list(roosters.keys())

    return render_template(
        "standaardweek.html",
        tab="standaardweek",
        csrf_token=wi.get_csrf_token(),
        weekdagen=WEEKDAYS,
        huidige=std,
        opties=opties,
    )
