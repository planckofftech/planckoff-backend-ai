"""Phase 2a -- find the table's bounds and its column geometry.

The sheet holds three things side by side: a hardware schedule on the left, the
door schedule in the middle, a title block on the right. "The page" is not "the
table", so locating horizontal bounds is a required step.

Two strategies, tried in order:

  ruled   -- take the column and row boundaries straight from the page's vector
             rulings. Exact, and it makes wrapped cells a non-problem: a cell
             that spills onto a second line is still inside the same ruled box.
  banded  -- no usable rulings, so infer columns by clustering the x of the
             left-aligned data. Deliberately NOT from header x: headers are
             centre-aligned and "Comments" sits 105 pt right of its own data,
             so both nearest-header and header-midpoint mapping put comments in
             the wrong column.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from app.core.pdf_doc import Rulings, Segment, TextItem, upright

# Two rulings this close are the same line drawn twice.
_MERGE_TOL = 4.0
# A horizontal ruling must cover this fraction of the table width to be a row line.
_ROW_LINE_COVERAGE = 0.70
# A vertical ruling must cover this fraction of the header band to be a column
# line. Header text often overflows its ruled cell, so demanding most of the
# text's height rejects real grids: on one sheet the column rules covered 5.9 of
# an 11.1 pt header and every one of them was discarded.
_COL_LINE_COVERAGE = 0.45
# A vertical running through this share of the table's rows is a column rule
# even where it does not cross the heading (a group band sits over it). Near
# the whole height, so a divider inside one row cannot qualify.
_BODY_COL_COVERAGE = 0.90
# Header cells sit within this many pt of the detected header baseline.
_HEADER_BAND = 6.0
# Consecutive header cells further apart than this belong to different tables.
_MAX_COL_GAP = 320.0
# A neighbouring cell is part of the run if its gap is within this multiple of
# the run's typical gap.
_GAP_TOLERANCE = 4.0
# ...but never be stricter than this, or wide columns split a legitimate table.
_MIN_COL_GAP = 60.0
# Data x-positions within this are the same left-aligned column.
_DATA_X_TOL = 6.0
# A ruled row band taller than this multiple of the median is the end of the table.
_ROW_GAP_FACTOR = 3.0
# How far above the grid to look for a caption that is not ruled in (pt).
_FLOATING_TITLE_GAP = 34.0
# How near the tag column an item must start to count as a door number, and how
# many tagless rows may trail the last tagged one (a wrap, or an unnumbered
# opening) before the table is treated as finished.
_TAG_COLUMN_TOL = 14.0
# Zero, deliberately: in ruled mode a wrapped cell shares its row's box, so a
# tagless row at the *end* is the next table's caption, not more of this one.
_TAGLESS_TAIL = 0
# A door number printed with a space between its letters and its number.
_SPACED_TAG = re.compile(r"^[A-Z]{1,3} \d{1,4}[A-Z]?$", re.IGNORECASE)
# One printed line of headings shares a baseline this closely.
_HEADING_BASELINE_TOL = 3.0
# Heading rows that may sit above the sub-heading row before we stop climbing.
_MAX_HEADING_ROWS = 2
# A heading line names this many columns at least; fewer is a caption.
_MIN_HEADING_CELLS = 3
# ...and sits no further above the row beneath it than this (pt).
_HEADING_STACK_GAP = 20.0
# A heading is a label, not a sentence -- the same bound the page finder uses.
_MAX_HEADING_CELL = 32
# Row rules below the header that get a say in where the table's edges are,
# and how many of them must agree before we believe it.
_SPAN_WINDOW_ROWS = 8
_MIN_AGREEING_ROWS = 3
# How far above the headings the caption band may start, how many ruled strips
# to climb to reach it, and how much text it may hold before it is a table.
_MAX_CAPTION_BAND = 60.0
_MAX_CAPTION_RULES = 3
_MAX_CAPTION_CELLS = 6


@dataclass(slots=True)
class TableGrid:
    mode: str  # "ruled" | "banded" | "aligned"
    left: float
    right: float
    header_top: float
    header_bottom: float
    col_bounds: list[float]  # len == n_cols + 1
    row_bounds: list[float] = field(default_factory=list)  # ruled mode only
    warnings: list[str] = field(default_factory=list)
    # Aligned mode: where each column's values stand, and the last row's foot.
    spans: list[tuple[float, float]] = field(default_factory=list)
    bottom: float | None = None

    @property
    def n_cols(self) -> int:
        return len(self.col_bounds) - 1

    def column_of(self, x: float) -> int | None:
        """Index of the column band containing x, or None if outside."""
        if x < self.col_bounds[0] or x >= self.col_bounds[-1]:
            return None
        lo, hi = 0, self.n_cols - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if x < self.col_bounds[mid]:
                hi = mid - 1
            elif x >= self.col_bounds[mid + 1]:
                lo = mid + 1
            else:
                return mid
        return None


class TableNotFoundError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# ruling helpers
# --------------------------------------------------------------------------- #

def _group_by_pos(segments: list[Segment], tol: float) -> list[tuple[float, list[Segment]]]:
    """Collapse segments onto shared positions, merging near-identical lines."""
    if not segments:
        return []
    ordered = sorted(segments, key=lambda s: s.pos)
    groups: list[tuple[float, list[Segment]]] = []
    bucket = [ordered[0]]
    for seg in ordered[1:]:
        if seg.pos - bucket[0].pos <= tol:
            bucket.append(seg)
        else:
            groups.append((sum(s.pos for s in bucket) / len(bucket), bucket))
            bucket = [seg]
    groups.append((sum(s.pos for s in bucket) / len(bucket), bucket))
    return groups


def _coverage(segments: list[Segment], lo: float, hi: float) -> float:
    """Length of [lo, hi] covered by the union of these segments.

    Union, not sum: rulings are routinely drawn as many short strokes, and
    summing them would let a densely hatched region masquerade as a long line.
    """
    spans = sorted(
        (max(s.start, lo), min(s.end, hi)) for s in segments if s.end > lo and s.start < hi
    )
    total, cursor = 0.0, lo
    for start, end in spans:
        if end <= cursor:
            continue
        total += end - max(start, cursor)
        cursor = max(cursor, end)
    return total


def _runs(segments: list[Segment], tol: float) -> list[list[float]]:
    """Merge segments into maximal touching runs.

    A ruling is routinely drawn one segment per cell, so a row's real extent is
    the chain of segments that touch, not any single segment.
    """
    out: list[list[float]] = []
    for start, end in sorted((s.start, s.end) for s in segments):
        if out and start <= out[-1][1] + tol:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return out


def _row_rule_span(horizontal: list[Segment], seed_x: float,
                   header_bottom: float) -> tuple[float, float] | None:
    """The table's left and right edge, measured from its own row rules.

    The header run cannot give this. Where a heading spans both rows of a
    stacked header -- REMARKS, DETAIL, the row-number column -- it sits on
    neither baseline, so it is not in the run, and bounds taken from the run
    stopped short of the table's own edges: on seven real sheets the last
    columns were outside the box and missing from the rows.

    The row rules have no such gap; every data row runs the full width. Take
    the run through the door-number column and the extent most of the first few
    rows agree on.

    The first few, rather than all of them: a second table below -- a hardware
    schedule, typically -- sits in the same columns, and being the longer of
    the two it wins any vote over the whole page. On one sheet that moved the
    table's left edge 280 pt inward and cost it four columns.

    Most of them, rather than all: one sheet draws a longer rule across the
    second row of the table, so demanding an unbroken run from the first row
    found nothing at all and the table lost its COMMENTS column.
    """
    hits: list[tuple[float, float]] = []
    for pos, segs in _group_by_pos(horizontal, _MERGE_TOL):
        if pos <= header_bottom - _MERGE_TOL:
            continue
        for start, end in _runs(segs, _MERGE_TOL):
            if start - _MERGE_TOL <= seed_x <= end + _MERGE_TOL and end - start > 50:
                # Quantise, or a half-point of drawing jitter breaks the streak.
                hits.append((round(start / 2) * 2.0, round(end / 2) * 2.0))
                break

    if not hits:
        return None
    # Counter keeps insertion order on ties, so the row nearest the header wins
    # when two tables each contribute half the window.
    span, count = Counter(hits[:_SPAN_WINDOW_ROWS]).most_common(1)[0]
    return span if count >= _MIN_AGREEING_ROWS else None


def _dedupe(values: list[float], tol: float) -> list[float]:
    out: list[float] = []
    for v in sorted(values):
        if not out or v - out[-1] > tol:
            out.append(v)
    return out


# --------------------------------------------------------------------------- #
# header row
# --------------------------------------------------------------------------- #

def header_items(items: list[TextItem], header_y: float, tag_x: float) -> list[TextItem]:
    """The header cells belonging to *this* table, left to right.

    Restricted to the run of cells containing the tag column, so a header-shaped
    band elsewhere on the sheet cannot widen the table.
    """
    band = sorted(
        (i for i in upright(items)
         if abs(i.y0 - header_y) <= _HEADER_BAND),
        key=lambda i: i.x0,
    )
    if not band:
        raise TableNotFoundError("no header cells at the detected header line")

    anchor = min(range(len(band)), key=lambda k: abs(band[k].x0 - tag_x))

    # A fixed gap cannot separate "next column" from "unrelated block of notes
    # that happens to share this y". Grow the run using a gap budget derived
    # from the spacing already seen, so a run of tight columns stays tight.
    gaps = sorted(b.x0 - a.x1 for a, b in zip(band, band[1:]) if b.x0 > a.x1)
    typical = gaps[len(gaps) // 2] if gaps else _MAX_COL_GAP
    budget = min(_MAX_COL_GAP, max(typical * _GAP_TOLERANCE, _MIN_COL_GAP))

    start = anchor
    while start > 0 and band[start].x0 - band[start - 1].x1 < budget:
        start -= 1
    end = anchor
    while end + 1 < len(band) and band[end + 1].x0 - band[end].x1 < budget:
        end += 1
    run = band[start:end + 1]

    # Spacing gets the run to roughly the right place; it cannot find the seam
    # when the next schedule is printed hard against this one, because the gap
    # between the two is no wider than the gap between two of their own
    # columns. The run then walks out of one table and into the next, and the
    # header comes back "Door Number ... Comments Door Number ... Comments" --
    # a grid with two of every column, belonging to neither table.
    #
    # A schedule has exactly one column of door numbers, so a second one is
    # where the next table begins. Keep the piece holding our own tag column.
    from app.core.page_finder import split_at_table_starts

    pieces = split_at_table_starts(run) or [run]
    return min(pieces, key=lambda g: min(abs(i.x0 - tag_x) for i in g))


# --------------------------------------------------------------------------- #
# ruled mode
# --------------------------------------------------------------------------- #

def _heading_block_top(top: float, items: list[TextItem],
                       left: float, right: float) -> float:
    """Climb over the group headings stacked above the sub-heading row.

    A group heading -- DOOR above WIDTH / HEIGHT / MAT'L -- is a printed line
    of its own, and the first rule above the sub-headings is not the top of the
    header. Stopping there dropped every column headed only on the group row:
    SIGN, DETAIL and REMARKS came back as blank column names with their data
    still sitting in the table underneath.

    Climbing by printed line rather than by rule, because the two are not the
    same: one sheet rules the group row off from the sub-headings, another
    leaves group row and caption inside a single ruled band. What separates a
    heading line from a caption is that a heading line names several columns --
    a caption is one string, occasionally two with a note beside it.
    """
    above = sorted((i for i in items
                    if i.horizontal and i.cy < top
                    and left - 1 <= i.cx <= right + 1),
                   key=lambda i: -i.y0)
    for _ in range(_MAX_HEADING_ROWS):
        if not above:
            return top
        base = above[0].y0
        line = [i for i in above if base - i.y0 <= _HEADING_BASELINE_TOL]
        if (len(line) < _MIN_HEADING_CELLS
                or top - max(i.y1 for i in line) > _HEADING_STACK_GAP
                or any(len(i.text) > _MAX_HEADING_CELL for i in line)):
            return top
        top = min(i.y0 for i in line) - 2.0
        above = [i for i in above if i.y0 < base - _HEADING_BASELINE_TOL]
    return top


def _ruled_grid(headers: list[TextItem], items: list[TextItem],
                rulings: Rulings, tag_x: float) -> TableGrid | None:
    hdr_x0 = min(h.x0 for h in headers)
    hdr_x1 = max(h.x1 for h in headers)
    hdr_y0 = min(h.y0 for h in headers)
    hdr_y1 = max(h.y1 for h in headers)
    need = max((hdr_y1 - hdr_y0) * _COL_LINE_COVERAGE, 4.0)

    # Verticals that actually cross the header row -- these are column rules.
    crossing = [
        pos for pos, segs in _group_by_pos(rulings.vertical, _MERGE_TOL)
        if _coverage(segs, hdr_y0, hdr_y1) >= need
    ]
    if len(crossing) < 4:
        return None

    left = max((x for x in crossing if x <= hdr_x0 + 2), default=None)
    right = min((x for x in crossing if x >= hdr_x1 - 2), default=None)

    # Prefer the edges the row rules agree on. They both *widen* the grid --
    # picking up columns whose heading spans the stacked header rows, which the
    # header run never sees -- and *narrow* it, since the header run can reach
    # past the table into a notes block that happens to share its y.
    #
    # Taken as the edges themselves rather than snapped to the nearest column
    # rule: on one sheet the table's own right border is broken exactly where
    # the header crosses it, so it is not in `crossing` at all, and snapping
    # fell back to the next rule inward and dropped the REMARKS column.
    # Within `_MERGE_TOL` of the edge is on it. `_row_rule_span` quantises its
    # edges to even points to survive drawing jitter, which can round a
    # table's left border *past* the door numbers standing just inside it: one
    # sheet put the border at 1608 and the numbers at 1606.4, so the span it
    # had just measured was refused by 1.6 points. `left` then stayed wide
    # enough to take in the hardware schedule printed beside the table, and the
    # headings of the two fused -- "DOOR DOOR NUMBER LOCATION" -- which cost 43
    # doors their location. Its first-floor twin, drawn a shade differently,
    # was read perfectly.
    span = _row_rule_span(rulings.horizontal, tag_x, hdr_y1)
    usable = (span is not None
              and span[0] - _MERGE_TOL <= tag_x < span[1] + _MERGE_TOL
              and span[1] - span[0] >= 100)

    # ...and where the header run has left the table altogether, the row rules
    # are not merely preferred, they are all we have.
    #
    # A schedule is rarely alone on its sheet. Print a legend hard against its
    # left edge -- DOOR & FRAME LEGENDS beside a door schedule, sharing the
    # header's baseline -- and the run walks out of the table and into the
    # legend, because the gap between the two blocks is no wider than a gap
    # between two of the table's own columns. `hdr_x0` is then a legend cell,
    # no column rule stands at or left of it, and a fully ruled twelve-column
    # table was refused outright and guessed at instead: the legend arrived as
    # two extra columns on the left, which shifted every heading one place off
    # its data, so a door's width was reported as its height and its height as
    # its material.
    #
    # The row rules cannot make that mistake. They stop at the table's border,
    # a legend has none, so the span through the door-number column is the
    # table and nothing but the table. Only ever consulted where the header run
    # failed to produce an edge at all, so no sheet this already understood can
    # be changed by it.
    #
    # The same holds where the header run did produce edges but they are
    # someone else's. Two schedules printed side by side share a header
    # baseline, and the run walks from one into the other: on one sheet the
    # EXTERIOR schedule's grid began at the left edge of the UNITS schedule
    # beside it, 900 points away. Its rows were then cut by rules belonging to
    # neither table and came back as eight rows of run-together door numbers
    # -- "100 100A 103A 103B 103C" -- out of twenty-five. Where the header run
    # reaches more than a column beyond the table's own row rules, it has left
    # the table, and the row rules are the table.
    overreach = usable and (hdr_x0 < span[0] - _MAX_COL_GAP
                            or hdr_x1 > span[1] + _MAX_COL_GAP)
    if usable and (left is None or right is None
                   or span[0] <= hdr_x0 + _MAX_COL_GAP or overreach):
        left, right = span
    if left is None or right is None or right - left < 100:
        return None

    col_bounds = _dedupe(
        [left] + [x for x in crossing if left < x < right] + [right], _MERGE_TOL)
    if len(col_bounds) < 4:
        return None

    grid = TableGrid("ruled", left, right, hdr_y0, hdr_y1, col_bounds)

    # Header cells beyond the ruled bounds belong to whatever sits next to the
    # table -- a notes block sharing the header's y. Drop them rather than
    # rejecting the grid, which would fall back to guessing columns and pull
    # the notes in as data.
    inside = [h for h in headers if h.x0 >= left - 2 and h.x0 < right]
    if len(inside) < 3:
        return None

    # Every remaining header must land in its own column, or this is not our grid.
    seen: set[int] = set()
    for h in inside:
        col = grid.column_of(h.x0 if h.x0 >= left else left)
        if col is None:
            return None
        seen.add(col)
    if len(seen) < max(3, len(inside) - 2):
        return None

    # Row rules: horizontals spanning most of the table width.
    span = right - left
    row_ys = [
        pos for pos, segs in _group_by_pos(rulings.horizontal, _MERGE_TOL)
        if _coverage(segs, left, right) >= span * _ROW_LINE_COVERAGE
    ]
    row_ys = _dedupe(row_ys, _MERGE_TOL)

    header_top = max((y for y in row_ys if y <= hdr_y0 + 2), default=hdr_y0 - 2)
    header_bottom = min((y for y in row_ys if y >= hdr_y1 - 2), default=None)
    if header_bottom is None:
        return None
    header_top = _heading_block_top(header_top, items, left, right)

    below = [y for y in row_ys if y >= header_bottom - 0.5]
    if len(below) < 3:
        return None

    # Walk down until the rules stop. A sheet-wide line far below the last row
    # (a match line, a grid bubble strip) must not be swallowed as a table row.
    gaps = [b - a for a, b in zip(below, below[1:])]
    median_gap = sorted(gaps)[len(gaps) // 2]
    kept = [below[0]]
    for prev, cur in zip(below, below[1:]):
        if cur - prev > median_gap * _ROW_GAP_FACTOR:
            break
        kept.append(cur)
    if len(kept) < 3:
        return None

    grid.header_top = header_top
    grid.header_bottom = header_bottom
    grid.row_bounds = kept
    grid.col_bounds = _with_body_rules(col_bounds, rulings, left, right,
                                       kept[0], kept[-1])
    return grid


def _with_body_rules(col_bounds: list[float], rulings: Rulings, left: float,
                     right: float, body_top: float,
                     body_bottom: float) -> list[float]:
    """Add the column rules that start below a group heading.

    A stacked heading bands several columns under one name -- DOOR over TYPE,
    WIDTH, HEIGHT, THK, MATL and FINISH; SIZE over WIDTH and HEIGHT -- and the
    rules between those columns start under the band, not at the top of the
    heading. Only rules crossing the whole heading were counted, so each group
    came back as one column: one set's door width read
    "D 981 2135 -- AL INS ANOD" (type, width, height, thickness, both
    materials and the finish in one cell), another's "6'-0" 8'-0"" with no
    height, on every door.

    A rule that runs down through the rows of the table is a column rule
    whatever it does in the heading, so those are added. Only rules covering
    nearly the whole body count: a cell divider inside one row, or a line
    drawn across part of the table, is not one.
    """
    height = body_bottom - body_top
    if height <= 0:
        return col_bounds
    extra = [
        pos for pos, segs in _group_by_pos(rulings.vertical, _MERGE_TOL)
        if left + _MERGE_TOL < pos < right - _MERGE_TOL
        and _coverage(segs, body_top, body_bottom) >= height * _BODY_COL_COVERAGE
    ]
    if not extra:
        return col_bounds
    return _dedupe(col_bounds + extra, _MERGE_TOL)


# --------------------------------------------------------------------------- #
# banded mode
# --------------------------------------------------------------------------- #

def _banded_grid(headers: list[TextItem], items: list[TextItem],
                 header_y: float) -> TableGrid:
    hdr_x0 = min(h.x0 for h in headers)
    hdr_x1 = max(h.x1 for h in headers)
    hdr_y1 = max(h.y1 for h in headers)
    # Data may start left of the leftmost header (centre-aligned headers) and
    # extends to the right edge of the widest header.
    lo, hi = hdr_x0 - 60.0, hdr_x1 + 60.0

    data = [i for i in items if i.horizontal and i.y0 > hdr_y1 and lo <= i.x0 <= hi]

    clusters: list[list[float]] = []
    for x in sorted(i.x0 for i in data):
        if clusters and x - clusters[-1][0] <= _DATA_X_TOL:
            clusters[-1].append(x)
        else:
            clusters.append([x])

    # A real column repeats down the page; a one-off is a stray annotation.
    threshold = max(2, len(data) // 200)
    starts = [c[0] for c in clusters if len(c) >= threshold]

    if len(starts) < 3:
        # No usable data columns -- fall back to midpoints between headers.
        anchors = [h.cx for h in headers]
        bounds = [hdr_x0 - 20.0]
        bounds += [(a + b) / 2 for a, b in zip(anchors, anchors[1:])]
        bounds.append(hdr_x1 + 20.0)
        return TableGrid(
            "banded", bounds[0], bounds[-1], min(h.y0 for h in headers), hdr_y1,
            _dedupe(bounds, 1.0),
        )

    left = starts[0] - 3.0
    right = max(hi, max(i.x1 for i in data) + 3.0)
    col_bounds = _dedupe([left] + starts[1:] + [right], 1.0)
    return TableGrid("banded", left, right, min(h.y0 for h in headers), hdr_y1, col_bounds)


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

# What a group row is headed by, above the column names it spans. Not column
# names themselves, so the header-word list does not know them -- and a strip
# made of nothing but these and column names is that row, not a caption.
_GROUP_LABELS = frozenset({
    "DOOR", "DOORS", "FRAME", "FRAMES", "OPENING", "OPENINGS",
    "LEAF", "LEAVES", "PANEL", "PANELS", "DETAILS", "DIMENSION",
    "DIMENSIONS", "AND", "OF", "TOTAL",
})


def _reads_as_headers(text: str) -> bool:
    """Is this strip a row of column names rather than the table's name?

    A schedule that groups its columns rules the group row off from the ones
    beneath it -- DOOR over SIZE and TYPE, FRAME over MATERIAL and FINISH --
    and that strip sits exactly where a caption sits. One hospital set has no
    caption at all, so both of its schedules came back titled "DOOR FRAME SIZE
    DETAIL": not merely ugly, but the thing tables are told apart by, so the
    level each one covers could not be read from it either.

    A caption names the table -- "DOOR AND WINDOW FRAME SCHEDULE",
    "ARCHITECTURE- DOOR SCHEDULE_LEVEL 1" -- and column names are the words it
    is made of, not the words it says. So: several distinct column names, and
    little else in the strip.
    """
    from app.core import page_finder

    words = [w for w in re.split(r"[^A-Z0-9.#_]+", text.upper()) if w]
    if len(words) < 2:
        return False
    # Every word accounted for, rather than a majority. "DOOR FRAME" is a group
    # row -- DOOR over its columns, FRAME over its own -- and only FRAME is a
    # column name, so counting column names alone left it looking like a
    # caption. What makes it one is that there is nothing else in it: a caption
    # says something a column name cannot, and "DOOR SCHEDULE", "DOOR AND
    # WINDOW FRAME SCHEDULE" and "ARCHITECTURE- DOOR SCHEDULE_LEVEL 1" all do.
    return all(w in _GROUP_LABELS or page_finder._header_words_found([w])
               for w in words)


_A_WORD = re.compile(r"[A-Z]{2,}", re.I)


def _is_note(text: str) -> str:
    """A note ruled into the caption strip is not the table's name."""
    return text.upper().lstrip().startswith("NOTE")


