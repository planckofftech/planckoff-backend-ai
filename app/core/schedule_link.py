"""Which set's schedule a set of drawings belongs to, when it has none itself.

TRWD's job is two volumes, one per site. Volume I has RC1's plans and the only
door schedule, A-601, which lists both sites' doors: DA-100A.. for RC1 and
DB-100A.. for CC1. Volume II has CC1's plans and no schedule. Its doors are
Volume I's -- and the drawings say so themselves: DB-100A to DB-101B are
printed on its floor plan, and on nothing of Volume I's but the schedule.

So a set of drawings is matched to the set in the same job whose door numbers
it prints. Only one clear answer is taken: enough of one set's doors, and far
more than any other set's. Spears Crossing's three buildings all number their
doors E01, N01, S01, and drawings printing those match all three equally --
which is no answer, and nothing is linked.

Only door numbers that could be nothing else count. 01, 12, E05 and 101 are
printed on any set of drawings -- grid lines, details, panels, rooms -- and a
set numbering its doors that way would match every drawing in the job. Such a
job's drawings are linked by a person instead.
"""

from __future__ import annotations

import re
from pathlib import Path

import fitz

# The fewest of a set's doors the drawings must print to be its drawings.
_MIN_DOORS = 3
# How many times more of its doors than any other set's.
_AHEAD = 2.0
# A word as a door number is printed: letters, digits, and the joins inside
# one -- DB-100A, 1.02, A101.
_WORD = re.compile(r"[A-Z0-9][A-Z0-9.\-]*[A-Z0-9]|[A-Z0-9]", re.I)
# The fewest letters and digits a door number needs to count.
_MIN_CHARS = 4


def _distinctive(tag: str) -> bool:
    """A door number not likely printed for any other reason: four letters
    or digits or more, mixing letters with digits or joined by a dash or dot
    -- DB-100A, A101, 2-101 -- not 01, E05, 101 or 1001."""
    chars = [c for c in tag if c.isalnum()]
    if len(chars) < _MIN_CHARS:
        return False
    mixed = any(c.isalpha() for c in chars) and any(c.isdigit() for c in chars)
    return mixed or "-" in tag or "." in tag


def printed_words(path: str | Path) -> set[str]:
    """Every word printed as text anywhere in the file, upper case."""
    words: set[str] = set()
    try:
        doc = fitz.open(path)
    except Exception:  # noqa: BLE001 - an unreadable file prints nothing
        return words
    try:
        for page in doc:
            try:
                text = page.get_text()
            except Exception:  # noqa: BLE001 - one bad page decides nothing
                continue
            words.update(w.upper() for w in _WORD.findall(text))
    finally:
        doc.close()
    return words


def best_schedule(words: set[str], schedules: dict[str, set[str]]) -> str:
    """The id of the set whose doors these words print, or '' if none clearly.

    `schedules` is each candidate set's id and its door numbers.
    """
    shown = {sid: len({t.upper() for t in tags if t and _distinctive(t)} & words)
             for sid, tags in schedules.items()}
    if not shown:
        return ""
    ranked = sorted(shown.items(), key=lambda kv: kv[1], reverse=True)
    best, count = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0
    if count < _MIN_DOORS or count <= _AHEAD * runner_up:
        return ""
    return best
