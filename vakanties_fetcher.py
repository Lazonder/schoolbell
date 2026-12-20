#!/usr/bin/env python3
"""Fetch the Dutch school holidays from rijksoverheid.nl and read them out.

The government website has one HTML page (web page) per school year, each with
a table: the holidays in the rows, the three regions (Noord, Midden, Zuid) in
the columns. This file turns that page into the JSON format (JSON: the text
format of the data files) that the 'Vakanties importeren' button on the Agenda
page already understands:

    {
      "schooljaar": "2025-2026",
      "regios": {
        "Noord": [
          {"naam": "Herfstvakantie", "start": "2025-10-18", "eind": "2025-10-26"},
          ...
        ],
        "Midden": [...],
        "Zuid":  [...]
      }
    }

Used by:
- the daemon (the background program that rings the bells), for the automatic
  refresh about once a month
- the 'Vakanties verversen' button on the Agenda page
- this file itself, when you run it from the command line (CLI: command-line
  interface) to test it

Try it from the command line without saving anything (a "dry run"):

    python3 vakanties_fetcher.py 2025-2026 --dry-run

Or really overwrite data/vakanties.json:

    python3 vakanties_fetcher.py 2025-2026 --output data/vakanties.json

About the network: this code reads the HTML exactly as the server sends it; it
does not run JavaScript. At the time of writing, the server already puts the
dates in the HTML, so requests.get() is enough. If the website ever starts
filling in the tables with JavaScript in the browser, the check in
validate_result will fail (no regions found). The daemon then writes the
failure to the log and leaves the existing vakanties.json alone.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

import requests
from bs4 import BeautifulSoup


# -- Constants -----------------------------------------------------------------

RIJKSOVERHEID_BASE = (
    "https://www.rijksoverheid.nl/onderwerpen/schoolvakanties"
    "/overzicht-schoolvakanties-per-schooljaar"
)

# Dutch month names (in lower case, exactly as on the web page) with their
# month numbers. We use the long names on purpose: rijksoverheid writes them
# out in full ("oktober", not "okt").
DUTCH_MONTHS = {
    "januari": 1, "februari": 2, "maart": 3, "april": 4,
    "mei": 5, "juni": 6, "juli": 7, "augustus": 8,
    "september": 9, "oktober": 10, "november": 11, "december": 12,
}

REGIONS = ("Noord", "Midden", "Zuid")

# "t/m" (tot en met) can show up as 't/m' (after BeautifulSoup turns &#x2F;
# into a slash), as 't.m.', or now and then with a special space (NBSP, a
# non-breaking space). This pattern matches all of them.
TM_SEPARATOR = re.compile(r"\s+t[./]m\.?\s+", re.IGNORECASE)

# One date inside a cell with a date range. The year is optional, because the
# left part of '18 oktober t/m 26 oktober 2025' has no year: we take it from
# the right part later.
DATE_PATTERN = re.compile(
    r"^\s*(?P<day>\d{1,2})\s+(?P<month>[a-zA-Z]+)(?:\s+(?P<year>\d{4}))?\s*$"
)


# -- Data containers -----------------------------------------------------------

@dataclass
class Vakantie:
    """One vacation period for one region."""
    naam: str
    start: date
    eind: date

    def to_json_obj(self) -> dict:
        """Turn this holiday into a plain dict, ready to save as JSON.

        The dict holds the name of the holiday and the start and end date as
        text in the form ``'YYYY-MM-DD'`` (the ISO date format: year, month,
        day).
        """
        return {
            "naam": self.naam,
            "start": self.start.isoformat(),
            "eind": self.eind.isoformat(),
        }


@dataclass
class VakantiesResult:
    """Complete parsed result for one schooljaar."""
    schooljaar: str
    by_region: dict[str, list[Vakantie]] = field(default_factory=dict)

    def to_schooljaar_block(self, fetched_at: str) -> dict:
        """Turn this one school year into a plain dict (ready for JSON), as one
        part of the file with all years together (see combined_payload below).
        """
        return {
            "fetched_at": fetched_at,
            "regios": {
                region: [v.to_json_obj() for v in self.by_region.get(region, [])]
                for region in REGIONS
            },
        }


# -- All school years in one file
# ----------------------------------------------
#
# On disk, data/vakanties.json holds several school years in one file:
#
#     {
#       "_source": "rijksoverheid.nl",
#       "_fetched_at": "<time stamp of the last refresh attempt>",
#       "schooljaren": {
#         "2025-2026": { "fetched_at": "...", "regios": {Noord: [...], ...} },
#         "2026-2027": { ... },
#         ...
#       }
#     }
#
# Why one file with all years, and not one file per year:
# - It is saved in one go: either everything is saved, or nothing.
# - The import button on the Agenda page can use ALL future years in one click.
# - The status box on the Voorkeuren page can list the saved school years from
#   one place.
#
# An older file with only one school year (from when the fetcher handled one
# year) is changed into this form automatically; see migrate_legacy_format.


def combined_payload(
    successes: dict[str, "VakantiesResult"],
    *,
    previous: Optional[dict] = None,
    fetched_at: Optional[str] = None,
) -> dict:
    """Build the content of the file with all school years.

    `successes`: school year -> the newly fetched VakantiesResult.
    `previous`: what data/vakanties.json held before, if anything.

    School years that are in `previous` but not in `successes` are kept. So a
    refresh that partly fails does no damage: if 4 of the 5 school years were
    fetched fine and 1 gave error 404 (page not found), that one year keeps its
    earlier, good data instead of disappearing.

    `fetched_at`: time stamp; by default the current time in UTC (world time,
    without a time zone).
    """
    if fetched_at is None:
        fetched_at = datetime.now(timezone.utc).isoformat()

    out = {
        "_source": "rijksoverheid.nl",
        "_fetched_at": fetched_at,
        "schooljaren": {},
    }

    if previous and isinstance(previous.get("schooljaren"), dict):
        for sj, block in previous["schooljaren"].items():
            if isinstance(block, dict):
                out["schooljaren"][sj] = block

    for sj, result in successes.items():
        out["schooljaren"][sj] = result.to_schooljaar_block(fetched_at)

    return out


def migrate_legacy_format(data: dict) -> dict:
    """Change an older one-school-year file into the form with several years.

    Old form (before there could be more years):

        {"schooljaar": "2025-2026", "regios": {...}, "_fetched_at": "..."}

    New form:

        {"schooljaren": {"2025-2026": {"fetched_at": "...", "regios": {...}}}}

    Data that already has the new form is returned unchanged. Anything we don't
    recognise becomes an empty file with the new form; the caller should treat
    that as 'no data yet'.
    """
    if not isinstance(data, dict):
        return {"schooljaren": {}}
    if isinstance(data.get("schooljaren"), dict):
        return data  # already in the new form
    if "schooljaar" in data and isinstance(data.get("regios"), dict):
        fetched_at = data.get("_fetched_at", "")
        return {
            "_source": data.get("_source", "rijksoverheid.nl"),
            "_fetched_at": fetched_at,
            "schooljaren": {
                data["schooljaar"]: {
                    "fetched_at": fetched_at,
                    "regios": data["regios"],
                }
            },
        }
    return {"schooljaren": {}}


def schooljaren_to_fetch(today: date, count: int = 5) -> list[str]:
    """Return the school years to refresh: the current one plus (count - 1) after
    it.

    Rijksoverheid publishes about 5 school years ahead, so the current year
    plus the next four covers everything that is useful. Asking for more than 5
    risks error 404 for years that are not published yet. We would handle those
    as failures, but they would fill the log with noise.
    """
    base = target_schooljaar(today)
    base_start_year = int(base.split("-")[0])
    return [f"{base_start_year + i}-{base_start_year + i + 1}" for i in range(count)]


# -- Web address (URL) and school year helpers -----------------------------

def url_for_schooljaar(schooljaar: str) -> str:
    """Build the web address (URL) of the rijksoverheid page for a school year.

    The addresses follow a fixed pattern, so we can build the address directly,
    instead of first reading an overview page to find the link. If
    rijksoverheid ever changes the slug (the last, readable part of the web
    address), this fails clearly (error 404) and we fix it here.
    """
    if not re.match(r"^\d{4}-\d{4}$", schooljaar):
        raise ValueError(f"Invalid schooljaar format: {schooljaar!r}, expected 'YYYY-YYYY'")
    return f"{RIJKSOVERHEID_BASE}/overzicht-schoolvakanties-{schooljaar}"


def target_schooljaar(today: date) -> str:
    """Work out which school year 'today' falls in.

    Dutch school years run from about August to July. From August 1 the new
    school year counts; before that we are still in the old one. So on August 1
    this returns the *new* school year.
    """
    if today.month >= 8:
        return f"{today.year}-{today.year + 1}"
    return f"{today.year - 1}-{today.year}"


# -- Date parsing --------------------------------------------------------------

def _parse_dutch_date(s: str, fallback_year: Optional[int] = None) -> date:
    """Read one Dutch date like '18 oktober 2025' or '18 oktober'.

    If the year is missing, fallback_year must be given. Raises ValueError for
    anything we can't read.
    """
    m = DATE_PATTERN.match(s)
    if not m:
        raise ValueError(f"Cannot parse Dutch date: {s!r}")
    day = int(m.group("day"))
    month_name = m.group("month").lower()
    if month_name not in DUTCH_MONTHS:
        raise ValueError(f"Unknown Dutch month {month_name!r} in {s!r}")
    month = DUTCH_MONTHS[month_name]
    year_str = m.group("year")
    if year_str is not None:
        year = int(year_str)
    elif fallback_year is not None:
        year = fallback_year
    else:
        raise ValueError(f"Date {s!r} has no year and no fallback was provided")
    return date(year, month, day)


def parse_date_range(text: str) -> tuple[date, date]:
    """Read a cell like '18 oktober t/m 26 oktober 2025'.

    How the year is found:
    - Only the right part has a year: the left part gets the same year. ('18
      oktober t/m 26 oktober 2025' -> both in 2025.)
    - Both parts have a year: both are used as they are. ('20 december 2025 t/m
      4 januari 2026' -> Dec 20 2025 and Jan 4 2026.)
    - Only the left part has a year: the right part gets the same year.
      (Unlikely, but it works both ways.)
    - Neither part has a year: ValueError, because the caller would not know
      what to do with it.
    """
    parts = TM_SEPARATOR.split(text.strip())
    if len(parts) != 2:
        raise ValueError(f"Cannot split on 't/m': {text!r}")

    left_raw, right_raw = parts[0].strip(), parts[1].strip()

    # First find out which parts have their own year, to decide which part
    # lends its year to the other.
    left_has_year = bool(re.search(r"\b\d{4}\b", left_raw))
    right_has_year = bool(re.search(r"\b\d{4}\b", right_raw))

    if not left_has_year and not right_has_year:
        raise ValueError(f"Date range has no year on either side: {text!r}")

    # Read the part that has its own year first (or both), and use that year
    # for the other part.
    if right_has_year:
        right_date = _parse_dutch_date(right_raw)
        left_date = _parse_dutch_date(left_raw, fallback_year=right_date.year)
    else:
        # the right part has no year, the left part does
        left_date = _parse_dutch_date(left_raw)
        right_date = _parse_dutch_date(right_raw, fallback_year=left_date.year)

    if left_date > right_date:
        raise ValueError(
            f"Date range starts after it ends: {left_date.isoformat()} > "
            f"{right_date.isoformat()} (from {text!r})"
        )
    return left_date, right_date


# -- HTML parsing --------------------------------------------------------------

def parse_schooljaar_html(html: str, schooljaar: str) -> VakantiesResult:
    """Read the holidays from a rijksoverheid page for one school year.

    Expects the page layout as seen for 2025-2026:

        <table>
          <thead>
            <tr><th></th><th>Regio Noord</th><th>Regio Midden</th><th>Regio Zuid</th></tr>
          </thead>
          <tbody>
            <tr>
              <th><p>Herfstvakantie</p></th>
              <td>11 oktober t/m 19 oktober 2025</td>
              <td>18 oktober t/m 26 oktober 2025</td>
              <td>...</td>
            </tr>
            ...
          </tbody>
        </table>

    Which column belongs to which region is read from the <thead> (the header
    row), not fixed in the code. So if rijksoverheid ever changes the order of
    the columns, the regions are still read correctly.

    If the page has more than one table (for example one for basisscholen and
    one for voortgezet onderwijs), we use the first one, the table for
    basisonderwijs.
    """
    soup = BeautifulSoup(html, "html.parser")

    tables = soup.find_all("table")
    if not tables:
        raise ValueError("No <table> elements found on the page")

    table = tables[0]

    # --- Header row: which column belongs to which region
    thead = table.find("thead")
    if not thead:
        raise ValueError("First table has no <thead>")
    header_row = thead.find("tr")
    if not header_row:
        raise ValueError("<thead> has no <tr>")
    header_cells = header_row.find_all(["th", "td"])

    region_to_col: dict[str, int] = {}
    for col_idx, cell in enumerate(header_cells):
        text = cell.get_text(" ", strip=True).lower()
        for region in REGIONS:
            if region.lower() in text:
                region_to_col[region] = col_idx
                break

    missing = set(REGIONS) - set(region_to_col)
    if missing:
        raise ValueError(
            f"Header is missing one or more regions: {sorted(missing)}. "
            f"Got headers: {[c.get_text(' ', strip=True) for c in header_cells]!r}"
        )

    # --- Other rows: the holidays per region
    tbody = table.find("tbody")
    if not tbody:
        raise ValueError("First table has no <tbody>")

    result = VakantiesResult(schooljaar=schooljaar)
    for region in REGIONS:
        result.by_region[region] = []

    for row in tbody.find_all("tr"):
        cells = row.find_all(["th", "td"])
        if not cells:
            continue
        # The name of the holiday is in the first cell (a <th scope="row"> in
        # our example, but we don't require that tag, only that it comes
        # first).
        naam = cells[0].get_text(" ", strip=True)
        if not naam:
            continue

        for region, col_idx in region_to_col.items():
            if col_idx >= len(cells):
                # This row has fewer columns than the header. That shouldn't
                # happen, but we skip it instead of stopping with an error.
                continue
            cell_text = cells[col_idx].get_text(" ", strip=True)
            if not cell_text:
                continue
            try:
                start, eind = parse_date_range(cell_text)
            except ValueError as e:
                # One bad cell shouldn't stop the whole import. Skip this
                # holiday for this region; validate_result will notice if too
                # many are missing.
                print(
                    f"[WARN] Could not parse date for {region}/{naam}: "
                    f"{cell_text!r}: {e}",
                    file=sys.stderr,
                )
                continue
            result.by_region[region].append(
                Vakantie(naam=naam, start=start, eind=eind)
            )

    return result


# -- Validation ----------------------------------------------------------------

def validate_result(result: VakantiesResult, expect_schooljaar: Optional[str] = None) -> tuple[bool, str]:
    """Check the data we read before we save it.

    Why this exists: reading data from a web page ("scraping") breaks easily.
    If rijksoverheid changes the page in a way we don't expect (for example
    other columns, missing rows), we would rather refuse than overwrite a good
    vakanties.json with wrong data.

    We refuse when:
    - there are fewer than 3 regions (one or more could not be read)
    - a region has fewer than 4 holidays (Dutch school years normally have 5:
      herfst, kerst, voorjaar, mei, zomer; we accept 4 to allow some room)
    - a date falls outside the calendar years of the school year (that would
      mean we read the wrong page)
    """
    if expect_schooljaar and result.schooljaar != expect_schooljaar:
        return False, (
            f"Schooljaar mismatch: result is {result.schooljaar}, "
            f"expected {expect_schooljaar}"
        )

    for region in REGIONS:
        if region not in result.by_region:
            return False, f"Missing region: {region}"
        if len(result.by_region[region]) < 4:
            return False, (
                f"Region {region} has only {len(result.by_region[region])} "
                f"vacations parsed (expected 4 or more)"
            )

    # Check the dates: every date must fall in one of the two calendar years of
    # the school year (for example 2025-2026 -> 2025 and 2026). Anything else
    # is almost certainly a mistake in our reading code.
    try:
        start_year = int(result.schooljaar.split("-")[0])
    except (ValueError, IndexError):
        return False, f"Invalid schooljaar in result: {result.schooljaar!r}"
    allowed_years = {start_year, start_year + 1}

    for region, vakanties in result.by_region.items():
        for v in vakanties:
            if v.start.year not in allowed_years or v.eind.year not in allowed_years:
                return False, (
                    f"{region}/{v.naam}: dates {v.start} .. {v.eind} are outside "
                    f"the expected calendar years {sorted(allowed_years)}"
                )

    return True, "OK"


# -- Downloading the page (HTTP) ---------------------------------------------

def fetch_html(url: str, timeout: float = 30.0) -> str:
    """Download a web page over HTTPS (the encrypted way browsers and servers
    talk). Errors from requests are passed on to the caller.

    The User-Agent (the name a browser or program gives itself when it asks for
    a page) is set on purpose. Some government websites block the standard
    'python-requests/X.Y' name; a normal-looking name avoids that. It is also
    polite: the website's admins can search their logs for 'schoolbell' to see
    where the visits come from.
    """
    headers = {
        "User-Agent": (
            "ivko-schoolbell/1.0 "
            "(+https://github.com/lazonder/schoolbell; periodic vakantie sync)"
        ),
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "nl,en;q=0.5",
    }
    r = requests.get(url, headers=headers, timeout=timeout)
    r.raise_for_status()
    # rijksoverheid sends UTF-8 text (the common way to store letters like ë as
    # bytes) and says so in the headers; requests normally sees that by itself.
    # We set it explicitly, just in case.
    if r.encoding is None or r.encoding.lower() == "iso-8859-1":
        r.encoding = "utf-8"
    return r.text


# -- Putting the steps together -------------------------------------------

def fetch_and_parse(schooljaar: str, *, timeout: float = 30.0) -> VakantiesResult:
    """Download, read and check one school year. Raises an error on any failure.

    Returns a VakantiesResult that is ready to be saved as JSON. The caller
    should save it safely (see write_atomically).
    """
    url = url_for_schooljaar(schooljaar)
    html = fetch_html(url, timeout=timeout)
    result = parse_schooljaar_html(html, schooljaar)
    ok, msg = validate_result(result, expect_schooljaar=schooljaar)
    if not ok:
        raise ValueError(f"Validation failed for {schooljaar}: {msg}")
    return result


def fetch_and_parse_multi(
    schooljaren: list[str],
    *,
    timeout: float = 30.0,
) -> tuple[dict[str, VakantiesResult], list[tuple[str, str]]]:
    """Download and read a list of school years, each on its own.

    Returns:

        successes -- {schooljaar: VakantiesResult} for the years that were
                     downloaded, read and checked without problems.
        failures  -- [(schooljaar, error_message), ...] for the rest.

    Each year on its own, on purpose: if rijksoverheid hasn't published
    2030-2031 yet, we still want the 4 years that DID work. The caller (the
    daemon or a web page) decides how to combine this with the earlier data,
    usually via combined_payload(..., previous=prior_data), so the failed years
    keep their earlier, good data.
    """
    successes: dict[str, VakantiesResult] = {}
    failures: list[tuple[str, str]] = []
    for sj in schooljaren:
        try:
            successes[sj] = fetch_and_parse(sj, timeout=timeout)
        except Exception as e:
            failures.append((sj, str(e)))
    return successes, failures


def write_atomically(path: str | os.PathLike, data: dict) -> None:
    """Save JSON to `path` via a temporary file and os.replace.

    This is all-or-nothing ("atomic"): we first write a temporary file next to
    the real one, and then put it in place in one step. A crash or power cut
    halfway therefore leaves either the complete old file or the complete new
    one, never half a file.

    save_json in webinterface.py does the same. It is here too, so the daemon
    can use it without having to import webinterface (and with it all of
    Flask).
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


# -- Command line (CLI)
# --------------------------------------------------------

def _cli(argv: list[str] | None = None) -> int:
    """Entry point when this file is run from the command line.

    Parses the arguments (which school years to fetch, where to write
    the output), calls the fetcher, and prints a short summary to the
    terminal. Returns an exit code: 0 = all OK, 2 = nothing fetched,
    4 = partial failure (some years succeeded, some failed).
    """
    parser = argparse.ArgumentParser(
        description=(
            "Fetch and parse Dutch school vacation data from "
            "rijksoverheid.nl. By default fetches the current schooljaar "
            "plus 4 ahead (the typical horizon rijksoverheid publishes). "
            "Useful for testing the parser before letting the daemon "
            "auto-refresh."
        ),
    )
    parser.add_argument(
        "schooljaar",
        nargs="?",
        help=(
            "Single school year as 'YYYY-YYYY' (e.g. '2025-2026'). "
            "If omitted, fetches the default 5-year window starting "
            "from today's current schooljaar. Useful when you only "
            "want to test one year's parser output."
        ),
    )
    parser.add_argument(
        "--output", "-o",
        help="Path to write the JSON. If omitted, prints to stdout (dry-run).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Force stdout output even if --output is set. Useful for diffing.",
    )
    parser.add_argument(
        "--years",
        type=int,
        default=5,
        help=(
            "How many schooljaren to fetch (default 5). Ignored if "
            "an explicit schooljaar argument is given."
        ),
    )
    parser.add_argument(
        "--merge-with",
        help=(
            "Path to an existing vakanties.json. Successful fetches "
            "overwrite that year's entry; failed fetches keep the "
            "previous data for that year (matches daemon behavior)."
        ),
    )
    args = parser.parse_args(argv)

    if args.schooljaar:
        targets = [args.schooljaar]
    else:
        targets = schooljaren_to_fetch(date.today(), count=args.years)

    successes, failures = fetch_and_parse_multi(targets)

    for sj, err in failures:
        print(f"[FAIL] {sj}: {err}", file=sys.stderr)
    for sj in successes:
        print(f"[ OK ] {sj}", file=sys.stderr)

    if not successes:
        print("No school years fetched successfully", file=sys.stderr)
        return 2

    previous = None
    if args.merge_with:
        try:
            with open(args.merge_with, "r", encoding="utf-8") as f:
                previous = migrate_legacy_format(json.load(f))
        except (FileNotFoundError, json.JSONDecodeError) as e:
            print(f"[WARN] --merge-with: {e}", file=sys.stderr)

    payload = combined_payload(successes, previous=previous)

    if args.output and not args.dry_run:
        write_atomically(args.output, payload)
        print(f"Wrote {args.output}", file=sys.stderr)
    else:
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")

    return 0 if not failures else 4


if __name__ == "__main__":
    raise SystemExit(_cli())