def table_title(grid: TableGrid, items: list[TextItem],
                rulings: Rulings) -> tuple[float | None, str]:
    """The table's caption, in the ruled band directly above the headers.

    It sits inside the same outer rule as the columns it names, so it is part
    of the table -- and it is what distinguishes several schedules stacked on
    one sheet from each other.
    """
    span = grid.right - grid.left
    if span <= 0:
        return None, ""

    boundaries = sorted(
        pos for pos, segs in _group_by_pos(rulings.horizontal, _MERGE_TOL)
        if _coverage(segs, grid.left, grid.right) >= span * _ROW_LINE_COVERAGE
        and pos < grid.header_top - 0.5
    )
    def caption(top: float, bottom: float | None = None) -> tuple[float | None, str]:
        band = [
            i for i in items
            if i.horizontal and top - 0.5 <= i.cy <= (bottom if bottom is not None
                                                      else grid.header_top) + 0.5
            and grid.left - 1 <= i.cx <= grid.right + 1
        ]
        if not band:
            return None, ""
        band.sort(key=lambda i: (round(i.cy / 3), i.x0))
        text = " ".join(i.text for i in band).strip()
        # A band full of column-ish text is another header row, not a caption.
        if _reads_as_headers(text):
            return None, ""
        # A caption names its table, so it has a word in it. Wylie Tech Park
        # prints its door table, uncaptioned, in a corner of the floor plan,
        # and what stood above it was the plan's grid bubbles -- "1 2 3 4" --
        # or a dimension string, 4 1'-2" 8'-0" 2'-0", each shown as the
        # table's name.
        if not _A_WORD.search(text):
            return None, ""
        return (top, text) if 0 < len(text) <= 80 else (None, "")

    # Work up through the ruled strips above the headings. The nearest one is
    # not always the title: one sheet rules in "NOTE: REUSE EXISTING DOOR
    # HARDWARE WHERE POSSIBLE" between the caption and the columns, and that
    # note was being reported as the schedule's name.
    edges = boundaries + [grid.header_top]
    for index in range(len(boundaries) - 1, -1, -1):
        top, text = caption(edges[index], edges[index + 1])
        if not text or _is_note(text):
            continue
        # Return the top of this strip: everything below it down to the
        # headings -- the note included -- is part of the table.
        return top, text

    # Not every sheet rules its caption in, and the nearest rule above may bound
    # an empty strip. Fall back to looking a couple of lines further up.
    return caption(grid.header_top - _FLOATING_TITLE_GAP)


