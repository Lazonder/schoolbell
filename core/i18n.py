"""Helpers for the languages of the web pages.

("i18n" is short for internationalization: i, then 18 letters, then n.)

Flask-Babel needs to know which language to use for each request. This file
holds:

- SUPPORTED_LOCALES: the language codes we have translations for.
- DEFAULT_LOCALE: the language to use when nothing matches (Dutch, the original
  language of the app).
- select_locale(): the function Flask-Babel calls for every request. It looks
  at Settings.taal first. If that says "auto", it asks the browser via the
  Accept-Language header (the languages the browser prefers).

The ``Babel`` object itself is made in ``webinterface.py``, next to the Flask
app. Keeping the language choice and the list here lets the tests import them
without loading Flask.
"""

from flask import request

from settings_store import Settings


# Languages the app currently has translations for. Keys must match
# the folder name under ``translations/`` (e.g. translations/de/).
# Adding a new language: append the code here, run
# ``pybabel init -i messages.pot -d translations -l <code>``,
# then translate the resulting .po file.
SUPPORTED_LOCALES = ("nl", "en", "de", "fr")

# What we use when nothing else applies. Dutch matches the language
# the source strings are written in, so missing translations show
# up as Dutch rather than as a key like "settings.title".
DEFAULT_LOCALE = "nl"


def select_locale() -> str:
    """Decide which language Flask-Babel should use for this request.

    In this order:
    1. Settings.taal is one of our languages: use it.
    2. Settings.taal is "auto": ask the browser via Accept-Language and pick
       the best language we have.
    3. Anything else (broken settings file, unknown value): use DEFAULT_LOCALE.

    Reading the settings for every request is cheap (one small JSON file), and
    this way the function doesn't need to remember anything between requests.
    If the disk work ever becomes a problem, we could keep the value in memory
    for a few seconds instead of reading the file every time.
    """
    try:
        taal = Settings.load().taal
    except Exception:
        return DEFAULT_LOCALE

    if taal in SUPPORTED_LOCALES:
        return taal

    if taal == "auto":
        # request.accept_languages.best_match returns None when the
        # browser's preferences don't overlap with our supported set
        # (e.g. an Italian visitor on an NL/EN/DE/FR app).
        return request.accept_languages.best_match(SUPPORTED_LOCALES) or DEFAULT_LOCALE

    return DEFAULT_LOCALE
