"""Phase 1 -- find the page(s) holding a door schedule.

Keyword matching alone returns 17 of 102 pages on the Ellis County set; page 19
contains the literal string "DOOR SCHEDULE" in a sheet index and no table. Two
structural tests cut that to exactly one page:

  1. some horizontal band carries >= 5 distinct header words
  2. >= 8 door-tag-like tokens share an x column below that band

This runs on the text layer only -- no rendering, no AI. It is the difference
between handing a vision model 1 page and handing it 102.
"""

from __future__ import annotations

import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, asdict

from app.core.pdf_doc import PdfDoc, TextItem, upright

TAG_RE = re.compile(r"^(?=.*\d)[A-Z0-9]{1,6}(?:[-.][A-Z0-9]{1,4})?$", re.I)

# A door mark written as a word and a short key: "TYPE A", "TYPE E1".
_KEYED_MARK = re.compile(r"^([A-Z]{2,8})\s+([A-Z0-9]{1,3})$", re.I)
# Distinct keys behind one word before the word reads as a series of marks.
_MIN_KEYED_SERIES = 3


def keyed_marks(texts) -> set[str]:
    """The texts that are door marks written as one word and a key.

    A suite door schedule numbers its doors by type -- "TYPE A" to "TYPE F3"
    -- because every suite repeats them, and the suite plans tag each door the
    same way. Neither half is a door number to `TAG_RE`: the word has no
    digit and the mark has a space. So the schedule read as a list of
    captions, and only the five keys that happened to carry a digit survived
    of ten.

    What tells such a mark from a caption is the series, not the words. The
    same word stands in front of several different short keys, the way a
    column of door numbers runs, while a caption -- "FIRST FLOOR", "NOTE" --
    is printed once. Returned as the stripped texts, upper-cased.
    """
    series: dict[str, set[str]] = defaultdict(set)
    for text in texts:
        found = _KEYED_MARK.match((text or "").strip())
        if found:
            series[found.group(1).upper()].add(
                f"{found.group(1)} {found.group(2)}".upper())
    return {mark for marks in series.values()
            if len(marks) >= _MIN_KEYED_SERIES for mark in marks}

HEADER_WORDS = (
    "WIDTH", "HEIGHT", "TYPE", "MATERIAL", "FINISH", "FRAME", "THRESHOLD",
    "RATING", "F.R", "F_R", "HW", "HARDWARE", "COMMENTS", "REMARKS", "MARK",
    "DOOR NO", "FROM", "TO", "GLAZ", "LOUVER", "SIZE", "THK",
    # Seen across the test corpus and previously unmatched entirely.
    "THICKNESS", "HGT", "PANEL", "LOCATION", "ROOM", "HEAD", "JAMB", "SILL",
    "LABEL", "DETAIL", "NOTES", "QTY", "GLAZING", "CORE", "GROUP", "SIGN",
    # Hardware named a column at a time rather than as a set number. A tower
    # set heads its columns SELF CLOSER, DOOR OPENER and CARD READER, ticking
    # each with an X, and carried no other word this list knew.
    "CLOSER", "OPENER", "CARD READER",
    # Big Spring heads its schedule Door Number / Description / Tag / Function
    # / Leaf Count / Width / Height / Comments, sideways. Only WIDTH, HEIGHT
    # and COMMENTS were known -- three words and none a door's -- so the sheet
    # the index named as the schedules sheet gave its room finish schedule
    # instead, and the set read as having no door schedule. "DOOR NO" is not
    # inside "DOOR NUMBER", and a leaf is a door's.
    "DOOR NUMBER", "LEAF",
)