def table_top(grid: TableGrid, items: list[TextItem], rulings: Rulings) -> float:
    """The top of the whole printed table: its caption band, not its headings.

    The caption strip is inside the table's own outer rule, and on some sheets
    it carries a note next to the title -- "CONTRACTOR TO FURNISH AND INSTALL
    ALL DOORS, DOOR FRAMES, SIGNS AND HARDWARE" -- which is as much a part of
    the table as any column. Boxing only from the headings down cut it off.

    Climbing rule by rule, skipping empty strips: the rule immediately above
    the headings is often just a spacer with nothing in it.
    """
    span = grid.right - grid.left
    if span <= 0:
        return grid.header_top
    above = sorted(
        (pos for pos, segs in _group_by_pos(rulings.horizontal, _MERGE_TOL)
         if _coverage(segs, grid.left, grid.right) >= span * _ROW_LINE_COVERAGE
         and pos < grid.header_top - 0.5),
        reverse=True,
    )
    for rule in above[:_MAX_CAPTION_RULES]:
        if grid.header_top - rule > _MAX_CAPTION_BAND:
            break
        band = [i for i in items
                if i.horizontal and rule < i.cy < grid.header_top
                and grid.left - 1 <= i.cx <= grid.right + 1]
        if not band:
            continue  # a spacer strip; the caption may be above it
        # More than a caption's worth of text is the table above this one.
        return rule if len(band) <= _MAX_CAPTION_CELLS else grid.header_top
    return grid.header_top


