"""Helpers for sound files that don't need to know where the files are.

Each function gets a full path or a file name as a parameter. They do not read
the AUDIO_DIR variable, so in tests you can simply pass a path inside
``tmp_path`` (a temporary folder that pytest makes for each test), and often
you don't need a fake pygame.
"""

import os
import re
import threading
import time

from werkzeug.utils import safe_join

from core.rooster import NAME_RE


# Matches a complete sound file name: a name part as allowed by NAME_RE (1-35
# letters, digits, spaces, _ or -), then one dot, then a short extension of
# letters and digits (mp3, wav, ogg, m4a, ...). safe_audio_path() uses it to
# check file names that come from a form (play and delete), before anything on
# disk is touched.
_AUDIO_FILENAME_RE = re.compile(r"^[A-Za-z0-9 _-]{1,35}\.[A-Za-z0-9]{1,5}$")


def safe_audio_filename(base_no_ext: str, ext: str) -> str:
    """Build a safe filename like ``"bel.mp3"`` from a base name and extension.

    Returns ``""`` when the base name has any character that is not
    in NAME_RE (letters, digits, space, ``_``, ``-``). That guards
    against tricks like ``"../etc/passwd"`` or filenames with weird
    characters that some operating systems can't store.

    The extension already contains its dot, e.g. ``".mp3"``.
    """
    base_no_ext = base_no_ext.strip()
    if not NAME_RE.match(base_no_ext):
        return ""
    return f"{base_no_ext}{ext}"


def safe_audio_path(name: str, audio_dir: str) -> str | None:
    """Turn a file name from a form into a safe path inside ``audio_dir``.

    Used by pages that get a file name from a form (play, delete, upload) and
    must turn it into a path on disk, without letting the sender reach anything
    outside ``audio_dir``. A trick like "../../etc/passwd" ("..": one folder
    up) is called path traversal. Three checks, one after the other:

    1. **Only allowed names.** The name must match ``_AUDIO_FILENAME_RE``: a
       name part as allowed by NAME_RE plus a short extension of letters and
       digits. That rejects slashes, "..", invisible control characters and
       basically anything that isn't a plain file name.
    2. **werkzeug's ``safe_join``.** The standard tool for this job, which
       code-checking tools like CodeQL also recognise. It returns ``None`` for
       a name with another kind of slash, a full path, or "..". This is extra
       safety on top of step 1.
    3. **Where does the path really end up?** ``safe_join`` only looks at the
       *text* of the path; it doesn't follow symlinks (shortcut files that
       quietly point to another place on disk). ``os.path.realpath`` follows
       such shortcuts to the place they really point to. So if someone managed
       to put a shortcut in ``audio_dir`` that points outside it, this check
       still catches it.

    Returns the path when all is well, and ``None`` otherwise. The caller must
    still check with ``os.path.isfile`` whether the file exists: this function
    only promises that the path is safe, not that there is a file.
    """
    if not isinstance(name, str) or not name:
        return None
    if not _AUDIO_FILENAME_RE.match(name):
        return None

    joined = safe_join(audio_dir, name)
    if joined is None:
        return None

    # Extra safety: a shortcut (symlink) inside audio_dir must not point
    # outside it.
    real = os.path.realpath(joined)
    base = os.path.realpath(audio_dir)
    # Compare with the folder name plus a slash at the end, so '/foo/barx'
    # doesn't count as being inside '/foo/bar'.
    if real != base and not real.startswith(base + os.sep):
        return None
    return joined


def _validate_audio_file(path: str) -> tuple[bool, str]:
    """Check that pygame can really read this sound file.

    Returns (is_valid, message). The message is shown to the user when the file
    is not valid, and ignored otherwise. We use pygame.mixer.music.load, just
    like the daemon (the background program that rings the bells), so 'pygame
    accepts it' means 'the daemon will accept it'.

    There is no check on the length. A file of 30 minutes is unusual for a
    school bell, but it works, so the user can decide. We only block files that
    pygame refuses outright (broken, or a different format than the extension
    says).

    pygame is only imported inside this function (same reason as in
    _play_via_pygame: the tests can then run without it).
    """
    try:
        import pygame
        if not pygame.mixer.get_init():
            pygame.mixer.init()
        # load() raises pygame.error if it can't read the file. It does NOT
        # play anything: it only reads the start of the file and gets ready to
        # play, which is exactly the check we want.
        pygame.mixer.music.load(path)
        # Be polite: let go of the file again, so it isn't kept open when it is
        # renamed or deleted later.
        pygame.mixer.music.unload()
        return True, ""
    except Exception as e:
        return False, f"Pygame kan dit bestand niet lezen ({e})"