# Word characters for splitting a heading. Apostrophes are separators so that
# MAT'L yields MAT, which prefix-matches MATERIAL. Underscores are kept, or the
# common F_R spelling of a fire-rating column splits into two useless letters.
_WORD_RE = re.compile(r"[A-Z0-9._]+")
# Abbreviations spelled out. An open "any 3-letter prefix" rule looked tidier
# but matched Col, Dia and Frm on a structural load table, which is how a
# beam schedule started scoring as a door schedule.
_ABBREVIATIONS = {
    "MAT": "MATERIAL", "MATL": "MATERIAL", "MTL": "MATERIAL",
    "THK": "THICKNESS", "THICK": "THICKNESS",
    "HGT": "HEIGHT", "HT": "HEIGHT",
    "WD": "WIDTH", "WID": "WIDTH",
    "FRM": "FRAME",
    "HDW": "HARDWARE", "HDWE": "HARDWARE", "HDWR": "HARDWARE",
    "RM": "ROOM", "LOC": "LOCATION",
    "DTL": "DETAIL", "DET": "DETAIL",
    "GLZ": "GLAZING", "THRESH": "THRESHOLD",
    "REM": "REMARKS", "FIN": "FINISH",
}
# A header cell is a label, not a sentence. Without this, matching keywords
# anywhere in the text scores specification pages: prose like "MATERIAL
# SUPPLIER, DIRECTLY TO THE ENGINEER OF RECORD" hits MATERIAL, and the A. B. C.
# clause letters look like a tag column.
_MAX_HEADER_CELL = 32
_MAX_HEADER_WORDS = 5

# Header text is bucketed at this granularity (pt) to tolerate baseline jitter.
_Y_BUCKET = 5.0
# Two tags belong to the same column if their left edges are within this (pt).
_TAG_X_TOL = 6.0
# Pages with fewer text items than this cannot hold a schedule.
_MIN_ITEMS = 40
# How far outside a header row's own width its data may sit (pt). Data is
# left-aligned under centre-aligned headers, so the tag column starts left of
# the first header cell.
_BAND_X_MARGIN = 80.0
# Bands per page given the full header-plus-tag-column test. Every page in the
# document goes through this, so the scan stays cheap.
_MAX_BANDS_SCORED = 6
# How far a stacked header may reach, and how many printed lines it may span.
# Kept deliberately tight: a wider window starts swallowing data rows, which
# on the Ellis set turned four extra pages into false positives.
_HEADER_STACK_SPAN = 40.0
# How long the door column under a band must be before the band may make up its
# word count from the rest of its table's header. Well above `min_tag_run`,
# because this is the one guard standing between pooling and a page of prose:
# measured, a real schedule's column runs to 31 and 35 marks where the spec
# page that fooled an earlier attempt ran to 15.
_POOL_TAG_RUN = 20
# Fewest heading words a band must hold on its own before pooling is considered
# at all. Three is most of a header already; below that a band is a stray label
# or two and pooling would be inventing a heading rather than completing one.
_POOL_MIN_WORDS = 3
_HEADER_STACK_ROWS = 3
# Two header rows this close describe one table, not two.
_SAME_TABLE_Y = 60.0
# ...and how near in x. Two views of one table put their tag column in exactly
# the same place; two tables side by side are a table's width apart, so this
# only has to be wider than a column and narrower than a table.
_SAME_TABLE_X = 60.0
# A gap in a row of headings wider than this is the space between two tables
# rather than the space between two columns. Adaptive, because a column on a
# 36-inch sheet is wider than one on a letter page: the row's own typical gap
# times the tolerance, held between the floor and the ceiling.
_BAND_GAP_TOLERANCE = 4.0
_MIN_BAND_GAP = 120.0
_MAX_BAND_GAP = 400.0
# How far outside a band's own width to look when collecting the heading rows
# stacked above or below it. Generous on purpose: a column headed only on the
# group row -- NOTES, HARDWARE GROUP, REMARKS -- sits beyond the last cell of
# the row beneath it, and on one sheet cutting those off removed the only word
# that proved the table was about doors at all.
_BAND_MERGE_MARGIN = 200.0


@dataclass(slots=True)
class PageCandidate:
    page: int  # 1-indexed
    header_hits: int
    header_y: float
    tag_run: int
    tag_x: float
    score: int
    passed: bool
    item_count: int = 0

    @property
    def has_text_layer(self) -> bool:
        """False when there is too little text to recover any structure from --
        a scanned sheet. Such a page is the AI tier's whole reason to exist."""
        return self.item_count >= _MIN_ITEMS

    def as_dict(self) -> dict:
        return asdict(self)


