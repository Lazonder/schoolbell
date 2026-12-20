"""Tests for settings_store.locked(): read, change and save the settings while the
file is locked, so two saves at the same moment wait for each other.

The same risk as with locked_json (which protects the data files): without the
lock, two settings POSTs at the same moment could each read version 1, change
their own copy, and both save. The second save wins and the first user's change
is quietly lost. The settings page is not used often, so this is mostly extra
safety, but the helper is very small and it keeps the code consistent.
"""

import threading

import pytest

import settings_store


@pytest.fixture(autouse=True)
def temp_config(tmp_path, monkeypatch):
    """Point CONFIG_PATH at a fresh temp file for every test."""
    cfg = tmp_path / "config.json"
    monkeypatch.setattr(settings_store, "CONFIG_PATH", cfg)
    yield cfg


def test_locked_basic_roundtrip():
    with settings_store.locked() as s:
        s.volume_percent = 42

    # Re-load to confirm the change persisted.
    s2 = settings_store.Settings.load()
    assert s2.volume_percent == 42


def test_default_vakantieregio_is_noord():
    # Check the default of this setting: "Noord", so a fresh install can use
    # 'Vakanties importeren' without opening Voorkeuren first.
    s = settings_store.Settings()
    assert s.vakantieregio == "Noord"


def test_vakantieregio_persists_across_save_load():
    with settings_store.locked() as s:
        s.vakantieregio = "Zuid"

    s2 = settings_store.Settings.load()
    assert s2.vakantieregio == "Zuid"


def test_settings_load_handles_missing_vakantieregio_key():
    # Older files must keep working: a config.json from before this setting
    # existed must still load. Settings.load() skips unknown keys and fills in
    # defaults, so an old file without 'vakantieregio' gets the default value.
    import json
    with open(settings_store.CONFIG_PATH, "w") as f:
        json.dump({
            "volume_percent": 80,
            "max_file_size_mb": 20,
            "poll_interval_sec": 5,
            "theme_mode": "dark",
            "allowed_extensions": [".mp3"],
            # no vakantieregio
        }, f)

    s = settings_store.Settings.load()
    assert s.vakantieregio == "Noord"  # default kicks in
    assert s.volume_percent == 80      # other fields preserved


def test_default_vakanties_scrape_enabled_is_true():
    # Default-on so a fresh NL install gets the scrape feature without
    # extra setup. Schools outside the Netherlands toggle it off in
    # Voorkeuren.
    s = settings_store.Settings()
    assert s.vakanties_scrape_enabled is True


def test_vakanties_scrape_enabled_persists_across_save_load():
    with settings_store.locked() as s:
        s.vakanties_scrape_enabled = False

    s2 = settings_store.Settings.load()
    assert s2.vakanties_scrape_enabled is False


def test_settings_load_handles_missing_vakanties_scrape_enabled_key():
    # Same forward-compat story as vakantieregio: an older config.json
    # without this field must still load.
    import json
    with open(settings_store.CONFIG_PATH, "w") as f:
        json.dump({
            "volume_percent": 80,
            "max_file_size_mb": 20,
            "poll_interval_sec": 5,
            "theme_mode": "dark",
            "vakantieregio": "Zuid",
            "allowed_extensions": [".mp3"],
            # no vakanties_scrape_enabled
        }, f)

    s = settings_store.Settings.load()
    assert s.vakanties_scrape_enabled is True  # default
    assert s.vakantieregio == "Zuid"           # other fields preserved


def test_default_huisstijl_is_standaard():
    # "standaard" means: don't override anything, follow theme_mode.
    # A fresh install should look exactly like before this feature
    # was added.
    s = settings_store.Settings()
    assert s.huisstijl == "standaard"


def test_default_custom_colors_match_light_theme():
    # The custom-color defaults track the light :root values in
    # static/css/school.css. Picking 'Aangepast' without changing
    # anything should look identical to 'Standaard + Licht'.
    s = settings_store.Settings()
    assert s.theme_custom_bg == "#ffffff"
    assert s.theme_custom_table == "#f7f7f9"
    # Primary blue from :root in school.css.
    assert s.theme_custom_nav == "#5b62ff"


def test_huisstijl_and_custom_colors_persist_across_save_load():
    with settings_store.locked() as s:
        s.huisstijl = "aangepast"
        s.theme_custom_bg = "#fafafa"
        s.theme_custom_table = "#e8eef5"
        s.theme_custom_nav = "#0066cc"

    s2 = settings_store.Settings.load()
    assert s2.huisstijl == "aangepast"
    assert s2.theme_custom_bg == "#fafafa"
    assert s2.theme_custom_table == "#e8eef5"
    assert s2.theme_custom_nav == "#0066cc"


def test_settings_load_handles_missing_huisstijl_key():
    # Forward-compat: a config.json that predates the huisstijl field
    # must still load, defaulting all four new fields.
    import json
    with open(settings_store.CONFIG_PATH, "w") as f:
        json.dump({
            "volume_percent": 80,
            "max_file_size_mb": 20,
            "poll_interval_sec": 5,
            "theme_mode": "dark",
            "vakantieregio": "Zuid",
            "vakanties_scrape_enabled": True,
            "allowed_extensions": [".mp3"],
            # no huisstijl, no theme_custom_*
        }, f)

    s = settings_store.Settings.load()
    assert s.huisstijl == "standaard"      # default
    assert s.theme_custom_bg == "#ffffff"  # default
    assert s.vakantieregio == "Zuid"       # other fields preserved


def test_locked_does_not_save_on_exception():
    # First write a baseline.
    with settings_store.locked() as s:
        s.volume_percent = 30

    # Now mutate but raise — the context manager should NOT save.
    with pytest.raises(RuntimeError):
        with settings_store.locked() as s:
            s.volume_percent = 99
            raise RuntimeError("validation failed")

    s = settings_store.Settings.load()
    assert s.volume_percent == 30  # baseline preserved


def test_locked_serializes_concurrent_writers():
    """20 threads each set volume_percent to their own number, all at the same
    moment.

    The lock makes sure that each read-change-save happens on its own, one
    after the other. So the final value is the number of *some* thread (we
    don't care which), never something broken. More importantly: every save
    must finish without an error. Without the lock the file itself wouldn't
    break (os.replace swaps the whole file at once), but changes would quietly
    get lost. Here we just check that the lock works when many threads use it
    at once.
    """
    # Seed an initial value.
    with settings_store.locked() as s:
        s.volume_percent = 0

    n = 20
    barrier = threading.Barrier(n)
    errors = []

    def worker(i):
        """Change the volume while holding the lock, and remember any error."""
        try:
            barrier.wait()
            with settings_store.locked() as s:
                s.volume_percent = (i % 100) + 1  # avoid 0 so test below is unambiguous
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == [], f"unexpected errors: {errors}"
    final = settings_store.Settings.load()
    # The final value must be set by one of the workers, so not 0 (the starting
    # value). If the lock didn't work with many threads at once, we would also
    # notice a broken file (TypeError or ValueError on load, etc.) through the
    # autouse fixture and the load above.
    assert 1 <= final.volume_percent <= n