# ---- Stop flag ------------------------------------------------------
#
# The 'Stop' button on the Geluiden page must be able to stop sound that plays
# in a *different process* (another running program). Gunicorn runs several
# workers (separate copies of the web app, each with its own pygame mixer), and
# the planned bells play in the daemon. A stop request can arrive at any of
# them, so no process can just stop its own sound and be done.
#
# So they share a tiny flag file. Asking for a stop 'touches' the file, which
# gives it a new mtime (the time stamp of the last change, which the computer
# keeps for every file). Every process that plays sound keeps an eye on that
# mtime, and stops its own mixer when the flag is newer than the moment its
# sound started: "someone pressed Stop *after* my sound began". The file is
# never deleted: an old flag is simply older than any new sound, so it is
# ignored. That avoids the tricky situation where two processes try to delete
# the same file at the same moment.

# How often the web app's watcher thread looks at the flag while a test sound
# plays. Every 0.2 seconds feels instant when you press the button, and costs
# almost no computer power.
STOP_FLAG_POLL_SEC = 0.2


def request_stop(flag_path: str) -> None:
    """Tell every process that plays sound to stop, by touching the flag file.

    Writing the file (or updating its time stamp when it already exists) is
    safe enough here: the readers only compare the time stamp with the moment
    their sound started; they never read what is in the file.
    """
    os.makedirs(os.path.dirname(flag_path), exist_ok=True)
    with open(flag_path, "w", encoding="utf-8") as f:
        f.write("stop\n")


def stop_flag_mtime(flag_path: str) -> float | None:
    """The flag file's mtime (time of the last change), or None when it doesn't
    exist yet.
    """
    try:
        return os.stat(flag_path).st_mtime
    except OSError:
        return None


def _watch_stop_flag(flag_path: str, started_at: float) -> None:
    """The work of the watcher thread that _play_via_pygame starts.

    While this process is still playing, it keeps looking at the flag, and
    stops the mixer as soon as the flag is touched after ``started_at``. It
    stops by itself when the sound ends. Any pygame error (for example because
    the mixer is being shut down while Python stops) just ends the watcher: it
    must never bring the web app down.
    """
    import pygame
    try:
        while pygame.mixer.get_init() and pygame.mixer.music.get_busy():
            mtime = stop_flag_mtime(flag_path)
            if mtime is not None and mtime >= started_at:
                pygame.mixer.music.stop()
                return
            time.sleep(STOP_FLAG_POLL_SEC)
    except Exception:
        pass


def _play_via_pygame(path: str, volume: float, stop_flag_path: str | None = None) -> None:
    """Play a sound file through the web app's own pygame mixer.

    Used by the 'test' button on the Geluiden page. The daemon has its own
    mixer for the planned bells; this is a completely separate one, inside the
    web app's worker. On Linux, ALSA (the sound system) lets several programs
    use the sound card at the same time, so the daemon and the web app can play
    at once (a planned bell during a test is rare, but you would just hear
    both).

    pygame is only imported inside this function, so the tests (which import
    webinterface) don't need pygame. On the school machine it is installed
    anyway, through requirements.txt, for the daemon.

    pygame.mixer.get_init() tells us whether the mixer is already running, so
    we don't need our own 'is_initialized' variable. Calling mixer.init() twice
    would do no harm, but get_init() saves the work.

    When ``stop_flag_path`` is given, a small daemon thread (a helper task that
    stops when the program stops) watches that file while the sound plays, and
    stops the mixer when the Stop button touches it (see the stop flag part
    above). There is one thread per sound; a thread whose sound has already
    finished sees get_busy() == False and stops right away.
    """
    import pygame  # local import: only when the button is actually used
    if not pygame.mixer.get_init():
        pygame.mixer.init()
    pygame.mixer.music.set_volume(volume)
    pygame.mixer.music.load(path)
    started_at = time.time()
    pygame.mixer.music.play()
    if stop_flag_path:
        threading.Thread(
            target=_watch_stop_flag,
            args=(stop_flag_path, started_at),
            name="StopFlagWatcher",
            daemon=True,
        ).start()