# Words only an opening has. Counting keywords alone is not enough: a
# structural bolt table lists Frm, Qty, Width, Thick and Loc, which is five
# generic hits and was passing as a door schedule. Requiring one of these makes
# the test about doors rather than about tables.
# The heading over a schedule's column of door numbers, as printed. A table has
# exactly one, so a second one in the same row means a second table -- see
# `_where_headings_repeat`.
#
# Matched against the cell's own text rather than through HEADER_WORDS, because
# these have to be recognised without also becoming keywords that raise every
# page's score. "NUMBER" alone is the giveaway: one real sheet stacks the
# heading as "Door" over "Number", so neither line says "DOOR NO".
_TABLE_START_TEXT = frozenset({
    "NO", "NUMBER", "DOOR NO", "DOOR NUMBER", "MARK", "DOOR MARK", "DR NO",
    # "#" is "number" -- the door-number column is as often headed DOOR #.
    "DOOR #",
})


def _starts_a_table(text: str) -> bool:
    cleaned = re.sub(r"\s+", " ", text.strip().upper()).rstrip(".:")
    return cleaned in _TABLE_START_TEXT

_DOOR_MARKERS = frozenset({
    "DOOR NO", "THRESHOLD", "HARDWARE", "HW", "LOUVER", "GLAZ", "GLAZING",
    "JAMB", "SILL", "HEAD", "LABEL", "F.R", "F_R", "MARK",
    # A closer and an opener belong to a door and to nothing else on a drawing
    # set -- no window, finish or equipment schedule has a column for either.
    # One 137-page tower headed its schedule WIDTH / HEIGHT / THICKNESS / TYPE
    # / MATERIAL / FINISH / RATING / LOCATION, every word of which a window
    # schedule shares, and SELF CLOSER was the only thing on the row that said
    # "door". Without it the sheet scored eight header words and was still
    # refused, and the set returned nothing at all.
    "CLOSER", "OPENER",
    # Both name a door outright -- see HEADER_WORDS.
    "DOOR NUMBER", "LEAF",
})


def _header_words_found(texts: list[str]) -> set[str]:
    """Distinct HEADER_WORDS matched by this band.

    A keyword counts wherever it appears in the heading, not only at the start.
    Matching only the start meant "PANEL WIDTH" never matched WIDTH and "FIRE
    RATING" never matched RATING -- on one real sheet five headings should have
    matched and none did, so a table with 52 door numbers scored 3 of the 5
    needed and was discarded.

    Distinct, not total: a band of ten cells all reading "FINISH" is a legend,
    not a header row.
    """
    hits: set[str] = set()
    for raw in texts:
        text = re.sub(r"\s+", " ", raw.strip().upper())
        if not text or len(text) > _MAX_HEADER_CELL:
            continue
        tokens = set(_WORD_RE.findall(text))
        if len(tokens) > _MAX_HEADER_WORDS:
            continue
        for token in tokens:
            spelled = _ABBREVIATIONS.get(token)
            if spelled:
                hits.add(spelled)
        for word in HEADER_WORDS:
            if word in hits:
                continue
            if " " in word or "." in word:
                if word in text:  # "DOOR NO", "F.R"
                    hits.add(word)
            elif word in tokens:
                hits.add(word)
    return hits


def _header_word_hits(texts: list[str]) -> int:
    return len(_header_words_found(texts))


