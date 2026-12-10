"""Door lists that are not tables: a mark and its description, under a heading.

Most sets schedule their doors in a table, one column per fact. Some never
draw one. They print a list instead, and the schedule finder -- which looks
for a row of column headings over a run of door numbers -- rightly finds no
table there. Two layouts, both seen on sets that came in:

  list        Hayden: under DOOR SCHEDULE, a column of marks 1 to 15, each
              with its description beside it -- "PAIR 36/84 1/2" TEMPERED
              GLASS & ALUM. FRAME, C/W PATCH DOOR RAILS ..." -- down to the
              next heading, ROOF NOTES.
  elevations  SynergenX: under DOOR & WINDOW TYPES, each kind of door drawn
              in elevation, TYPE over its mark (A, B, C, A1), the description
              under the drawing.

Either way the list names kinds of door, and each mark is a door row: the mark
as the door number and the type, the description as printed, and what the
description plainly states -- a size written 36/84, PAIR, a fire rating. What
it does not state stays empty. These come back unsure: a list is weaker
evidence than a table, and the result says so.
"""

from __future__ import annotations

import logging
import re
from statistics import median

from app.core.dimensions import feet_inches
from app.core.extractor import PageExtraction
from app.core.pdf_doc import PdfDoc, TextItem
from app.schemas import DoorRow, ExtractionMethod

log = logging.getLogger(__name__)

# A heading over a door list: DOOR SCHEDULE, DOOR TYPES, DOOR & WINDOW TYPES,
# DOOR LEGEND. Short, because a note that says "SEE DOOR SCHEDULE" is not one.
_HEADING = re.compile(r"\bDOORS?\b.*\b(SCHEDULE|TYPES?|LEGEND)\b")
_HEADING_WORDS = 6
# What a heading is not, though it says DOOR and TYPE: the hardware and the
# notes about the doors.
_NOT_A_LIST = re.compile(r"\b(NOTES?|HARDWARE|HDWR|FRAME TYPES?)\b")
# A mark: 1, 12, A, A1, D6, 101A. Short, and nothing else in the item.
_MARK = re.compile(r"[A-Z]{0,2}\d{1,3}[A-Z]?|[A-Z]\d?")
# "TYPE" over its mark, in an elevation legend.
_TYPE_WORD = re.compile(r"TYPE:?")
# How many marks make a list. Two marks under a heading could be anything.
_MIN_MARKS = 3
# A list's marks stand in one column: their left edges within this many of
# their own height of each other.
_SAME_COLUMN = 1.5
# A list ends where a gap between marks is this many times the usual gap.
_GAP = 3.0
# The size a door is written in a description: 36/84, in inches.
_SIZE = re.compile(r"\b(\d{2})\s*/\s*(\d{2,3})\b")
_RATING = re.compile(r"\b(\d{1,3})\s*(MIN|HR)\.?\b")


def _is_heading(item: TextItem) -> bool:
    text = item.text.upper()
    return (len(text.split()) <= _HEADING_WORDS and bool(_HEADING.search(text))
            and not _NOT_A_LIST.search(text))


def _is_mark(item: TextItem) -> bool:
    return bool(_MARK.fullmatch(item.text.strip().upper()))


def _row(mark: str, description: str) -> DoorRow:
    """A door row for one mark, from what its description plainly says."""
    row = DoorRow(door_tag=mark, door_type=mark, comments=description)
    size = _SIZE.search(description)
    if size:
        width, height = int(size.group(1)), int(size.group(2))
        # A pair is the size of one leaf, twice -- written as the schedule
        # writes a pair, so the plan audit draws it two leaves wide.
        pair = re.search(r"\bPAIR\b", description.upper())
        row.door_width = (f"(2){feet_inches(width / 12)}" if pair
                          else feet_inches(width / 12))
        row.door_height = feet_inches(height / 12)
    rating = _RATING.search(description.upper())
    if rating:
        row.fire_rating = f"{rating.group(1)} {rating.group(2)}"
    return row


def _beside(mark: TextItem, items: list[TextItem]) -> list[TextItem]:
    """What is printed to the right of a mark, on its row, nearest first."""
    height = mark.y1 - mark.y0
    right = [i for i in items if i is not mark and i.x0 >= mark.x1 - 1
             and i.x0 - mark.x1 <= 4 * height
             and i.y0 - height <= mark.cy <= i.y1 + height
             and len(i.text) > len(mark.text) and not _is_mark(i)]
    return sorted(right, key=lambda i: (abs(i.cy - mark.cy), i.x0))