# A row repeats a table's heading line when it prints this share of the
# line's headings, and at least `_REPEAT_MIN` of them.
_REPEAT_SHARE = 0.8
_REPEAT_MIN = 3


def repeats_heading(texts: list[str], headings: list[str]) -> bool:
    """Whether a line of `texts` prints the heading line `headings` again."""
    names = {" ".join(h.split()).upper() for h in headings if h.strip()}
    if len(names) < _REPEAT_MIN:
        return False
    printed = {" ".join(t.split()).upper() for t in texts}
    shared = len(names & printed)
    return shared >= _REPEAT_MIN and shared >= len(names) * _REPEAT_SHARE


def _stop_at_repeated_heading(grid: TableGrid, items: list[TextItem],
                              headers: list[TextItem]) -> None:
    """End the rows where the table's own heading line is printed again.

    Two tables of one kind stacked on a sheet share their rules, so the row
    walk runs from the first into the second: Storage King prints its STORAGE
    DOOR SCHEDULE, one door, over its DOOR SCHEDULE of six under the same
    MARK / WIDTH / HEIGHT / DOOR TYPE / FRAME TYPE / REMARKS, and the first was
    read as seven doors. A repeat of the headings is the next table's.
    """
    bounds = grid.row_bounds
    headings = [h.text for h in _bottom_heading_line(headers)]
    for index in range(1, len(bounds) - 1):
        top, bottom = bounds[index], bounds[index + 1]
        texts = [i.text for i in items
                 if i.horizontal and top <= i.cy < bottom
                 and grid.left <= i.cx <= grid.right]
        if repeats_heading(texts, headings):
            grid.row_bounds = bounds[:index + 1]
            return