def split_row_into_tables(row: list[TextItem]) -> list[list[TextItem]]:
    """Split one line of text into the separate tables it belongs to.

    A sheet routinely carries two schedules side by side at the same height --
    DOOR SCHEDULE on the left, DOOR HARDWARE on the right. Bucketing text by y
    alone makes those one band, and the merged band scores higher than either
    real one: on one project the merge scored 12 keyword hits against the door
    schedule's 5, so every page of that set read the hardware matrix and the
    door schedule was never seen.

    Columns inside a table sit close together; a different table is far away.
    The threshold comes from the row's own spacing rather than a fixed number,
    because a column on a 36-inch sheet is wider than one on a letter page.
    """
    if len(row) < 2:
        return [row] if row else []

    ordered = sorted(row, key=lambda i: i.x0)
    gaps = sorted(b.x0 - a.x1 for a, b in zip(ordered, ordered[1:]) if b.x0 > a.x1)
    typical = gaps[len(gaps) // 2] if gaps else 0.0
    budget = min(_MAX_BAND_GAP, max(typical * _BAND_GAP_TOLERANCE, _MIN_BAND_GAP))

    groups: list[list[TextItem]] = []
    current = [ordered[0]]
    for previous, item in zip(ordered, ordered[1:]):
        if item.x0 - previous.x1 > budget:
            groups.append(current)
            current = []
        current.append(item)
    groups.append(current)
    return [part for group in groups for part in split_at_table_starts(group)]


def split_at_table_starts(row: list[TextItem]) -> list[list[TextItem]]:
    """Split a header row again wherever a column heading comes round twice.

    Spacing is not always enough to tell two tables apart. One real sheet
    prints two door schedules butted up against each other, so the gap between
    them is no wider than the gap between two columns inside either -- and the
    split above either merges them or cuts them in the wrong places. Merged,
    the pair reads as one table and the right-hand schedule's ten doors are
    never returned; cut wrongly, neither half keeps enough headings to qualify.

    But a table has exactly one column of door numbers. So a second one is not
    another column, it is the start of the next table -- which needs no
    spacing, no threshold and no tuning.

    Only the door-number heading counts. Splitting on any repeated heading was
    tried and it is wrong: a door schedule routinely carries MATERIAL and
    FINISH twice, once for the door and once for its frame, under DOOR and
    FRAME group headings. That rule cut one real schedule down the middle,
    leaving a left half with no door markers in it at all.
    """
    ordered = sorted(row, key=lambda i: i.x0)
    groups: list[list[TextItem]] = []
    current: list[TextItem] = []
    numbered = False

    for item in ordered:
        starts_a_table = _starts_a_table(item.text)
        if starts_a_table and numbered:
            groups.append(current)
            current = []
            numbered = False
        numbered = numbered or starts_a_table
        current.append(item)

    groups.append(current)
    return [g for g in groups if g]


def _scored_bands(horizontal: list[TextItem]
                  ) -> list[tuple[set[str], float, list[TextItem], list[TextItem]]]:
    """Every candidate header row as (words, header_y, cells, leaf cells), best
    first.

    Headings are routinely stacked -- DOOR and FRAME on one line, WIDTH and
    HEIGHT on the next -- and land in different y buckets. Scored separately
    neither reaches the gate; scored together they clear it easily. So each
    band is scored alone *and* merged with the band below it.

    Bands are also split across the page, because two schedules can share a
    height without sharing anything else -- see `split_row_into_tables`.

    `header_y` comes from whichever line carries more cells: that is the leaf
    row, and `table_locator.header_items()` uses this y to collect the cells
    that define the columns.
    """
    buckets: dict[int, list[TextItem]] = defaultdict(list)
    for item in horizontal:
        buckets[int(round(item.y0 / _Y_BUCKET))].append(item)

    keys = sorted(buckets)
    scored: list[tuple[set[str], float, list[TextItem], list[TextItem]]] = []

    for index, key in enumerate(keys):
        for group in split_row_into_tables(buckets[key]):
            # The stacked rows below have to be taken from this table's own
            # columns, not the whole width of the sheet, or splitting the first
            # row achieves nothing.
            lo = min(i.x0 for i in group) - _BAND_MERGE_MARGIN
            hi = max(i.x1 for i in group) + _BAND_MERGE_MARGIN

            merged = list(group)
            leaf = group
            top = min(i.y0 for i in group)
            scored.append((_header_words_found([i.text for i in merged]),
                           min(i.y0 for i in leaf), merged, leaf))

            # Group rows can sit well above the leaf row -- one sheet prints
            # LOCATION / PANEL / FRAME 88 pt above NO. / FROM / TO -- so merging
            # only the neighbouring bucket is not enough.
            for step in range(1, _HEADER_STACK_ROWS + 1):
                if index + step >= len(keys):
                    break
                below = [i for i in buckets[keys[index + step]]
                         if lo <= i.cx <= hi]
                if not below:
                    continue
                if min(i.y0 for i in below) - top > _HEADER_STACK_SPAN:
                    break
                merged = merged + below
                if len(below) >= len(leaf):
                    leaf = below
                scored.append((_header_words_found([i.text for i in merged]),
                               min(i.y0 for i in leaf), merged, leaf))

    scored.sort(key=lambda s: (-len(s[0]), s[1]))
    return scored


# How many door numbers under a heading line are compared with it.
_TAGS_BELOW = 5


def _form(text: str) -> str:
    """A value's form: D1 and D12 are both A9, 101A is 9A."""
    return re.sub(r"[A-Z]+", "A", re.sub(r"\d+", "9", text.strip().upper()))


def _opens_the_tag_column(line: list[TextItem], items: list[TextItem],
                          tag_x: float) -> bool:
    """Is this line's cell in the door-number column a door number?

    The column itself says. Its values below the line have one form -- D2, D3,
    D4 -- and a heading over them does not share it; the first door does.
    """
    near = [i for i in line if abs(i.x0 - tag_x) <= 2 * (i.y1 - i.y0)]
    if not near:
        return False
    cell = min(near, key=lambda i: abs(i.x0 - tag_x))
    if not any(ch.isdigit() for ch in cell.text):
        return False
    form = _form(cell.text)
    bottom = max(i.y1 for i in line)
    below = sorted((i for i in items if i.y0 >= bottom
                    and abs(i.x0 - tag_x) <= 2 * (i.y1 - i.y0)),
                   key=lambda i: i.y0)[:_TAGS_BELOW]
    if len(below) < 2:
        return False
    return sum(_form(i.text) == form for i in below) * 2 > len(below)


def _run_on(tags: list[TextItem], key, doors=None) -> tuple[int, list[TextItem]]:
    """The biggest cluster on this key, sized in doors -- `doors` gives how
    many each item stands for, one when not given."""
    ordered = sorted(tags, key=key)
    weight = [doors.get(id(i), 1) if doors else 1 for i in ordered]
    best_run = 0
    best: list[TextItem] = []
    start = 0
    total = 0
    for end in range(len(ordered)):
        total += weight[end]
        while key(ordered[end]) - key(ordered[start]) > _TAG_X_TOL:
            total -= weight[start]
            start += 1
        if total > best_run:
            best_run = total
            best = ordered[start:end + 1]
    return best_run, best


_WRITTEN_AS_A_LIST = re.compile(r"\d\s*(?:[,;&]|[-–—]|\bTHRU\b|\bTO\b)\s*[A-Z]{0,2}\d",
                                re.I)


def _listed_doors(items: list[TextItem]) -> dict[int, int]:
    """How many doors each cell that lists several stands for, by id.

    A table of doors built alike writes each group once: Wylie Tech Park's
    door table, in a corner of its floor plan, is three rows -- "101-114",
    "115,124", "116 - 123; 125 - 130" -- for thirty doors. Counted a cell at a
    time it was a run of three, far short of a door column, and the set was
    reported as having no door schedule. Read the way the schedule reader
    reads it (extractor.listed_tags), it is thirty.
    """
    from app.core.extractor import listed_tags

    out: dict[int, int] = {}
    for item in items:
        # Only a cell that is written as a list or a run. Numbers parted by
        # spaces alone are as often a plan's grid bubbles in one span.
        if not _WRITTEN_AS_A_LIST.search(item.text):
            continue
        listed = len(listed_tags(item.text))
        if listed:
            out[id(item)] = listed
    return out


def _longest_x_run(tags: list[TextItem], doors: dict[int, int] | None = None
                   ) -> tuple[int, float]:
    """Size and left edge of the biggest cluster of tags sharing a column.

    Clustered on the left edge *and* on the centre, taking whichever finds more.
    A centred tag column puts "1" and "10" at different left edges, so left-edge
    clustering alone scored a column of 35 door numbers as a run of 3.

    Sized in doors, not cells, where `doors` says a cell lists several -- see
    `_listed_doors`.
    """
    best_run = 0
    best: list[TextItem] = []
    for key in (lambda i: i.x0, lambda i: i.cx):
        run, members = _run_on(tags, key, doors)
        if run > best_run:
            best_run, best = run, members
    # Report the left edge either way: downstream uses it as the column's start.
    return best_run, (min(i.x0 for i in best) if best else 0.0)


def score_page(items: list[TextItem], page_number: int, *,
               min_header_hits: int = 5, min_tag_run: int = 8) -> PageCandidate:
    # Sideways headings are part of the header row -- see upright().
    horizontal = upright(items)
    if len(horizontal) < _MIN_ITEMS:
        return PageCandidate(page_number, 0, 0.0, 0, 0.0, 0, False, len(horizontal))

    # Judge each candidate band on headers *and* its own tag column, then keep
    # the best. Taking only the band with most keywords lost pages where a
    # neighbouring schedule's header scored higher but had no tag column: on one
    # sheet a window schedule's header outscored the door schedule below it, so
    # the page was rejected on the window table's missing tag run.
    bands = _scored_bands(horizontal)
    best: PageCandidate | None = None
    for index, (words, header_y, band, leaf) in enumerate(bands[:_MAX_BANDS_SCORED]):
        candidate = _judge(horizontal, band, words, header_y, page_number,
                           min_header_hits, min_tag_run, leaf,
                           _pooled(bands, index))
        if best is None or (candidate.passed, candidate.score) > (best.passed, best.score):
            best = candidate
    return best or PageCandidate(page_number, 0, 0.0, 0, 0.0, 0, False,
                                 len(horizontal))


def _pooled(bands: list[tuple[set[str], float, list[TextItem], list[TextItem]]],
            index: int) -> set[str]:
    """This band's header words, plus those of every band over the same table.

    A band has to prove the whole case on its own -- five known words, one of
    them distinctly a door's -- and where a header is printed over several
    lines *and* split into narrow column groups, no single band ever holds
    enough of it.

    Measured on AT&T's Blackline reissue, whose door schedule is rejected:

        band  words                                    HARDWARE  tag column
        [0]   COMMENTS HEIGHT LOCATION TYPE WIDTH         no        35 doors
        [8]   FRAME HARDWARE LOCATION TYPE                yes       35 doors

    Both describe the same table -- the same 35-door column stands under each
    -- and each fails a different clause: [0] has the five words and no door
    word, [8] has the door word and only four. Pooled they read HARDWARE,
    LOCATION, FRAME, TYPE, WIDTH, HEIGHT, COMMENTS and pass comfortably. The
    same sheet issued a year earlier fits every heading on one line, scores
    seven words in a single band, and has always passed; nothing about the
    doors changed, only the column widths.

    "The same table" is meant strictly: bands within the stack span of each
    other whose cells overlap horizontally. That is what keeps the two
    schedules printed side by side on this very sheet apart -- the right-hand
    table's own HARDWARE sits a thousand points away and pools with its own
    header, not this one.

    Pooled words settle one question only -- whether a door word is present.
    The five-word count stays the band's own, because pooling that too is not
    safe: tried on the Ellis set it gathered JAMB and SILL out of the prose on
    a metal-building spec page, reached five, and passed page 51 as a schedule
    beside the real one on page 21.
    """
    words, header_y, band, _leaf = bands[index]
    if not band:
        return words
    low, high = min(i.x0 for i in band), max(i.x1 for i in band)

    pooled = set(words)
    for other, other_y, other_band, _ in bands:
        if other <= pooled or abs(other_y - header_y) > _HEADER_STACK_SPAN:
            continue
        if not other_band:
            continue
        if max(i.x1 for i in other_band) < low or min(i.x0 for i in other_band) > high:
            continue
        pooled |= other
    return pooled


def _judge(horizontal: list[TextItem], band: list[TextItem], words: set[str],
           header_y: float, page_number: int, min_header_hits: int,
           min_tag_run: int, leaf: list[TextItem] | None = None,
           pooled: set[str] | None = None) -> PageCandidate:
    """Score one header band together with the tag column beneath it.

    The tag column is searched under the *leaf* row, not the merged band. A
    merged band reaches up into group headings, and where two schedules sit
    side by side on one sheet it reaches sideways into the neighbour: on one
    drawing the door schedule's header was paired with the room-finish
    schedule's Level column 1000 pt to its left, and the grid built from that
    pair contained neither table.
    """
    span = leaf or band
    x0 = min(i.x0 for i in span) - _BAND_X_MARGIN
    x1 = max(i.x1 for i in span) + _BAND_X_MARGIN
    below = [i for i in horizontal if i.y0 > header_y + 1 and x0 <= i.x0 <= x1]
    tags = [i for i in below if TAG_RE.match(i.text)]
    tag_run, tag_x = _longest_x_run(tags)
    # Counted in doors as well, for the one question of whether a door column
    # stands here at all -- see _listed_doors. Only there: let the door count
    # decide what a band may borrow from its neighbours, or the page's score,
    # and a plumbing sheet's fixture-unit table -- "12-32", "33-60", ranges of
    # pipe sizes -- borrowed its way to a pass as a door schedule.
    door_run = tag_run
    if tag_run < min_tag_run:
        doors = _listed_doors(below)
        if doors:
            listed = [i for i in below if id(i) in doors or TAG_RE.match(i.text)]
            door_run, door_x = _longest_x_run(listed, doors)
            if door_run >= min_tag_run:
                tag_x = door_x
    # Or in marks written as a word and a key -- "TYPE A" -- see keyed_marks.
    # Counted like listed doors: for whether a door column stands here, not
    # for the page's score.
    if max(tag_run, door_run) < min_tag_run:
        keyed = keyed_marks(i.text for i in below)
        marked = [i for i in below if " ".join(i.text.split()).upper() in keyed]
        keyed_run, keyed_x = _longest_x_run(marked)
        if keyed_run >= min_tag_run:
            door_run, tag_x = keyed_run, keyed_x

    # What a band may borrow from the rest of its table's header -- see
    # `_pooled` -- depends on what stands under it.
    #
    # The door word it may always borrow: a heading printed two lines above the
    # one carrying the column names is still this table's heading.
    #
    # The word *count* only when a real door column stands beneath it, and that
    # is the line between the two sets this has to serve. AT&T's second table
    # holds four heading words of its own above 31 door marks; Ellis's
    # metal-building spec page holds a couple of words above a run of 15 detail
    # marks, and letting it pool the count passed it as a schedule beside the
    # real one. Prose does not have a door column under it, so the column is
    # what tells them apart -- not the words, which read alike.
    counting = (pooled if pooled and tag_run >= _POOL_TAG_RUN else words)
    hits = len(counting)
    passed = (hits >= min_header_hits and max(tag_run, door_run) >= min_tag_run
              and bool((pooled or words) & _DOOR_MARKERS))
    # A band whose own line holds the first door is that door's row, however
    # many heading words its values happen to spell: Zelebrate's door D1 reads
    # "CLOSER, DOOR STOP", out-scored the line of headings above it, and was
    # taken for the heading -- its columns named "DOOR # D1" and "COUNT 1".
    if passed and leaf and _opens_the_tag_column(leaf, horizontal, tag_x):
        passed = False
    return PageCandidate(
        page_number, hits, header_y, tag_run, tag_x,
        hits * 2 + min(tag_run, 30), passed, len(horizontal),
    )


def header_bands(items: list[TextItem], page_number: int, *,
                 min_header_hits: int = 5, min_tag_run: int = 8
                 ) -> list[PageCandidate]:
    """Every header row on the page, not just the strongest.

    One sheet routinely carries several schedules stacked down the page -- a
    main door schedule, then one for residential units, then one for guestrooms.
    Scoring only the best band reads one of them and silently drops the rest.
    """
    # Sideways headings are part of the header row -- see upright().
    horizontal = upright(items)
    if len(horizontal) < _MIN_ITEMS:
        return []

    found: list[PageCandidate] = []
    bands = _scored_bands(horizontal)
    for index, (words, header_y, band, leaf) in enumerate(bands):
        # A band short of the threshold is still worth judging when it holds
        # most of a header, because `_judge` may complete it from the rest of
        # this table's heading. Below `_POOL_MIN_WORDS` it cannot, so the walk
        # over every band on the page stays as cheap as it was.
        if len(words) < min(min_header_hits, _POOL_MIN_WORDS):
            continue
        # One table yields several bands -- itself, and itself merged with the
        # group rows above it -- each with a different leaf row. They describe
        # the same table, so keep only the strongest. Bands are already sorted
        # by word count, so the first to claim a place is the best one.
        #
        # A table is identified by where it sits on *both* axes. Height alone
        # was enough for schedules stacked down a page, and silently wrong for
        # schedules printed side by side: those share a header row, so the
        # second was discarded as a repeat of the first. One real sheet prints
        # doors 101-117 in a left-hand table and 118-126 in a right-hand one,
        # both headed "Door Schedule" at the same height, and ten of its
        # twenty-five doors were never read.
        candidate = _judge(horizontal, band, words, header_y, page_number,
                           min_header_hits, min_tag_run, leaf,
                           _pooled(bands, index))
        # A band that had to borrow its word count is weak evidence. It may
        # reveal a table standing in a column nothing has read yet -- that is
        # what recovers the second half of a schedule printed in two halves --
        # but it may not re-read a column already claimed, at any height.
        #
        # Borrowed either way: short of words, or carrying no door word of its
        # own. Both lean on the rest of the table's header, and neither is
        # enough to announce a table in a column already read.
        #
        # Measured, and the two cases separate cleanly on the column alone.
        # AT&T's two halves stand at x=770 and x=1758, so the second is new and
        # is kept. UBC's door schedule is read once from a band holding eight
        # words and its own CLOSER and THRESHOLD, and then offers band after
        # band at that same x=1437 -- the same table, lower down, with a grid
        # that fits it badly. One of those yielded a phantom 12-row "table"
        # whose door numbers were AL, HM and ST: the material abbreviations out
        # of its own legend column.
        borrowed = (len(words) < min_header_hits
                    or not words & _DOOR_MARKERS)
        if borrowed and any(abs(candidate.tag_x - c.tag_x) <= _SAME_TABLE_X
                            for c in found):
            continue
        if any(abs(header_y - c.header_y) <= _SAME_TABLE_Y
               and abs(candidate.tag_x - c.tag_x) <= _SAME_TABLE_X
               for c in found):
            continue
        if candidate.passed:
            found.append(candidate)

    found.sort(key=lambda c: c.header_y)
    return found


def find_schedule_pages(doc: PdfDoc, *, min_header_hits: int = 5,
                        min_tag_run: int = 8) -> list[PageCandidate]:
    """Score every page. Returns all of them -- callers filter on `.passed`.

    Scoring every page (not just winners) is deliberate: the thresholds are
    fitted to one document, and only per-page numbers let them be retuned.
    """
    return [
        score_page(doc.text_items(i), i + 1,
                   min_header_hits=min_header_hits, min_tag_run=min_tag_run)
        for i in range(doc.page_count)
    ]


def passing(candidates: list[PageCandidate]) -> list[PageCandidate]:
    return sorted(
        (c for c in candidates if c.passed), key=lambda c: c.score, reverse=True
    )


def _cli(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: python -m app.core.page_finder <file.pdf> [--all]")
        return 2
    show_all = "--all" in argv
    with open(argv[1], "rb") as fh:
        data = fh.read()
    started = time.perf_counter()
    with PdfDoc(data) as doc:
        results = find_schedule_pages(doc)
        elapsed = (time.perf_counter() - started) * 1000
        print(f"scanned {doc.page_count} pages in {elapsed / 1000:.1f}s")

    if show_all:
        print("\nall pages (header_hits / tag_run / score):")
        for c in sorted(results, key=lambda c: c.score, reverse=True):
            if c.score:
                print(f"  page {c.page:>4}  hits={c.header_hits:>2}  "
                      f"run={c.tag_run:>3}  score={c.score:>3}  "
                      f"{'PASS' if c.passed else ''}")

    hits = passing(results)
    print(f"\nPASSING PAGES: {[c.page for c in hits] or 'none'}")
    for c in hits:
        print(f"  page {c.page}  header_hits={c.header_hits}  header_y={c.header_y:.1f}  "
              f"tag_run={c.tag_run}  tag_x={c.tag_x:.1f}  score={c.score}")
    return 0 if hits else 1


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv))


