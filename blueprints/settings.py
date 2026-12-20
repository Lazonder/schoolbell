"""Blueprint for the Voorkeuren (settings) page and the settings API.

Three web addresses:

    GET  /settings       - the settings page (HTML)
    GET  /api/settings   - the current settings as JSON
    POST /api/settings   - new settings as JSON: checked, then saved

(JSON is the text format the app uses for its data; API addresses are meant for
programs, here the JavaScript on the settings page.)

The checks themselves are in ``_apply_settings_payload``: it gets a Settings
object and a dict from the browser, changes the Settings object field by field
when each value is OK, and stops with ``abort(400)`` (error 400, bad request)
when something is wrong. The tests call that function directly, to check the
rules without going through the web.

``_build_vakanties_status`` collects what the status box on the settings page
shows: which school years are stored in ``data/vakanties.json``, when each was
fetched, and how the daemon's last attempt went.
"""

import json
import os
import re
from dataclasses import asdict

from flask import Blueprint, abort, jsonify, render_template, request

import settings_store
import webinterface as wi
from core.i18n import SUPPORTED_LOCALES
from settings_store import Settings


settings_bp = Blueprint("settings", __name__)


# CSS colour code: #rgb or #rrggbb (capitals allowed). Used to check the
# house-style colours before they are saved and put into <html
# style="--sb-color-..."> without any escaping (escaping would make special
# characters harmless). Anything that doesn't match exactly is not safe to put
# there.
_CSS_HEX_COLOR_RE = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})")


def _int_field(payload: dict, key: str) -> int:
    """Read a whole number from the payload, or stop with error 400.

    int() raises an error for text like "abc" (ValueError) or for a
    list or null (TypeError). Before this helper that error became a
    500 "server error", which looks like the server is broken. A 400
    "bad request" tells the sender that their input is wrong.
    """
    try:
        return int(payload[key])
    except (TypeError, ValueError):
        abort(400, f"{key} must be a whole number")


def _apply_settings_payload(s: Settings, payload: dict) -> None:
    """Change `s` field by field with the values from `payload`, checking each
    one.

    Stops with Flask's abort(400) when a value is wrong. When this runs inside
    settings_store.locked(), the abort also ends the with-block, so save() is
    NOT called and the file stays as it was. That is exactly what should happen
    with wrong input.
    """
    if "volume_percent" in payload:
        v = _int_field(payload, "volume_percent")
        if not (0 <= v <= 100): abort(400, "volume_percent must be 0..100")
        s.volume_percent = v

    if "max_file_size_mb" in payload:
        m = _int_field(payload, "max_file_size_mb")
        if not (1 <= m <= 1024): abort(400, "max_file_size_mb must be 1..1024")
        s.max_file_size_mb = m

    if "poll_interval_sec" in payload:
        p = _int_field(payload, "poll_interval_sec")
        if not (1 <= p <= 60): abort(400, "poll_interval_sec must be 1..60")
        s.poll_interval_sec = p

    # Note: a "timezone" key in the payload is quietly ignored. That setting
    # was removed; the time zone of the computer itself counts.

    if "taal" in payload:
        # Allowed: every language we have a translation for, plus the special
        # value "auto" (follow the browser). Anything else is a mistake by the
        # sender. We stop with error 400, so the user gets a clear error
        # instead of a choice that is quietly ignored.
        t = str(payload["taal"]).strip().lower()
        allowed_taal = set(SUPPORTED_LOCALES) | {"auto"}
        if t not in allowed_taal:
            abort(400, f"taal must be one of: {', '.join(sorted(allowed_taal))}")
        s.taal = t

    if "theme_mode" in payload:
        tm = str(payload["theme_mode"]).strip().lower()
        if tm not in ("light", "dark", "auto"):
            abort(400, "theme_mode must be one of: light, dark, auto")
        s.theme_mode = tm

    if "huisstijl" in payload:
        hs = str(payload["huisstijl"]).strip().lower()
        if hs not in ("standaard", "aangepast"):
            abort(400, "huisstijl must be one of: standaard, aangepast")
        s.huisstijl = hs

    # Check the three own colours one by one, so the user can save just one of
    # them from the Voorkeuren page (for example only the colour of the menu
    # bar). Each must look like a CSS colour code. We don't check contrast or
    # readability: the user picked these colours on purpose and may know what
    # they want.
    for key in ("theme_custom_bg", "theme_custom_table", "theme_custom_nav"):
        if key in payload:
            v = str(payload[key]).strip()
            if not _CSS_HEX_COLOR_RE.fullmatch(v):
                abort(400, f"{key} must be a CSS hex color like #rrggbb")
            setattr(s, key, v.lower())

    if "vakantieregio" in payload:
        vr = str(payload["vakantieregio"]).strip()
        if vr not in wi.VAKANTIE_REGIOS:
            abort(400, f"vakantieregio must be one of: {', '.join(wi.VAKANTIE_REGIOS)}")
        s.vakantieregio = vr

    if "vakanties_scrape_enabled" in payload:
        s.vakanties_scrape_enabled = _coerce_bool(payload["vakanties_scrape_enabled"])

    if "lan_toegang" in payload:
        # The check that stops you from locking yourself out is in
        # api_settings_post: it needs the current request, and the tests also
        # call this function directly, outside any request.
        s.lan_toegang = _coerce_bool(payload["lan_toegang"])