def _trim_to_tagged_rows(grid: TableGrid, items: list[TextItem],
                         tag_x: float) -> None:
    """Cut the ruled rows off where the tag column stops.

    The row walk follows the rules downward and a neighbouring table's rules
    can be close enough in spacing to look like more of the same table -- on one
    sheet the schedule ran on into GLAZING TYPES and DEMOUNTABLE REQUIREMENTS
    below it. Those rows have no door number, and a door schedule's rows do.

    A couple of tagless rows are tolerated: a wrapped cell, or a genuine
    unnumbered opening, must not end the table.
    """
    bounds = grid.row_bounds
    if len(bounds) < 3:
        return

    from app.core.page_finder import TAG_RE

    # Which column holds the door numbers is decided here, from the data, not
    # taken from `tag_x`. The page finder measures the longest column of
    # tag-shaped text on the sheet, and on a sheet whose hardware schedule is
    # longer than its door schedule that column belongs to the hardware
    # schedule: on one drawing it pointed at HDWR, so the row walk found
    # "tags" all the way down and the table ran 6 rows past its last door.
    # `tag_x` still breaks ties, since it is usually right.
    rows = len(bounds) - 1
    tagged = [[False] * rows for _ in range(grid.n_cols)]
    values: list[set[str]] = [set() for _ in range(grid.n_cols)]
    for item in items:
        if not item.horizontal or not TAG_RE.match(item.text):
            continue
        column = grid.column_of(item.x0)
        if column is None or item.cy < bounds[0] or item.cy >= bounds[-1]:
            continue
        values[column].add(item.text.strip())
        for index in range(rows):
            if bounds[index] <= item.cy < bounds[index + 1]:
                tagged[column][index] = True
                break

    counts = [sum(column) for column in tagged]
    if not any(counts):
        return
    # Where two columns are equally full, the door numbers are the one whose
    # values do not repeat. EOS Coit's door numbers tied at 38 with a column of
    # detail references -- 15, 7, 2 over and over -- standing nearer `tag_x`;
    # that column won, its last row held a dash, and the overhead door at the
    # foot of the table was cut off.
    best = max(range(grid.n_cols),
               key=lambda c: (counts[c], len(values[c]),
                              -abs(grid.col_bounds[c] - tag_x)))

    # A door number printed with a space -- "OH 1", the overhead door at the
    # foot of EOS Coit's schedule -- is not tag-shaped to TAG_RE, so the table
    # was cut off one row early and that door was never read. Counted here, in
    # the door-number column only, for where the table ends. Kept to a few
    # letters and a number so a note under the table ("NOTE 1") stays out.
    for item in items:
        if (not item.horizontal or not _SPACED_TAG.match(item.text.strip())
                or grid.column_of(item.x0) != best
                or item.cy < bounds[0] or item.cy >= bounds[-1]):
            continue
        for index in range(rows):
            if bounds[index] <= item.cy < bounds[index + 1]:
                tagged[best][index] = True
                break
    last = max(i for i, has in enumerate(tagged[best]) if has)
    keep = min(last + 1 + _TAGLESS_TAIL, len(bounds) - 1)
    if keep + 1 < len(bounds):
        grid.row_bounds = bounds[:keep + 1]