def _as_list(heading: TextItem, items: list[TextItem]) -> list[DoorRow]:
    """Marks down a column under the heading, each with its description."""
    below = [i for i in items if i.y0 > heading.y0 and _is_mark(i)
             and heading.x0 - 4 * (heading.y1 - heading.y0) <= i.x0 <= heading.x1]
    if len(below) < _MIN_MARKS:
        return []
    below.sort(key=lambda i: i.y0)
    # The column the first marks under the heading stand in.
    first = below[0]
    column = [i for i in below
              if abs(i.x0 - first.x0) <= _SAME_COLUMN * (first.y1 - first.y0)]
    # One form of mark, the one most of the column has. Hayden's list of 1 to
    # 15 has a lone R beside four of them: the last letter of a description
    # that wrapped, not a mark.
    numbered = [i for i in column if any(c.isdigit() for c in i.text)]
    lettered = [i for i in column if i not in numbered]
    column = numbered if len(numbered) >= len(lettered) else lettered
    if len(column) < _MIN_MARKS:
        return []
    # Down to the first gap far wider than the list's own spacing.
    gaps = [b.y0 - a.y0 for a, b in zip(column, column[1:])]
    usual = median(gaps) if gaps else 0.0
    kept = column[:1]
    for mark, gap in zip(column[1:], gaps):
        if usual and gap > _GAP * usual:
            break
        kept.append(mark)
    # The descriptions start in one column too. Where a row offers more than
    # one piece of text, the one in that column is the description: beside
    # Hayden's mark 7 the tail of mark 6's wrapped description, "R, WITH
    # CLOSURE", stands nearer the mark than mark 7's own words do.
    offered = [(mark, _beside(mark, items)) for mark in kept]
    starts = [near[0].x0 for _mark, near in offered if near]
    if not starts:
        return []
    column_x = median(starts)
    rows: list[DoorRow] = []
    for mark, near in offered:
        if near:
            text = min(near, key=lambda i: (round(abs(i.x0 - column_x) / 4),
                                            abs(i.cy - mark.cy)))
            rows.append(_row(mark.text.strip(), text.text.strip()))
    return rows


def _as_elevations(heading: TextItem, items: list[TextItem]) -> list[DoorRow]:
    """TYPE over a mark, under the heading; the description under the mark."""
    reach = heading.x1 - heading.x0
    rows: list[DoorRow] = []
    for word in items:
        if not (_TYPE_WORD.fullmatch(word.text.strip().upper())
                and word.y0 >= heading.y0
                and heading.x0 - reach <= word.cx <= heading.x1 + reach):
            continue
        height = word.y1 - word.y0
        under = [i for i in items if _is_mark(i)
                 and abs(i.cx - word.cx) <= word.x1 - word.x0
                 and 0 < i.y0 - word.y0 <= 2.5 * height]
        if not under:
            continue
        mark = min(under, key=lambda i: i.y0)
        notes = [i for i in items if i is not mark and len(i.text) > 12
                 and 0 <= i.y0 - mark.y1 <= 4 * height
                 and i.x0 - height <= mark.cx <= i.x1 + height]
        text = min(notes, key=lambda i: i.y0).text.strip() if notes else ""
        rows.append(_row(mark.text.strip(), text))
    return rows


def _on_page(items: list[TextItem]) -> tuple[list[DoorRow], str]:
    """The door list on a page, and the heading it stands under."""
    for heading in sorted((i for i in items if _is_heading(i)), key=lambda i: i.y0):
        for read in (_as_list, _as_elevations):
            rows = read(heading, items)
            marks = [r.door_tag for r in rows]
            if len(set(marks)) >= _MIN_MARKS and len(set(marks)) == len(marks):
                return rows, heading.text.strip()
    return [], ""


def find(doc: PdfDoc, pages: list[int] | None = None) -> list[PageExtraction]:
    """Every door list in the set, read as door rows. One page's list each.

    `pages` are 1-based; every page where not given."""
    out: list[PageExtraction] = []
    seen: list[list[tuple[str, str]]] = []
    for page in pages or range(1, doc.page_count + 1):
        # A heading and its marks with their descriptions, at the least. Counted
        # when the schedule was searched for, so a scanned page -- all 54 of
        # Concentra's -- costs nothing here.
        if doc.span_count(page - 1) < 1 + 2 * _MIN_MARKS:
            continue
        items = [i for i in doc.text_items(page - 1) if i.text.strip()]
        rows, title = _on_page(items)
        if not rows:
            continue
        # The same list printed again on the next sheet -- Hayden carries it on
        # three -- is one list. Same marks, same words.
        listed = sorted((r.door_tag, r.comments) for r in rows)
        if listed in seen:
            continue
        seen.append(listed)
        out.append(PageExtraction(
            page=page, method=ExtractionMethod.DETERMINISTIC_LEGEND,
            headers=["MARK", "DESCRIPTION"], rows=rows,
            warnings=["This set lists its doors by kind rather than in a "
                      "schedule table. Each kind's description is as printed; "
                      "check the sizes and ratings read from it."],
            title=title, mapped=["door_tag", "comments"]))
        log.info("door_legend: page %d lists %d kind(s) of door", page, len(rows))
    return out