def _coerce_bool(v) -> bool:
    """Turn the usual ways of writing yes/no (in JSON or HTML forms) into True or
    False.

    Accepts real True/False plus 'true'/'false', '1'/'0' and 'on'/'off' (a
    checkbox sends 'on' when ticked and nothing when not). The JavaScript in
    settings.html already sends real True/False for checkboxes, but we stay
    careful, in case a future form sends the raw form values.
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _build_vakanties_status() -> dict:
    """Collect everything the status box on the Voorkeuren page needs.

    It gathers:
    - which school years are saved in data/vakanties.json
    - when each was fetched
    - the last attempt, success and error, from data/vakanties_fetch_state.json

    Returns a plain dict that the template can go through directly. If
    something can't be read, we use a sensible empty value instead of stopping
    with an error, so a broken state file doesn't break the settings page.
    """
    status = {
        "saved_schooljaren": [],   # list of {schooljaar, fetched_at}
        "last_attempt_at": "",
        "last_success_at": "",
        "last_error": "",
        "last_failed_schooljaren": [],
    }

    # Import here, not at the top, so the two blueprints don't depend on each
    # other when they load. webinterface.py loads blueprints.agenda at the same
    # moment as this file, so by the time this function runs (during a
    # request), the import is quick and causes no import loop.
    from blueprints.agenda import _load_vakanties_file
    data, _err = _load_vakanties_file()
    if data and isinstance(data.get("schooljaren"), dict):
        for sj_key in sorted(data["schooljaren"].keys()):
            block = data["schooljaren"][sj_key]
            status["saved_schooljaren"].append({
                "schooljaar": sj_key,
                "fetched_at": (block.get("fetched_at", "") if isinstance(block, dict) else ""),
            })

    # The daemon (the background program that rings the bells) writes its state
    # to data/vakanties_fetch_state.json. We read that file directly here,
    # instead of importing the daemon's code, which would load pygame and make
    # the settings page slower.
    state_path = os.path.join(wi.DATA_DIR, "vakanties_fetch_state.json")
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        state = {}

    status["last_attempt_at"] = state.get("last_attempt_at", "")
    status["last_success_at"] = state.get("last_success_at", "")
    status["last_error"] = state.get("last_error", "")
    status["last_failed_schooljaren"] = state.get("last_failed_schooljaren", []) or []

    return status


# -- Settings (the page) --
@settings_bp.get("/settings")
@wi.tab_required("settings")
def settings_page():
    """Show the Voorkeuren (settings) page.

    Renders the settings form and includes the current vacation-data
    status so the admin can see when the data was last refreshed.
    """
    return render_template(
        "settings.html",
        tab="settings",
        csrf_token=wi.get_csrf_token(),
        vakanties_status=_build_vakanties_status(),
    )


# -- Settings API --
# This used @require_admin before there could be more users. Now it uses
# tab_required, so a user who is not an admin but has the "settings" tab can
# change settings too. Admins still get in via their ["*"] (all tabs). Future
# actions that only admins may do should keep using @require_admin.
@settings_bp.route("/api/settings", methods=["GET"])
@wi.tab_required("settings")
def api_settings_get():
    """Return all current settings as JSON.

    The JavaScript on the settings page uses it to fill in the form fields,
    without reloading the whole page.
    """
    return jsonify(asdict(Settings.load()))


@settings_bp.route("/api/settings", methods=["POST"])
@wi.tab_required("settings")
def api_settings_post():
    """Update settings from a JSON request body.

    Validates each field and saves only if everything is correct.
    Returns the new settings as JSON on success, or a 400 error
    with an explanation if a value is invalid.
    """
    if not request.is_json:
        abort(400, "JSON expected")
    payload = request.get_json() or {}
    # Protection against locking yourself out: switching LAN access (access
    # from the school network) *off* is only allowed on the machine itself.
    # Without this, an admin on a laptop on the network who unticks the box
    # would save it successfully, and their very next request (from that same
    # laptop) would hit error 403 in webinterface.lan_toegang_filter. Requests
    # from the machine itself (localhost) are never blocked by that filter, so
    # there it is always safe.
    if "lan_toegang" in payload and not _coerce_bool(payload["lan_toegang"]):
        if not wi._client_is_loopback():
            abort(400, "lan_toegang can only be switched off from the "
                       "device itself (localhost); doing it from the "
                       "network would lock you out")
    # Keep the settings file locked for the whole read -> change -> save
    # sequence. Without the lock, two POST requests at the same moment could
    # both read version 1, each apply their own change, and both save. The last
    # save wins, and the first user's change is quietly lost. If a check fails,
    # _apply_settings_payload stops with abort, the with-block ends without
    # calling save(), and the file stays as it was.
    with settings_store.locked() as s:
        _apply_settings_payload(s, payload)
        result = asdict(s)
    return jsonify(result), 200