# Header cells within this many points of each other, vertically, are on the
# same printed line.
_HEADING_LINE_TOL = 4.0
# What share of a line's cells must carry a digit before it is read as a row of
# values rather than a row of headings.
_DATA_LINE_SHARE = 0.6


def _heading_lines(headers: list[TextItem]) -> list[list[TextItem]]:
    """The heading cells grouped into the printed lines they sit on."""
    lines: dict[int, list[TextItem]] = {}
    for item in headers:
        lines.setdefault(round(item.cy / _HEADING_LINE_TOL), []).append(item)
    return [lines[k] for k in sorted(lines)]


def _reads_as_data(line: list[TextItem]) -> bool:
    """Is this line of "headings" actually the table's first row of values?

    Headings are words; values are measurements. On one schedule the header run
    reached one line too far and took `104A CONFERENCE FG 2 6'-0" 8'-10 1/2"`
    with it, so every column was named after the first door -- "DOOR LEAF
    INFORMATION WIDTH 6'-0"" -- and that door then vanished from the rows.

    Digits settle it. A heading almost never carries one; a schedule row is made
    of them. Counted per cell rather than per character so a single footnote
    marker beside a heading cannot tip the line over.
    """
    if len(line) < _MIN_HEADING_CELLS:
        return False
    numeric = sum(any(ch.isdigit() for ch in i.text) for i in line)
    return numeric >= len(line) * _DATA_LINE_SHARE


