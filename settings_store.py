"""Settings of the schoolbell, stored in config.json.

The web app (the Voorkeuren page) and the daemon (the background program that
rings the bells) both read their settings from this one file. Settings is a
dataclass (a class that mainly holds named values) with a default value for
every setting.
"""

import fcntl
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, asdict, field
from typing import List
from pathlib import Path

# Where the settings file is.
# First choice: the SCHOOLBELL_CONFIG environment variable (set in the systemd
# service files, which start the programs). Otherwise: config.json next to this
# Python file (handy when you run it on your own computer).
CONFIG_PATH = Path(
    os.environ.get("SCHOOLBELL_CONFIG")
    or Path(__file__).with_name("config.json")
)

@dataclass
class Settings:
    """All settings of the schoolbell, each with its default value.

    The comment after a setting shows which values are allowed.
    """
    volume_percent: int = 70              # 0..100
    max_file_size_mb: int = 15            # 1..1024
    poll_interval_sec: int = 2            # 1..60
    # Language of the web pages, used by Flask-Babel to choose a translation.
    # The special value "auto" makes the server read the language the browser
    # asks for (the Accept-Language header) on every request, and choose the
    # best matching language we have. Any other value must be in
    # SUPPORTED_LOCALES (see core/i18n.py). Unknown values fall back to the
    # default ("nl").
    taal: str = "nl"                      # "nl" | "en" | "de" | "fr" | "auto"
    # Colour theme of the web pages. "auto" follows the light or dark setting
    # of the computer (prefers-color-scheme). See base.html for how it is
    # applied.
    theme_mode: str = "light"             # "light" | "dark" | "auto"
    # House style, separate from theme_mode. "standaard": change nothing, just
    # follow theme_mode. "aangepast": use the three theme_custom_* colours
    # below. They are put directly on the <html> element as CSS variables, so
    # they win over both the light and the dark theme.
    huisstijl: str = "standaard"          # "standaard" | "aangepast"
    # Own colours, only used when huisstijl == "aangepast". Stored as CSS
    # colour codes (#rrggbb or #rgb). The three fields colour these parts of
    # the page:
    #     theme_custom_bg    -> page background   (--sb-color-bg)
    #     theme_custom_table -> cards and tables  (--sb-color-surface + --sb-color-row-alt)
    #     theme_custom_nav   -> navigation bar    (.sb-header: one flat colour, no gradient)
    # The defaults are the colours of the light theme, so "aangepast" without
    # further changes looks the same as "Licht / standaard".
    theme_custom_bg: str = "#ffffff"
    theme_custom_table: str = "#f7f7f9"
    theme_custom_nav: str = "#5b62ff"
    # School holiday region used by the 'Vakanties importeren' button on the
    # agenda page. vakanties.json lists the holiday dates per region; this
    # setting chooses which list to read. Allowed values: "Noord" | "Midden" |
    # "Zuid".
    vakantieregio: str = "Noord"
    # Main switch for fetching the school holidays from rijksoverheid.nl. When
    # False:
    # - the daemon skips its regular refresh from rijksoverheid.nl,
    # - the Vakanties card on the Agenda page and the status box on Voorkeuren
    #   are hidden,
    # - data/vakanties.json is left alone.
    # Useful for installs outside the Netherlands (where Dutch school holidays
    # don't apply), or for admins who keep vakanties.json up to date by hand.
    # True by default, so a new Dutch install has it without extra setup.
    vakanties_scrape_enabled: bool = True
    # Can the web pages be reached from other computers?
    # True: computers elsewhere on the school network (LAN or WiFi; LAN means
    # local area network) may use the web pages. This is the normal install.sh
    # setup, with nginx listening on the network.
    # False: only this machine itself gets through (a browser on the machine,
    # and the daemon, which uses 127.0.0.1); everyone else gets error 403.
    # Checked on every request in webinterface.lan_toegang_filter, so a change
    # needs no restart. Note: the network port itself stays open; the
    # connection is still accepted, and then the app refuses the visitor. True
    # by default, because existing installs can be reached over the network
    # today; False would lock their admins out after an update.
    lan_toegang: bool = True
    # field(default_factory=...) is the right way to give a dataclass field a
    # list as default value: a list can be changed, so every Settings object
    # must get its own copy. This used to be a tuple, which didn't match the
    # List[str] type.
    allowed_extensions: List[str] = field(
        default_factory=lambda: [".mp3", ".wav", ".ogg"]
    )

    @classmethod
    def load(cls) -> "Settings":
        """Load settings from CONFIG_PATH. If the file doesn't exist, use defaults."""
        try:
            with open(CONFIG_PATH, "r") as f:
                data = json.load(f)
        except FileNotFoundError:
            # No settings file yet: use the defaults.
            return cls()
        except json.JSONDecodeError as e:
            raise RuntimeError(f"Config file is invalid JSON: {e}")

        # Combine the defaults with the loaded data, but only keep the settings
        # that this class still has. So an older config.json with a setting
        # that was removed later (for example the old "timezone" setting)
        # doesn't crash with `TypeError: __init__() got an unexpected keyword
        # argument`.
        defaults = cls()
        known_keys = {f.name for f in cls.__dataclass_fields__.values()}
        merged = {**asdict(defaults), **{k: v for k, v in data.items() if k in known_keys}}
        return cls(**merged)

    def save(self):
        """Save the settings safely to CONFIG_PATH.

        We first write a temporary file in the same folder, and then put it in
        place with `os.replace()`, in one step. After a crash or power cut
        there is either the old file or the complete new one, never half a
        file.

        Note: one call is safe, but "read, change, save" by a web page is not
        safe on its own: two requests at almost the same moment could get in
        each other's way (a "race condition"). Use Settings.locked() for that.
        """
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        tmp = CONFIG_PATH.with_suffix(CONFIG_PATH.suffix + ".tmp")
        with open(tmp, "w") as f:
            json.dump(asdict(self), f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG_PATH)


@contextmanager
def locked():
    """Keep the settings file locked while you read, change and save it.

    Same idea as webinterface.locked_json: a `.lock` file next to the settings
    file is locked with fcntl.flock LOCK_EX (an *exclusive* lock: only one
    holder at a time, everyone else waits) for as long as the with-block runs.
    Inside the lock the settings are loaded and handed to you to change; when
    the block ends normally, they are saved. If the block raises an error,
    nothing is saved. That is handy when a check rejects the new values.

    How to use it:

        with settings_store.locked() as s:
            s.volume_percent = 80
            # saved automatically at the end of the block

    Why a separate lock helper here (instead of webinterface.locked_json): the
    settings live in /etc/schoolbell/config.json, outside DATA_DIR, and the
    Settings class has its own load and save methods. With the lock here,
    callers don't need to know about CONFIG_PATH: they just write `with
    locked()`.
    """
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    lock_path = str(CONFIG_PATH) + ".lock"
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        s = Settings.load()
        yield s
        # We only get here when the with-block finished without an error. A
        # caller that wants to stop without saving should raise an error.
        s.save()
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
