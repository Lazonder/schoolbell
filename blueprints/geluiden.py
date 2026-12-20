"""Blueprint for the 'Geluiden' (sounds) page.

A Blueprint is a Flask object that groups related pages (routes: functions that
each handle one web address) in a separate file. The functions below handle six
web addresses that all deal with sound files: showing the list, uploading a new
sound, playing one as a test, stopping all sound, deleting a sound, and sending
the file itself to the HTML <audio> player.

The main app (in ``webinterface.py``) imports this file and calls
``app.register_blueprint(geluiden_bp)`` to add it. After that, Flask treats
these pages like any other. The only difference is that ``url_for`` needs the
blueprint name in front:

    url_for("geluiden.geluiden")          # the page itself
    url_for("geluiden.serve_audio", ...)  # download a sound file
"""

import os

from flask import (
    Blueprint,
    flash,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from flask_babel import gettext as _

# Importing the main file (webinterface) gives us the settings and helpers that
# still live there (AUDIO_DIR, ensure_dirs, list_audio, log_event, ...).
import webinterface as wi
from core.audio_files import (
    _play_via_pygame,
    _validate_audio_file,
    request_stop,
    safe_audio_filename,
    safe_audio_path,
)
from core.rooster import default_roosters_obj
from settings_store import Settings


# A Blueprint collects pages until they are registered on the real app. The
# first value ("geluiden") becomes the first part of the names that url_for()
# uses.
geluiden_bp = Blueprint("geluiden", __name__)


@geluiden_bp.route("/audio/<path:filename>")
@wi.tab_required("geluiden")
def serve_audio(filename):
    """Send the requested sound file from AUDIO_DIR to the browser.

    Used by the <audio> player on the Geluiden page. Because a login is needed,
    the files stay inside the school: visitors who are not logged in can't
    download sound files. ``send_from_directory`` blocks path tricks like
    '../../etc' ("..": one folder up), so the file name can come straight from
    the web address.
    """
    wi.ensure_dirs()
    return send_from_directory(wi.AUDIO_DIR, filename)


@geluiden_bp.route("/geluiden", methods=["GET"])
@wi.tab_required("geluiden")
def geluiden():
    """Show the audio files page.

    Lists all sound files that have been uploaded. Also passes the
    allowed file extensions and the upload size limit to the template
    so the form can show the right hints to the user.
    """
    wi.ensure_dirs()
    files = wi.list_audio()

    # Read the settings for the allowed extensions and the hints in the form
    s = Settings.load()
    allowed_exts = [e.lower() for e in s.allowed_extensions]
    accept_attr = ",".join(allowed_exts)

    return render_template(
        "geluiden.html",
        tab="geluiden",
        csrf_token=wi.get_csrf_token(),
        files=files,
        allowed_exts=allowed_exts,
        accept_attr=accept_attr,
        max_mb=s.max_file_size_mb,
    )


@geluiden_bp.route("/geluiden/upload", methods=["POST"])
@wi.tab_required("geluiden")
def geluiden_upload():
    """Handle the upload of a new audio file.

    Checks that the file has an allowed extension, a safe name, and is
    within the configured size limit. Then tries to load it with pygame
    to verify the audio is actually playable. If all checks pass, the
    file is saved to the audio folder.
    """
    wi.ensure_dirs()

    s = Settings.load()
    max_bytes = int(s.max_file_size_mb) * 1024 * 1024
    allowed_exts = tuple(e.lower() for e in s.allowed_extensions)

    base = (request.form.get("naam") or "").strip()
    if "file" not in request.files:
        flash(_("Geen bestand ontvangen."))
        return redirect(url_for("geluiden.geluiden"))

    f = request.files["file"]
    if not f or f.filename == "":
        flash(_("Geen bestand geselecteerd."))
        return redirect(url_for("geluiden.geluiden"))

    # Extension and name checks
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in allowed_exts:
        flash(_("Alleen bestanden met deze extensies zijn toegestaan: %(exts)s.", exts=", ".join(allowed_exts)))
        return redirect(url_for("geluiden.geluiden"))

    filename = safe_audio_filename(base, ext)
    if not filename:
        flash(_("Ongeldige naam. Gebruik 1–35 tekens: letters, cijfers, spatie, _ of -."))
        return redirect(url_for("geluiden.geluiden"))

    # Double check: safe_audio_filename already limited the name, and
    # safe_audio_path also makes sure (via realpath) that the result really
    # stays inside AUDIO_DIR. So nobody can reach a file outside that folder
    # ("path traversal"), even if the checks above ever become less strict.
    dest = safe_audio_path(filename, wi.AUDIO_DIR)
    if dest is None:
        flash(_("Ongeldige naam. Gebruik 1–35 tekens: letters, cijfers, spatie, _ of -."))
        return redirect(url_for("geluiden.geluiden"))

    if os.path.exists(dest):
        flash(_("Er bestaat al een audiobestand met deze naam. Kies een andere naam."))
        return redirect(url_for("geluiden.geluiden"))

    # Quick check first (the size the browser reports)
    if request.content_length and request.content_length > max_bytes + 64 * 1024:
        flash(_("Bestand is groter dan de ingestelde limiet van %(mb)s MB.", mb=s.max_file_size_mb))
        return redirect(url_for("geluiden.geluiden"))

    # Exact check (the real size of the saved file)
    try:
        f.stream.seek(0, os.SEEK_END)
        size = f.stream.tell()
        f.stream.seek(0)
    except Exception:
        data = f.read()
        size = len(data)
        f.stream.seek(0)

    if size > max_bytes:
        flash(_("Bestand is groter dan de ingestelde limiet van %(mb)s MB.", mb=s.max_file_size_mb))
        return redirect(url_for("geluiden.geluiden"))

    try:
        f.save(dest)
    except Exception as e:
        flash(_("Kon bestand niet opslaan: %(err)s", err=e))
        return redirect(url_for("geluiden.geluiden"))

    # Check before we accept it: try to load the file with pygame, the same
    # library the daemon (the background program that rings the bells) uses to
    # play it. If pygame can't read it (a broken MP3, another format renamed to
    # .mp3, an empty file with the right extension), we delete the bad upload
    # and tell the user right away. That is better than leaving it in the audio
    # folder until the bell tries to ring at 8:30 and the daemon writes 'File
    # not found' or a read error to events.jsonl.
    ok, msg = _validate_audio_file(dest)
    if not ok:
        try:
            os.remove(dest)
        except OSError:
            pass  # if removing it fails, the user can delete it on the page
        wi.log_event("ui", {
            "action": "upload_audio_rejected",
            "filename": filename,
            "size": size,
            "reason": msg,
        })
        flash(_("Bestand afgewezen: %(reason)s", reason=msg))
        return redirect(url_for("geluiden.geluiden"))

    wi.log_event("ui", {
        "action": "upload_audio",
        "filename": filename,
        "size": size,
        "limit_mb": s.max_file_size_mb
    })
    flash(_("Upload geslaagd: %(filename)s", filename=filename))
    return redirect(url_for("geluiden.geluiden"))


@geluiden_bp.route("/geluiden/play", methods=["POST"])
@wi.tab_required("geluiden")
def geluiden_play():
    """Play a sound right away through the school's speakers.

    The action is written to the log, so you can see in the Logboek who pressed
    the button and when, in case someone misuses it.
    """
    wi.ensure_dirs()
    name = (request.form.get("filename") or "").strip()
    # safe_audio_path checks the name against the allowed pattern for sound
    # file names AND makes sure the real path stays inside AUDIO_DIR. Anything
    # else is refused before we touch the disk.
    path = safe_audio_path(name, wi.AUDIO_DIR)
    if path is None or not os.path.isfile(path):
        flash(_("Bestand niet gevonden."))
        return redirect(url_for("geluiden.geluiden"))

    try:
        v = max(0, min(100, int(Settings.load().volume_percent))) / 100.0
        _play_via_pygame(path, v, stop_flag_path=wi.STOP_FLAG_PATH)
        wi.log_event("ui", {"action": "test_bell", "filename": name})
        flash(_("Test gestart: %(name)s", name=name))
    except Exception as e:
        # Common causes of a failure here: ALSA (the Linux sound system) can't
        # open the sound card (wrong sound settings), or pygame can't read the
        # file's format. Show the error, so the admin can find the cause.
        wi.log_event("ui", {"action": "test_bell_error", "filename": name, "error": str(e)})
        flash(_("Afspelen mislukt: %(err)s", err=e))
    return redirect(url_for("geluiden.geluiden"))


@geluiden_bp.route("/geluiden/stop", methods=["POST"])
@wi.tab_required("geluiden")
def geluiden_stop():
    """Stop all sound that is playing now, everywhere.

    Touches the shared stop flag. The web app that started a test sound notices
    within about 0.2 s (its watcher thread); the daemon notices a planned bell
    that is playing within about 1 s (its run_pending loop). If nothing is
    playing, everyone ignores the flag, so pressing the button many times does
    no harm. The action is logged, so the Logboek shows who stopped a bell
    halfway.
    """
    request_stop(wi.STOP_FLAG_PATH)
    wi.log_event("ui", {"action": "stop_playback"})
    flash(_("Stopsignaal verstuurd."))
    return redirect(url_for("geluiden.geluiden"))


@geluiden_bp.route("/geluiden/delete", methods=["POST"])
@wi.tab_required("geluiden")
def geluiden_delete():
    """Delete an audio file from the server.

    First checks whether any rooster still uses the file. If so,
    deletion is blocked and the admin sees which rooster moments still
    reference it. Otherwise the file is removed and the action is logged.
    """
    wi.ensure_dirs()
    name = (request.form.get("filename") or "").strip()
    # Same safety check as in geluiden_play: only accept plain file names whose
    # real path is inside AUDIO_DIR.
    path = safe_audio_path(name, wi.AUDIO_DIR)
    if path is None or not os.path.isfile(path):
        flash(_("Bestand niet gevonden."))
        return redirect(url_for("geluiden.geluiden"))

    # Refuse with a warning if any rooster moment still uses the file. Without
    # this check, the delete would quietly succeed, and the daemon would later
    # log 'File not found' when that bell tried to ring. The bell wouldn't
    # ring, and the user wouldn't know why. Same approach as delete_rooster.
    #
    # A moment uses a sound in two ways: as the bell itself ('bestand') and as
    # the optional warning bell a few minutes earlier ('warn_bestand'). Both
    # count. An earlier version only checked 'bestand', so you could delete a
    # warning sound that was still in use; that warning bell then quietly
    # stopped ringing.
    roosters = wi.load_json(wi.ROOSTERS_PATH, default_roosters_obj())
    used_by = []
    for rooster_naam, momenten in roosters.items():
        for m in momenten:
            als_bel = (m.get("bestand") or "") == name
            als_waarschuwing = (m.get("warn_bestand") or "") == name
            if als_bel or als_waarschuwing:
                regel = f"{rooster_naam}: {m.get('tijd','??:??')} {m.get('naam','')}".rstrip()
                if als_waarschuwing and not als_bel:
                    regel += f" ({_('Waarschuwing')})"
                used_by.append(regel)
                break  # one mention per rooster is enough
    if used_by:
        voorb = "; ".join(used_by[:3])
        meer = "" if len(used_by) <= 3 else _(" en %(n)d meer", n=len(used_by) - 3)
        flash(_(
            "Geluid '%(name)s' wordt nog gebruikt door: %(voorb)s%(meer)s. "
            "Verwijder of vervang deze momenten eerst voordat je het bestand verwijdert.",
            name=name, voorb=voorb, meer=meer,
        ))
        return redirect(url_for("geluiden.geluiden"))

    try:
        os.remove(path)
        wi.log_event("ui", {"action": "delete_audio", "filename": name})
        flash(_("Verwijderd: %(name)s", name=name))
    except Exception as e:
        flash(_("Kon niet verwijderen: %(err)s", err=e))
    return redirect(url_for("geluiden.geluiden"))
