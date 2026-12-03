"""Which building a drawing set is for, when the job has several.

A job of three warehouses arrives as three files, one per building, and each
numbers its doors the way the others do: Spears Crossing's three sets all start
at E01, and Hardin-Wilmeth's two both run 01 to 20. Read one file at a time
nothing clashes. Listed together across the job, door 01 is two doors with
nothing to say which is which. So each set carries the building it is for.

The title block says so on every sheet -- "BUILDING 1 OF 3", "HARDIN-WILMETH
COMMONS BUILDING 1", "WYLIE TECH PARK BUILDING 'A'" -- and it is the
architect's word, so it is read first. A building named on only a few sheets
is not the set's own: a combined set binds in the civil drawings for the whole
site, and those name every building. Only a building named on a large share of
the sheets, and far more often than any other, is taken.

The file name is the fallback, for a set whose sheets carry no text: "BUILDING
1_COMBINED.pdf", "Bldg 2.pdf", "Flex Building A".

Nothing is guessed. A set that names no building, or two equally, is left
unlabelled and a person can name it. Most jobs are one building, and an empty
label is the right answer for them.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import fitz

# "BUILDING 1", "BLDG. 2", "BUILDING 'A'", "BUILDING NO. 3". The word in any
# case; the name itself one capital letter or a number, standing alone -- so
# "BUILDING ADDITION", "BUILDING AND" and "BUILDING CC1" name nothing.
#
# Not when a comma follows: that is a street address, and the architect's own
# is in every title block. "1401 E 6TH STREET BUILDING 1, SUITE 500" labelled
# a one-building office job Building 1, and "The Marine Building 180, 355
# Burrard St." an optometrist's fit-out Building 180.
#
# Nor when the name runs straight into more of a word: "1-STORY WOOD BUILDING
# 1-STORY" on a civil survey, "METAL BLDG A.F.F." on a site plan. Nor beside a
# drawing's scale: "SOLIDS SEPARATION BUILDING N 1/16" = 1'-0"" is the north
# arrow's N, and "BUILDING 1/4"" the scale itself.
_IN_TEXT = re.compile(
    r"\b(?i:BUILDING|BLDG\.?)\s+(?i:NO\.?\s*|#\s*)?[\"'‘’“”]?"
    r"([A-Z]|\d{1,3})[\"'‘’“”]?(?![A-Za-z0-9])(?![-./][A-Za-z0-9])(?!\s*,)"
    r"(?!\s+\d+/\d+\s*[\"”])")
# An address written without that comma: the building comes after the street,
# or a suite comes after the building. "2525 W. Anderson Ln. Bldg. 1 Suite
# #125", "925 S Capital of Texas Hwy Bldg. A - Ste. 200", "728 NORTHWESTERN
# AVENUE, BLDG. A AUSTIN, TX 78702". A city and ZIP after the building is not
# enough: the set's own title block reads "SPEARS CROSSING BUILDING 1 2502
# SPEARS RD HOUSTON, TX 77067".
_STREET_BEFORE = re.compile(
    r"(?i)\b(?:ST|STREET|AVE|AVENUE|RD|ROAD|HWY|HIGHWAY|BLVD|BOULEVARD|LN|LANE|DR|"
    r"DRIVE|PKWY|PARKWAY|WAY|FWY|FREEWAY|PIKE|TRAIL|CT|COURT)\b\.?,?\s*$")
_ADDRESS_AFTER = re.compile(r"(?i)^[^A-Za-z0-9]{0,4}(?:SUITE|STE)\b")
# The same in a file name, where words are joined by anything: "BUILDING 1_",
# "Bldg-2", "Building_A", "Bldg3". Not "Building_Addition", and not the S of
# "Bldgs 8 & 9".
_IN_NAME = re.compile(
    r"(?i)(?<![A-Za-z])(?:BUILDING|BLDG)(?:[\s_.\-]+|(?=\d))[\"']?([A-Z]|\d{1,3})"
    r"(?![A-Za-z0-9])")
# How many sheets to read. Evenly spread, so a combined set's bound-in civil
# part cannot be the whole sample.
_SAMPLE = 40
# The share of sheets that must name the building. A title block is on every
# sheet of the architect's part; Spears Crossing's is two thirds of its file,
# the rest being the site's civil set.
_SHARE = 0.4
# How many times more sheets than any other building it must be named on.
_AHEAD = 2.0


def read(path: str | Path, filename: str = "") -> str:
    """The building this set is for -- 'Building 1', 'Building A' -- or ''."""
    return from_sheets(path) or from_filename(filename or Path(path).name)


def from_sheets(path: str | Path) -> str:
    """The building the set's own sheets name, or '' if they do not agree."""
    try:
        doc = fitz.open(path)
    except Exception:  # noqa: BLE001 - an unreadable file names nothing
        return ""
    try:
        total = doc.page_count
        if total == 0:
            return ""
        step = max(1, total / _SAMPLE)
        pages = sorted({min(total - 1, int(k * step)) for k in range(min(total, _SAMPLE))})
        named: Counter[str] = Counter()
        for index in pages:
            try:
                text = doc[index].get_text()
            except Exception:  # noqa: BLE001 - one bad page decides nothing
                continue
            text = re.sub(r"\s+", " ", text)
            named.update({_name(m.group(1)) for m in _IN_TEXT.finditer(text)
                          if not _is_address(text, m)})
    finally:
        doc.close()
    if not named:
        return ""
    (best, count), *rest = named.most_common()
    runner_up = rest[0][1] if rest else 0
    if count < max(2, _SHARE * len(pages)) or count <= _AHEAD * runner_up:
        return ""
    return _label(best)


def _is_address(text: str, match: re.Match) -> bool:
    """Whether this 'BUILDING X' is part of a street address."""
    before = text[max(0, match.start() - 30):match.start()]
    after = text[match.end():match.end() + 60]
    return bool(_STREET_BEFORE.search(before) or _ADDRESS_AFTER.search(after))


def from_filename(filename: str) -> str:
    """The building a file name gives, or '' if it gives none or several."""
    found = {_name(m) for m in _IN_NAME.findall(Path(filename).stem)}
    return _label(found.pop()) if len(found) == 1 else ""


# A schedule's sub-heading that names a building: "RC1 - ELECTRICAL BUILDING",
# "BLDG B - LEVEL 1". Not "LEVEL 2", "GARAGE" or "UNITS", which name a part of
# one building.
_NAMES_A_BUILDING = re.compile(r"(?i)\b(?:BUILDING|BLDG)\b")


def from_level(level: str) -> str:
    """The building a door's level names, as printed, or '' if it names none."""
    level = " ".join(level.split())
    return level if _NAMES_A_BUILDING.search(level) else ""


def _name(raw: str) -> str:
    """'01' and '1' are one building; 'a' and 'A' are one building."""
    return str(int(raw)) if raw.isdigit() else raw.upper()


def _label(name: str) -> str:
    return f"Building {name}"
