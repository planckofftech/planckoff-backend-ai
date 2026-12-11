"""Does a mark on the plans stand for one door, or for a kind of door?

Two conventions, and a set uses one or the other:

  door   Every opening has its own number. The schedule has a row per door and
         each number is printed once on the plans, beside its door. Where it is
         printed twice it is still one door -- the overall plan and the enlarged
         plan both show it, or the room shares its number.

  type   The mark names a kind of door. The schedule has a row per kind, and the
         same mark is printed beside every door of that kind: seven doors
         tagged D6 are seven doors. Small jobs and metal buildings do this
         often, and it is not an edge case.

Everything downstream of the schedule -- the door count, placing doors on the
plans, matching boxes to tags -- was written for the first convention, where a
repeated mark is noise to be resolved down to one. On a type set that same
logic throws real doors away. So the convention has to be known first, and it
is measured from the set rather than assumed.

The set says which it uses in three ways, taken strongest first:

  count  The schedule prints how many doors each row stands for -- a COUNT or
         QTY column, as Revit's count schedules do. That is the set stating its
         convention outright.

  rooms  The schedule names the room on each side of most rows, FROM and TO.
         A kind of door has no single pair of rooms, so those rows are
         openings. This can only ever say "door".

  plans  Otherwise, how the schedule's marks repeat on the floor plans. Only
         the printings that are door marks count: a number under a room name is
         the room's, the top half of a detail bubble is a detail, and a keynote
         square that happens to share a digit is a keynote. The shape drawn
         around a number separates those, and the shape that carries most of
         the schedule's marks is the one this set draws its door marks in.
         Within that shape, a door-numbered set prints each mark once a sheet;
         a type-marked set prints most of them many times.

Where neither settles it the answer is undecided, and an undecided set is
treated exactly as before.
"""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from app.core import door_locator, door_reconcile, stacked_tags, wall_tags
from app.core.pdf_doc import PdfDoc, TextItem
from app.schemas import DoorRow

log = logging.getLogger(__name__)

DOOR = "door"
TYPE = "type"
UNDECIDED = ""

# A column that says how many doors a row stands for, as headed on the sheet.
# Compared with the header's letters only, so `QTY.` and `Count` both match.
_COUNT_HEADERS = {"COUNT", "QTY", "QUANTITY"}
_WHOLE_NUMBER = re.compile(r"\d{1,4}")
# A convention is a pattern across marks, so a set has to show it on several
# of them. Below this many the plans have not shown enough to learn from --
# the same floor door_locator uses before trusting a shape it has learned.
_MIN_MARKS = 3


@dataclass(slots=True)
class Convention:
    """What a mark stands for in this set, and how many doors each one is.

    `per_mark` is filled only where the set states it -- a count column. A
    type set measured from the plans leaves it empty: how many doors a mark
    stands for is then a question of which printings are doors, and that is
    the locator's to answer, not this module's.
    """

    kind: str = UNDECIDED
    per_mark: dict[str, int] = field(default_factory=dict)

    @property
    def is_type(self) -> bool:
        return self.kind == TYPE


def _letters(header: str) -> str:
    return re.sub(r"[^A-Z]", "", header.upper())


def stated_count(row: DoorRow) -> str:
    """How many doors this row stands for, where its schedule prints a count
    column (COUNT, QTY, QUANTITY) holding a whole number; else empty."""
    for key in sorted(row.extra):
        if _letters(key) in _COUNT_HEADERS:
            value = (row.extra.get(key) or "").strip()
            if _WHOLE_NUMBER.fullmatch(value):
                return value
    return ""


def stated_counts(rows: list[DoorRow]) -> dict[str, int] | None:
    """Doors per mark, where the schedule prints a count column; else None.

    The column has to be what it says: a whole number on most of the rows
    that carry a mark. A column headed COUNT that holds notes is not a count.
    """
    marked = [r for r in rows if r.door_tag.strip()]
    if not marked:
        return None
    keys = {k for r in marked for k in r.extra if _letters(k) in _COUNT_HEADERS}
    for key in sorted(keys):
        counts: dict[str, int] = {}
        for row in marked:
            value = (row.extra.get(key) or "").strip()
            if _WHOLE_NUMBER.fullmatch(value):
                tag = row.door_tag.strip()
                counts[tag] = counts.get(tag, 0) + int(value)
        if counts and len(counts) * 2 >= len({r.door_tag.strip() for r in marked}):
            return counts
    return None


def names_both_sides(rows: list[DoorRow]) -> bool:
    """Does the schedule name the room on each side of most of its doors?

    A row that says FROM RECEPTION TO EXTERIOR is one opening: a kind of door
    has no single pair of rooms. It holds only that way round -- a schedule of
    numbered doors need not name rooms at all (Durant's does not) -- so it can
    say a set numbers its doors and never that it types them. A LOCATION
    column fills `from_space` alone, and type schedules have one (Zelebrate's
    "RESTAURANT, FRONT ENTRY TO ELEV.", Storage King's "ENTRY TO BUILDING").

    Taken before the plans because the plans can be fooled where this cannot.
    Ellis County numbers its doors 1 to 22 and prints each door's hardware
    group in the box under its number; groups 8 and 13 serve five offices and
    four overhead doors, so the plans showed 8 and 13 again and again.
    """
    marked = [r for r in rows if r.door_tag.strip()]
    both = sum(1 for r in marked if r.from_space.strip() and r.to_space.strip())
    return bool(marked) and both * 2 > len(marked)