def _drop_data_lines(headers: list[TextItem]) -> list[TextItem]:
    """Headings with any trailing row of values removed."""
    lines = _heading_lines(headers)
    while len(lines) > 1 and _reads_as_data(lines[-1]):
        lines.pop()
    return [item for line in lines for item in line]


def _bottom_heading_line(headers: list[TextItem]) -> list[TextItem]:
    """The line of a stacked heading that names the columns, and what follows it.

    Chosen as the line with the most cells, not the lowest. The row that names
    the columns has one cell per column, so it is the fullest; the rows above
    are group bands covering several columns at once, and what sits below is a
    heading too long for its cell, wrapped ("T" / "YPE" on one sheet).

    Taking the lowest line instead picks up whatever trailing fragment happens
    to sit deepest -- two characters of one heading -- and picking the topmost
    gets the superscript footnote markers a schedule prints beside its column
    names, which were being read as five columns of their own.
    """
    if not headers:
        return headers
    lines: dict[float, int] = {}
    for item in headers:
        key = round(item.cy / _HEADING_LINE_TOL)
        lines[key] = lines.get(key, 0) + 1
    fullest = max(lines, key=lambda k: (lines[k], k))
    floor = fullest * _HEADING_LINE_TOL - _HEADING_LINE_TOL / 2
    return [h for h in headers if h.cy >= floor]


def _ruled_box_edge(horizontal: list[Segment], left: float, right: float,
                    y: float, above: bool) -> float | None:
    """The nearest rule above (or below) y that runs the table's full width."""
    need = (right - left) * _ROW_LINE_COVERAGE
    rules = [pos for pos, segs in _group_by_pos(horizontal, _MERGE_TOL)
             if _coverage(segs, left, right) >= need]
    if above:
        return max((p for p in rules if p <= y), default=None)
    return min((p for p in rules if p > y), default=None)


def _own_headings(items: list[TextItem], rulings: Rulings,
                  headers: list[TextItem], header_y: float, tag_x: float
                  ) -> tuple[list[TextItem], tuple[float, float] | None]:
    """This table's heading cells, where the header run has strayed into a
    neighbour -- and the table's own width, for reading its values.

    Schedules printed side by side share their heading lines, and the gap
    between two of them can be no wider than a gap inside either, so the run
    of cells along the header line walks from one table into the next. Where
    the door-number heading stands on a line of its own -- the column names
    one line lower, group headings above -- that line holds nothing of this
    table but DOOR #, and the run is the previous table's last headings plus
    our first. One sheet prints three schedules across, each headed so: the
    middle one was read across both its own columns and the left-hand
    table's, its rows were the left-hand table's doors, and its 120 doors
    were dropped as a second reading of the first.

    The row rules settle it, as they do in `_ruled_grid`: they stop at the
    table's border. Where the run reaches past them, the headings are taken
    from inside the table's own ruled heading box instead -- every line of
    it, between the full-width rule above the header line and the first one
    below it. Where the run stays inside, nothing changes.
    """
    bottom = max(h.y1 for h in headers)
    span = _row_rule_span(rulings.horizontal, tag_x, bottom)
    if span is None or span[1] - span[0] < 100:
        return headers, None
    left, right = span[0] - _MERGE_TOL, span[1] + _MERGE_TOL
    if all(left <= h.cx <= right for h in headers):
        return headers, None
    inside = [h for h in headers if left <= h.cx <= right]
    top = _ruled_box_edge(rulings.horizontal, span[0], span[1], header_y + 1, True)
    foot = _ruled_box_edge(rulings.horizontal, span[0], span[1],
                           header_y + _HEADER_BAND, False)
    if top is not None and foot is not None:
        boxed = [i for i in upright(items)
                 if left <= i.cx <= right and i.y0 >= top - 1 and i.y1 <= foot + 1]
        if len(boxed) >= _MIN_HEADING_CELLS:
            return boxed, span
    return (inside or headers), span


def locate_table(items: list[TextItem], rulings: Rulings, header_y: float,
                 tag_x: float) -> tuple[TableGrid, list[TextItem]]:
    """Returns the grid and the header cells it was built from."""
    headers = header_items(items, header_y, tag_x)
    headers, own_span = _own_headings(items, rulings, headers, header_y, tag_x)
    # Where the header run overshot into the table, give the surplus row back.
    #
    # Not attempted here: the case where the run lands *entirely* on the first
    # row of values, which is what one schedule does. Climbing to the nearest
    # heading-looking line above finds an acoustics note block sharing the
    # sheet, and every door number then comes back empty -- worse than the
    # wrong column names it was meant to fix. That one belongs in the page
    # finder's scoring, where the band is chosen, not in a patch here.
    headers = _drop_data_lines(headers) or headers
    grid = _ruled_grid(headers, items, rulings, tag_x)
    if grid is None:
        # Try again on the bottom line of the heading alone.
        #
        # A stacked header stretches the header box upward -- "DOOR" and "FRAME"
        # band across the top, the real column names sit under them -- and the
        # column rules only run through the lower row. Measured against the full
        # box, no rule covers enough of it to count as crossing the header, the
        # grid is refused, and a table with twelve ruled columns is guessed at
        # instead. One schedule came back as 21 columns of debris that way.
        #
        # Only ever a second attempt, so a sheet the first pass already
        # understood cannot be changed by it.
        leaf = _bottom_heading_line(headers)
        if len(leaf) < len(headers):
            grid = _ruled_grid(leaf, items, rulings, tag_x)
    if grid is not None:
        _stop_at_repeated_heading(grid, items, headers)
        walked = list(grid.row_bounds)
        _trim_to_tagged_rows(grid, items, tag_x)
        # The column rules that start under a group heading are measured over
        # the table's body -- see _with_body_rules -- and the body was taken as
        # far as the row rules ran, which can be past the table into whatever
        # is ruled beneath it. Those rows have rules of their own, so a rule
        # running the full height of the real table covered too little of the
        # walk to count: a suite door schedule with two ruled rows under it
        # read DOOR over TYPE, MAT. and FIN. as one column, and its sizes as
        # "610 2135 35". Measured again over the rows that hold doors.
        if grid.mode == "ruled" and len(grid.row_bounds) < len(walked):
            grid.col_bounds = _with_body_rules(
                grid.col_bounds, rulings, grid.left, grid.right,
                grid.row_bounds[0], grid.row_bounds[-1])
        return grid, headers
    # No column rules: read the table from its values -- see aligned_table.
    # The heading-led reading stays only for a table too short to read that way.
    from app.core.aligned_table import aligned_grid

    # Read only this table's values where its neighbour shares the page width
    # -- see _own_headings. Rows printed level with the next table's rows
    # otherwise line up with them and are read as one row.
    own = items if own_span is None else [
        i for i in items
        if own_span[0] - _MERGE_TOL <= i.cx <= own_span[1] + _MERGE_TOL]
    grid = aligned_grid(own, tag_x, header_y) or _banded_grid(headers, own, header_y)
    return grid, headers


def table_bottom(grid: TableGrid, items: list[TextItem]) -> float:
    """Where the table ends -- the last ruled line that still has rows above it.

    Taking the last ruled line outright drew the box past the schedule and
    around whatever was ruled beneath it: on one sheet it swallowed the GLAZING
    TYPES and DEMOUNTABLE REQUIREMENTS tables below. Those bands are empty as
    far as *this* grid's columns are concerned, so the last band holding text is
    the real edge.
    """
    inside = [
        item for item in items
        if item.horizontal and item.cy > grid.header_bottom
        and grid.column_of(item.x0) is not None
    ]
    lowest = max((i.y1 for i in inside), default=None)

    if grid.row_bounds:
        if lowest is None:
            return grid.row_bounds[-1]
        # The first boundary at or below the lowest row of text.
        return next((b for b in grid.row_bounds if b >= lowest - 1),
                    grid.row_bounds[-1])
    return lowest if lowest is not None else grid.header_bottom + 40.0


def table_bounds(grid: TableGrid, items: list[TextItem],
                 rulings: Rulings) -> tuple[float, float, float, float]:
    """The whole table in PDF points: caption, headings and rows.

    Lives here rather than in `preview`, where it grew up, because it is the
    answer to "where is this table" and nothing about it is to do with drawing
    a picture. The preview still asks the question; so now does extraction, for
    callers that draw their own outline over the page and would otherwise have
    to re-measure the grid to find out what was read.
    """
    top = min(grid.header_top, grid.header_bottom, table_top(grid, items, rulings))
    title_top, _title = table_title(grid, items, rulings)
    if title_top is not None:
        top = min(top, title_top)
    return (grid.left, top, grid.right, table_bottom(grid, items))