def _door_printings(doc: PdfDoc, page: int, marks: set[str],
                    avoid: list[tuple[float, float, float, float]],
                    sheet_numbers: set[str] | None) -> list[TextItem]:
    """The printings of the schedule's marks on one sheet that could be door
    marks: outside the schedule's own table, not a room's number, not the top
    of a detail bubble, not one of a strip of consecutive numbers. The same
    tests door_locator and door_reconcile apply.

    The strip matters most where marks are plain numbers. A sheet border
    numbers its grid references 1 to 35 along the top and again along the
    bottom, so every door from 1 to 22 was printed twice on Ellis County's
    floor plan before a single door tag was counted.
    """
    items = [i for i in doc.text_items(page - 1) if i.text.strip()]
    if avoid:
        items = [i for i in items
                 if not any(b[0] <= i.x0 and i.x1 <= b[2]
                            and b[1] <= i.y0 and i.y1 <= b[3] for b in avoid)]
    items = stacked_tags.join(items, marks)
    return [i for i in items
            if i.text.strip() in marks
            and not door_locator._looks_like_a_room_number(i, items, sheet_numbers)
            and not door_locator._in_a_reference_bubble(i, items, sheet_numbers)
            and not door_reconcile._in_a_numbered_run(i, items)]


def _lettering_elsewhere(doc: PdfDoc, page: int, marks: set[str]) -> bool:
    """Does this sheet print the schedule's marks where its text cannot see?

    A CAD export that draws its lettering as strokes can carry the words a
    second time, as AutoCAD SHX Text annotations. Where those print a mark
    more often than the text layer does, the text layer holds only part of the
    sheet, and the repeats a type-marked sheet would show are in the part
    missing. Storage King's BLDG. X FLOOR PLAN prints entry door 1 eleven
    times; its text layer carries one of them, and measured from that alone
    it read as a sheet of numbered doors.

    Compared, not merely detected: once those annotations are read as text the
    two counts agree and the sheet is measured like any other.
    """
    try:
        annots = list(doc.doc[page - 1].annots() or [])
    except Exception:  # noqa: BLE001 - a page whose annotations will not read
        return False
    shx: Counter[str] = Counter()
    for annot in annots:
        info = annot.info or {}
        if "SHX" not in (info.get("title") or "") + (info.get("subject") or ""):
            continue
        text = (info.get("content") or "").strip()
        if text in marks:
            shx[text] += 1
    if not shx:
        return False
    # Every printing the text layer has, room numbers and all: the annotations
    # carry those too.
    as_text = Counter(i.text.strip() for i in doc.text_items(page - 1))
    return any(n > as_text[mark] for mark, n in shx.items())


def _shape(doc: PdfDoc, page: int, item: TextItem) -> str:
    try:
        return wall_tags.enclosure_shape(doc, page, item.cx, item.cy,
                                         item.y1 - item.y0)
    except Exception:  # noqa: BLE001 - a mark we cannot read is drawn bare
        return ""


def measured_from_plans(doc: PdfDoc, marks: set[str], pages: list[int],
                        avoid: dict[int, list[tuple[float, float, float, float]]]
                        | None = None,
                        sheet_numbers: set[str] | None = None) -> str:
    """DOOR, TYPE or UNDECIDED, from how the marks repeat on these sheets."""
    if len(marks) < _MIN_MARKS:
        return UNDECIDED
    # shape -> (page, mark) -> printings
    seen: dict[str, Counter[tuple[int, str]]] = defaultdict(Counter)
    for page in pages:
        if _lettering_elsewhere(doc, page, marks):
            continue
        for item in _door_printings(doc, page, marks, (avoid or {}).get(page, []),
                                    sheet_numbers):
            seen[_shape(doc, page, item)][(page, item.text.strip())] += 1
    if not seen:
        return UNDECIDED

    def verdict(printed: Counter[tuple[int, str]]) -> str:
        repeated = sum(1 for n in printed.values() if n >= 2)
        return TYPE if repeated * 2 > len(printed) else DOOR

    # The shape this set draws its door marks in is the one that carries most
    # of the schedule's marks. A keynote square or a grid bubble shares a few
    # digits with the schedule by accident; the door mark carries the schedule.
    coverage = {shape: len({mark for _p, mark in printed})
                for shape, printed in seen.items()}
    widest = max(coverage.values())
    if widest < _MIN_MARKS:
        return UNDECIDED
    verdicts = {verdict(seen[shape]) for shape, n in coverage.items() if n == widest}
    # Two shapes carry the schedule equally and disagree about it: the plans
    # have not said which they are.
    return verdicts.pop() if len(verdicts) == 1 else UNDECIDED


def _prints_marks(doc: PdfDoc, page: int, marks: set[str]) -> bool:
    """Does this sheet print any of the marks, as text or as SHX lettering?"""
    if any(i.text.strip() in marks for i in doc.text_items(page - 1)):
        return True
    try:
        return any((a.info.get("content") or "").strip() in marks
                   for a in (doc.doc[page - 1].annots() or []))
    except Exception:  # noqa: BLE001 - a page whose annotations will not read
        return False


def pages_to_measure(doc: PdfDoc, titled: list, schedule_page: int,
                     marks: set[str]) -> list[int]:
    """The sheets whose marks say what a mark stands for.

    The floor plans, by their titles -- not whichever sheets the door numbers
    happen to be printed on. An elevations sheet draws each door once per
    elevation it appears in, so a numbered door is printed there twice:
    Durant's BL-07 shows 101, 102, 102B and 102C each twice and read as a set
    of door types. And the sheets carrying the numbers as text can be the
    wrong ones entirely: Storage King's floor plans letter theirs as linework,
    and the sheet found carrying them as text was the site plan.

    Only where no titled floor plan prints a mark, the schedule's own sheet: a
    small set draws its plan beside its schedule, and Durant's only floor plan
    is on its schedule sheet, titled ARCHITECTURAL DRAWINGS. Not otherwise,
    because the schedule's own column of marks prints each one exactly once,
    and wherever blanking out the table misses part of it -- it missed
    Storage King's -- that column votes for numbered doors.
    """
    plans = [s.page for s in titled if _prints_marks(doc, s.page, marks)]
    if plans:
        return sorted(set(plans))
    return [schedule_page] if schedule_page else []


def decide(doc: PdfDoc, rows: list[DoorRow], pages: list[int],
           avoid: dict[int, list[tuple[float, float, float, float]]] | None = None,
           sheet_numbers: set[str] | None = None) -> Convention:
    """What a mark stands for in this set. See the module docstring."""
    counts = stated_counts(rows)
    if counts is not None:
        kind = TYPE if any(n > 1 for n in counts.values()) else DOOR
        convention = Convention(kind, counts if kind == TYPE else {})
    elif names_both_sides(rows):
        convention = Convention(DOOR)
    else:
        marks = {r.door_tag.strip() for r in rows if r.door_tag.strip()}
        convention = Convention(measured_from_plans(doc, marks, pages, avoid,
                                                    sheet_numbers))
    # The outcome only: how it was reached is not for the log.
    log.info("mark_convention: %s", convention.kind or "undecided")
    return convention


# --------------------------------------------------------------------------- #
# which sheets a type set's doors are counted on
# --------------------------------------------------------------------------- #

# How much of a sheet's type marks must be beyond what the counted sheets
# already print before it is another part of the building. Lower than
# the half that settles it for numbered doors (plan_pipeline), because a type mark is shared by every part of a
# building that has that kind of door. Measured on American Bolt: its
# redraws -- partial, finish, life-safety and door plans -- print at most 1
# in 10 beyond Building 1's plan, Building 2's plan 7 in 16.
_NEW_PART_SHARE = 0.25
# And over more than one mark. A sheet whose surplus is a single mark is
# printing that mark for some other reason: the same set's life-safety plan
# prints "1" four times and nothing else.
_NEW_PART_MARKS = 2


def redraws(printed: dict[int, Counter], level_of: dict[int, str]
            ) -> dict[int, int]:
    """The sheets that redraw a part of the building another sheet counts:
    {redraw page: the page that counts its doors}. Every other page in
    `printed` is counted.

    `printed` is how many times each sheet prints each mark at a door. Sheets
    are taken most printings first, the plan before its pieces. A sheet whose
    printings the counted sheets already hold -- no more of each mark than
    they print -- is a redraw; one printing enough more is another part of
    the building. A sheet naming a storey no counted sheet names is another
    storey and is counted whatever it prints.

    On counts alone, so it is asked the same way of a fresh read and of the
    boxes stored after a person removed a sheet.
    """
    counted: list[int] = []
    repeat_of: dict[int, int] = {}
    for page in sorted(printed, key=lambda p: (-sum(printed[p].values()), p)):
        level = level_of.get(page, "")
        # Only a counted sheet of the same storey, or of no named storey, can
        # already hold this sheet's doors.
        alike = [p for p in counted
                 if not level or not level_of.get(p, "")
                 or level_of.get(p, "") == level]
        if alike:
            held: Counter = Counter()
            for p in alike:
                held |= printed[p]
            mine = printed[page]
            more = {m: n - held[m] for m, n in mine.items() if n > held[m]}
            if (sum(more.values()) < sum(mine.values()) * _NEW_PART_SHARE
                    or len(more) < _NEW_PART_MARKS):
                repeat_of[page] = max(alike, key=lambda p: (
                    sum((printed[p] & mine).values()), -p))
                continue
        counted.append(page)
    return repeat_of
