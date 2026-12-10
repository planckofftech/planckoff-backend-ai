"""Deterministic extraction of one candidate page: grid -> cells -> DoorRows."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from app.core import (cell_mapper, dimensions, header_mapper, page_finder,
                      row_builder)
from app.core.page_finder import PageCandidate
from app.core.pdf_doc import PdfDoc, TextItem
from app.core.table_locator import (TableNotFoundError, locate_table,
                                    repeats_heading, table_bounds,
                                    table_title)
from app.schemas import DoorRow, ExtractionMethod

log = logging.getLogger(__name__)


# Tag-column length required of a *further* table on a page that already
# qualified. The page-level gate stays at its full strength.
_SECONDARY_TAG_RUN = 3

# How much of a block has to make sense before we call it a schedule.
_MIN_MAPPED_FIELDS = 4
_MIN_FIELDS_WITH_TAG = 3
_MIN_SCHEDULE_ROWS = 2

# A sheet carries other schedules that share a door schedule's vocabulary --
# WIDTH, HEIGHT, TYPE, MATERIAL, FINISH, HEAD, JAMB -- so keyword scoring alone
# cannot tell them apart. The printed caption can.
_DOOR_WORDS = ("DOOR", "OPENING", "FRAME", "LEAF")
_OTHER_SCHEDULES = ("WINDOW", "GLAZING", "GLASS", "ROOM FINISH", "FINISH SCHEDULE",
                    "LOUVER", "STOREFRONT", "CASEWORK", "PARTITION", "WALL TYPE",
                    "EQUIPMENT", "LIGHTING", "PLUMBING", "SIGNAGE",
                    # A toilet-accessories block is tagged TA1, TA2, TA3 -- which
                    # is tag-shaped, distinct and sequential, so nothing about
                    # its data says "not doors". Its caption does.
                    "ACCESSOR", "SPECIALT", "APPLIANCE", "MILLWORK",
                    # Mechanical and electrical schedules share a door
                    # schedule's whole vocabulary -- MARK, TYPE, MATERIAL,
                    # FINISH -- so they clear every structural test there is.
                    # One 187-page set returned its door schedule and three
                    # AIR DEVICE SCHEDULEs, 39 diffusers priced as doors.
                    "AIR DEVICE", "AIR TERMINAL", "DIFFUSER", "GRILLE",
                    "REGISTER", "MECHANICAL", "ELECTRICAL", "PANELBOARD",
                    "LUMINAIRE", "FIXTURE", "VAV", "RTU", "FAN ", "PUMP",
                    # The same schedules spelled out. "RTU" and "MECHANICAL"
                    # matched nothing on a sheet captioned "DX ROOFTOP UNIT
                    # SCHEDULE / DUCTLESS DX SPLIT SYSTEM", and 43 rooftop
                    # units were returned as doors.
                    "ROOFTOP", "SPLIT SYSTEM", "DUCTLESS", "CONDENSING",
                    "AIR HANDL", "HEAT PUMP", "BOILER", "CHILLER",
                    "WATER HEATER")

# Column names no door schedule carries.
#
# A block that gets in on the low bar -- a tag column and two other fields --
# is not allowed to clear it while naming a column from another trade. A pier
# schedule heads its columns MARK / WIDTH / LENGTH / THICKNESS, which is
# indistinguishable from a door's, and has no caption to convict it. FOOTING
# REBAR convicts it.
#
# Whole words only: REBAR must not fire on a door schedule that happens to
# print "REBAR" inside a note, and short entries like MCA would otherwise
# match inside ordinary words.
_FOREIGN_COLUMNS = frozenset({
    "REBAR", "FOOTING", "FOOTINGS", "PIER", "PILE", "CAISSON", "STIRRUP",
    "STIRRUPS", "CFM", "MBH", "TONNAGE", "TONS", "VOLTAGE", "VOLTS",
    "MCA", "MOCP", "GPM", "BTU", "BTUH", "LUMENS", "BALLAST", "LAMP", "DUCT",
    "NECK", "STATIC", "RPM", "KW", "AMPS",
    # Not PHASE: a phased fit-out numbers its doors by construction phase, and
    # a PHASE column on a door schedule is ordinary.
})


def _names_another_trade(headers: list[str]) -> bool:
    """True when a column heading belongs to a schedule that is not doors."""
    for text in headers:
        if _FOREIGN_COLUMNS & set(header_mapper.normalize(text).split()):
            return True
    return False


def _names_doors(rows: list[DoorRow]) -> bool:
    """Does the tag column actually hold door numbers?

    A hardware-group list prints the door it belongs to as a heading -- "DOOR
    #: X7.101" -- and its QTY column of 1s and 2s is tag-shaped, which was
    enough to let a catalogue of hinges and closers through as a 34-row
    schedule beside the real 14-row one.

    So: tag-shaped, and mostly distinct. Numbering doors is what a door
    schedule is for, and a column that repeats the same few values is counting
    something instead.
    """
    tags = [r.door_tag for r in rows if r.door_tag]
    if len(tags) < _MIN_SCHEDULE_ROWS:
        return False
    if len(set(tags)) * 2 < len(tags):
        return False
    keyed = page_finder.keyed_marks(tags)
    return sum(bool(page_finder.TAG_RE.match(t))
               or " ".join(t.split()).upper() in keyed
               for t in tags) * 2 >= len(tags)


def looks_like_a_schedule(mapped: list[str | None], headers: list[str],
                          rows: list[DoorRow]) -> bool:
    """Does this block behave like a door schedule, or merely sit in a box?

    Searching a sheet for *every* table finds the extra door schedules it was
    meant to find, and also finds hardware group lists, finish legends and
    drawing notes -- anything ruled. One sheet returned seven "schedules" and
    181 rows, of which one was real.

    A title cannot settle it, because these blocks have no title. What settles
    it is how much of the block we could understand: a real schedule names
    several door fields, junk names one and fills the rest with Column 24.
    """
    fields = {f for f in mapped if f}
    if len(rows) < _MIN_SCHEDULE_ROWS:
        return False
    if len(fields) >= _MIN_MAPPED_FIELDS:
        return True
    # A genuine door tag is worth a lot: with one, fewer other fields will do.
    # It has to be a genuine one, though -- see _names_doors. And the block
    # must not be naming another trade's columns: this branch is the weak
    # evidence, so foreign evidence outweighs it. Strong blocks -- four door
    # fields or more -- have already returned above and are not second-guessed.
    return ("door_tag" in fields and len(fields) >= _MIN_FIELDS_WITH_TAG
            and _names_doors(rows) and not _names_another_trade(headers))


def is_other_schedule(title: str) -> bool:
    """True when the caption names a schedule that is plainly not about doors.

    An untitled table is kept: it cannot be proven innocent or guilty, and
    dropping untitled tables would lose sheets whose door schedule has no
    caption of its own.
    """
    text = re.sub(r"\s+", " ", (title or "").upper())
    if not text:
        return False
    if any(word in text for word in _DOOR_WORDS):
        return False
    return any(word in text for word in _OTHER_SCHEDULES)


@dataclass(slots=True)
class PageExtraction:
    page: int
    method: ExtractionMethod
    headers: list[str]
    rows: list[DoorRow]
    warnings: list[str]
    unmapped: list[str] = field(default_factory=list)
    candidate: PageCandidate | None = None
    title: str = ""
    # Canonical field per column, aligned to `headers`; None where unmapped.
    mapped: list[str | None] = field(default_factory=list)
    # Where this table sits on its page, in PDF points, and how big the page
    # is -- enough for a caller to express the box however it draws. Measured
    # off the grid that was actually read, so it outlines the table these rows
    # came from rather than the page's strongest-looking table.
    bounds: tuple[float, float, float, float] | None = None
    page_size: tuple[float, float] | None = None
    # No column was headed as the door number; one was chosen from the data.
    tag_guessed: bool = False


def _metric_columns(columns: list[list[str]], mapped: list[str | None]) -> set[int]:
    """The columns whose values are metric sizes, to be rewritten in feet.

    Sets outside the US state their doors in millimetres -- 914 mm, 2032 mm,
    44 mm. An estimator pricing in feet cannot read that, and neither can the
    parts of this codebase that compare a door's stated width against the
    drawing: `parse_feet` returns None for every one of them, so a metric set
    got no measured width and no double-door box.

    Decided per column, by what the column holds, never per cell. Converting
    any cell that happened to parse as a size turned door 207M into
    679' - 1 5/8" -- "207 metres" -- on a schedule printed entirely in feet:
    one mark among 207A to 207Q, and it no longer matched the plan. A column of
    sizes is sizes almost throughout; one stray look-alike in a column of
    marks is a mark.

    Not decided by named field either. A schedule in millimetres is in
    millimetres throughout -- width, height, thickness, undercut -- and half of
    those columns have no canonical field, so naming them would convert some
    and leave the rest. The door number is the one exception: it identifies
    the door and is never a size, whatever it looks like.
    """
    metric: set[int] = set()
    for index, cells in enumerate(columns):
        if index < len(mapped) and mapped[index] == "door_tag":
            continue
        filled = [c for c in cells if c.strip()]
        sizes = sum(1 for c in filled if dimensions.is_metric(c))
        if sizes and sizes * 2 > len(filled):
            metric.add(index)
    return metric


# A door size written as a bare number, with at most the W or H a combined
# size cell marks it with: 965, 2135H.
_BARE_SIZE = re.compile(r"^(\d{3,4})\s*[WH]?$", re.IGNORECASE)
# No door is this many inches wide or high, so a bare size this large is in
# millimetres.
_MIN_BARE_MM = 300


def _bare_millimetres(text: str) -> str | None:
    """A door's width or height written in millimetres without the unit.

    A metric schedule states the unit once, in a note or a heading, and then
    prints 965 and 2135. `_metric_columns` needs the unit on the value, so
    these stayed as they were: a width of 965, read anywhere else as feet. For
    a door's width or height, a bare number this large has only one meaning.
    """
    found = _BARE_SIZE.match((text or "").strip())
    if not found or int(found.group(1)) < _MIN_BARE_MM:
        return None
    return dimensions.to_feet_inches(f"{found.group(1)} mm")


def _is_noise(cells: list[str], tag_col: int) -> bool:
    """Drop grid artefacts that survived the row walk.

    A row of nothing but the tag column, or a row whose every cell is a single
    punctuation mark, carries no schedule content.
    """
    populated = [c for c in cells if c]
    if not populated:
        return True
    if len(populated) == 1 and cells[tag_col] and len(cells[tag_col]) <= 2:
        return True
    return all(len(c) <= 1 and not c.isalnum() for c in populated)


def _is_band(cells: list[str]) -> bool:
    """A storey written across the table, on a row of its own.

    A schedule that groups its doors by level prints the level as a band --
    "P1 LEVEL", "LEVEL 00 -BELOW GRADE", "LEVEL 08" -- with the whole rest of
    the row empty. It is a label, not a door.

    Structural rather than textual, because `_is_heading_row` tests for a mark
    made only of letters and these carry digits: "LEVEL 08" reads as a door
    number that happens to be spelled oddly. One populated cell, and that cell
    not a door number, says it without reading the words.

    This matters twice over. The row is not a door, and -- because working out
    which column holds the door number is done on the columns as read -- a band
    label sitting in that column makes it look like no column of door numbers
    at all: every value has to be short and distinct, and "LEVEL 00 -BELOW
    GRADE" is neither. On a 137-page tower that one row cost all 149 doors
    their numbers.
    """
    filled = [c.strip() for c in cells if c.strip()]
    if len(filled) != 1:
        return False
    return not page_finder.TAG_RE.match(_join_split_mark(filled[0]))


def extract_page(doc: PdfDoc, candidate: PageCandidate,
                 header_overrides: dict[str, str] | None = None) -> PageExtraction:
    page_index = candidate.page - 1
    items = doc.text_items(page_index)
    rulings = doc.rulings(page_index)

    grid, headers = locate_table(items, rulings, candidate.header_y, candidate.tag_x)
    warnings = list(grid.warnings)
    # Measured here, from the grid these rows are about to be read out of, so
    # the outline a caller draws and the rows it draws beside it can never
    # describe two different tables.
    try:
        bounds = table_bounds(grid, items, rulings)
    except Exception:  # noqa: BLE001 - an outline is not worth losing rows over
        bounds = None

    _title_top, title = table_title(grid, items, rulings)
    header_strings = header_mapper.split_shared_headings(
        cell_mapper.header_texts(grid, headers, items, rulings))
    mapped, unmapped = header_mapper.map_headers(header_strings, header_overrides)
    tag_col = header_mapper.tag_column_index(mapped)

    if grid.mode == "ruled":
        raw_rows = cell_mapper.cells_by_ruled_rows(grid, items)
        method = ExtractionMethod.DETERMINISTIC_RULED
    else:
        raw_rows = row_builder.build_rows(grid, items, tag_col)
        method = ExtractionMethod.DETERMINISTIC_BANDED

    # The header line itself is a row of the ruled grid; drop it.
    if raw_rows and _looks_like_header(raw_rows[0], header_strings):
        raw_rows = raw_rows[1:]

    # Band rows are excluded here, not merely skipped later: the door-number
    # column is inferred from these columns. See _is_band.
    body = [r for r in raw_rows if not _is_band(r)]
    columns = [[r[i] if i < len(r) else "" for r in body]
               for i in range(len(header_strings))]
    before = list(mapped)
    mapped = header_mapper.infer_tag_column(mapped, columns, header_strings)
    tag_guessed = mapped != before
    if tag_guessed:
        claimed = header_strings[mapped.index("door_tag")]
        unmapped = [h for h in unmapped if h != claimed]
    tag_col = header_mapper.tag_column_index(mapped)
    # What the headings decided, checked against what the columns hold.
    mapped, size_col = header_mapper.settle_with_values(mapped, header_strings,
                                                        columns)
    unmapped = header_mapper.unmapped_headers(header_strings, mapped)

    rows: list[DoorRow] = []
    # How many cells were written in millimetres. Counted so the caller is told
    # the schedule was metric, rather than silently handed feet the drawing
    # never printed.
    metric = 0
    in_metres = _metric_columns(columns, mapped)
    # The storey a band announced, carried down until the next one announces
    # another. That is what the band is for: every door under "LEVEL 08" is on
    # level 8, and the rows themselves never say so.
    band = ""
    # Door marks written as a word and a key -- "TYPE A" -- are doors, not the
    # captions a letters-only mark otherwise is. See page_finder.keyed_marks.
    keyed = page_finder.keyed_marks(
        columns[tag_col] if tag_col is not None and tag_col < len(columns) else [])
    for cells in raw_rows:
        if _is_band(cells):
            # Without the separators at its edges: one sheet prints its storey
            # as "Level" and ": 2 MAIN LEVEL", and the second half alone was
            # every door's level.
            band = next(c.strip() for c in cells if c.strip()).strip(" :;,-–—")
            continue
        if _is_noise(cells, tag_col):
            continue
        values: dict[str, str] = {}
        extra: dict[str, str] = {}
        # Walk the columns, not the cells. A short row -- one whose trailing
        # cells were never drawn -- used to contribute no keys for the columns
        # it stopped short of, and a blank cell contributed none either. So the
        # key set was a property of which doors happened to have values, and a
        # caller building its columns from `extra` saw a different shape on
        # every door. The columns belong to the table; they are the same for
        # every row in it.
        for idx, field in enumerate(mapped):
            text = cells[idx] if idx < len(cells) else ""
            if idx in in_metres:
                as_feet = dimensions.to_feet_inches(text)
                if as_feet is not None:
                    text = as_feet
                    metric += 1
            if field:
                values[field] = _join_split_mark(text) if field == "door_tag" \
                    else text
            elif idx < len(header_strings):
                extra[header_mapper.extra_key(header_strings[idx], idx)] = text
        # A second line of the heading, wearing a door's clothes.
        tag = values.get("door_tag", "")
        if _is_heading_row(tag) and " ".join(tag.split()).upper() not in keyed:
            continue
        if size_col is not None:
            sized_cell = cells[size_col] if size_col < len(cells) else ""
            pair = header_mapper.size_pair(sized_cell)
            for field, part in zip(("door_width", "door_height"), pair or ()):
                if not values.get(field):
                    values[field] = part
            thick = header_mapper.size_thickness(sized_cell)
            if thick and not values.get("door_thickness"):
                values["door_thickness"] = thick
        for field in ("door_width", "door_height"):
            sized = _bare_millimetres(values.get(field, ""))
            if sized:
                values[field] = sized
                metric += 1
        _split_run_on_tag(values)
        rows.append(DoorRow(**values, level=band, extra=extra))

    if metric:
        # No total: only the largest table's warnings reach the caller, so a
        # count here would be one table's and read as the document's.
        warnings.append(
            "This schedule gives its sizes in millimetres. They are shown in "
            "feet and inches."
        )

    # A mark carrying a character no font could have meant. One sheet's embedded
    # font has a damaged ToUnicode map -- every glyph it gets wrong comes back
    # 29 code points low, so TYPE reads "T<PE" and door 106 reads "10" plus a
    # control character. Left unsaid, that door is quietly unmatchable: its
    # number is not what the plan prints, and stripping the bad character would
    # turn 106 and 108 into two doors both called 10.
    damaged = [r.door_tag for r in rows
               if any(ord(c) < 32 for c in r.door_tag)]
    if damaged:
        warnings.append(
            f"{len(damaged)} door number(s) could not be read: this sheet's "
            "embedded font has a damaged character map. Check them against the "
            "drawing before pricing -- they will not match the floor plan."
        )

    return PageExtraction(candidate.page, method, header_strings, rows, warnings,
                          unmapped, candidate, title, mapped, bounds,
                          doc.page_size(page_index), tag_guessed)


# A door mark printed as a number and a letter with air between them. Real
# schedules do this: the number is set under the room-number column rule and the
# suffix a little to its right, so the text layer gives back "105 B" for what
# the drawing calls 105B and what is stencilled 105B on the plan.
#
# One letter, or two. Never more: "101 HM" is a mark and a material that have
# run together, and gluing those would invent a door.
_SPLIT_MARK = re.compile(r"^(\d{1,4})\s+([A-Za-z]{1,2})$")


# A door number with a room name stuck to it. Where a column boundary falls
# slightly wrong the neighbouring cell's text lands in the number's cell, and
# "114 ALTERATIOM ROOM" is then the door's name everywhere downstream -- it
# matches nothing on the plan and is reported as a door in the schedule that
# was never drawn.
_TRAILING_WORDS = re.compile(r"^(\S+)\s+(.*[A-Za-z]{3}.*)$")


# What separates the doors a row lists: commas, semicolons, "&", "AND", or a
# line break the cell wrapped at.
_TAG_LIST_SEP = re.compile(r"\s*(?:[,;&]|\bAND\b|\s)\s*", re.I)

# A run of doors written as its first and last: "101-114", "116 - 123",
# "D101 THRU D114". The word forms are always a range. A bare dash is a range
# only where the table does not use dashes in its marks -- see
# one_row_per_door.
_RANGE_WORD = re.compile(r"\s*\b(?:THRU|THROUGH|TO)\b\s*", re.I)
_RANGE_DASH = re.compile(r"\s*[-–—]\s*")
# Joined by a dash ("~"), a prefix must be on both ends: "D101-D114" is a run,
# but "PV03-12" is valve 12 of group PV03. Joined by a word ("^"), "D101 THRU
# 114" leaves no doubt.
_RANGE = re.compile(r"^([A-Z]{0,2})(\d{2,4})(?:~\1|\^\1?)(\d{2,4})$", re.I)
# The most doors one range may stand for. Wylie's longest is 14; a number pair
# further apart than this is not a run of doors built alike.
_RANGE_MOST = 100


def _range(part: str) -> list[str]:
    """The doors a marked 'first~last' stands for, or [] if it is not a run.

    Both ends written alike -- the same prefix, the same number of digits -- and
    the last after the first, so "10-01" and "1-101", which are marks, are not.
    """
    found = _RANGE.match(part)
    if not found:
        return []
    prefix, first, last = found.groups()
    start, end = int(first), int(last)
    if len(first) != len(last) or not 0 < end - start < _RANGE_MOST:
        return []
    return [f"{prefix}{n:0{len(first)}d}" for n in range(start, end + 1)]


def _marked(tag: str, dashes: bool) -> str:
    """The cell with each range's join written '^' (a word) or '~' (a dash),
    so splitting on spaces keeps "116 - 123" in one piece. Dashes only where
    they may be ranges."""
    tag = re.sub(r"(?<=\d)" + _RANGE_WORD.pattern + r"(?=[A-Z]{0,2}\d)", "^", tag,
                 flags=re.I)
    if dashes:
        tag = re.sub(r"(?<=\d)" + _RANGE_DASH.pattern + r"(?=[A-Z]{0,2}\d)", "~", tag,
                     flags=re.I)
    return tag


def _parts(tag: str, dashes: bool) -> list[str]:
    return [p for p in _TAG_LIST_SEP.split(_marked((tag or "").strip(), dashes)) if p]


def listed_tags(tag: str, dash_ranges: bool = True) -> list[str]:
    """The door numbers a cell lists, where it lists more than one -- else [].

    A schedule that has several doors built the same writes them in one row:
    Safari's storefront row reads "104,105,106,107,108," and the next
    "101,102,103,109 110,111,112,113". Kept as one door, five and eight doors
    became one each, with a number no plan prints.

    Or it writes the first and the last: Wylie Tech Park's door table on its
    floor plan reads "101-114" and "116 - 123; 125 - 130" -- 28 doors in two
    rows. `dash_ranges` False reads a dash as part of a mark, for a table whose
    marks have one.

    Every part must be shaped like a door number, so "105 B" -- one door's
    mark -- and "STAIR 1" are never split.
    """
    from app.core.page_finder import TAG_RE

    doors: list[str] = []
    for part in _parts(tag, dash_ranges):
        if "~" in part or "^" in part:
            run = _range(part)
            if not run:
                return []
            doors += run
        elif TAG_RE.match(part):
            doors.append(part)
        else:
            return []
    return doors if len(doors) >= 2 else []


def _dash_is_in_the_marks(rows: list[DoorRow]) -> bool:
    """Whether this table writes a dash inside its door marks.

    A tower numbers its doors floor-dash-door, and there "10-12" is door 12 on
    the tenth floor, not doors 10, 11 and 12. It gives itself away two ways. A
    dashed mark that cannot be a run -- "10-01", "1-101", "A-12", "101-A".
    Or runs that cannot all be true at once: "02-03" and "02-04" both claim
    door 03, and Pleasant Camp's "10-20" and "10-30" both claim 10 to 20.
    """
    claimed: list[str] = []
    for row in rows:
        parts = _parts(row.door_tag, True)
        for part in parts:
            if "~" in part:
                run = _range(part)
                if not run:
                    return True
                claimed += run
            elif re.search(r"[A-Z]-\d|\d-[A-Z]", part, re.I):
                return True
            elif len(parts) == 1 and "^" not in part:
                claimed.append(part)
    return len(claimed) != len(set(claimed))


def one_row_per_door(rows: list[DoorRow]) -> tuple[list[DoorRow], list[str]]:
    """Rows with a listed door number split into one row per door, each
    carrying the whole row's spec. Returns (rows, the cells that were split).

    A range is not split where another row already holds one of its doors:
    "101 THRU 103" beside a row of its own for 102 is not doors 101 to 103."""
    dashes = not _dash_is_in_the_marks(rows)
    singles = {r.door_tag.strip() for r in rows if r.door_tag}
    out: list[DoorRow] = []
    split: list[str] = []
    for row in rows:
        tags = listed_tags(row.door_tag, dashes)
        ranged = any(c in _marked(row.door_tag or "", dashes) for c in "~^")
        if not tags or (ranged and singles & set(tags)):
            out.append(row)
            continue
        split.append(row.door_tag.strip())
        out.extend(row.model_copy(update={"door_tag": t}, deep=True) for t in tags)
    return out, split


def _split_run_on_tag(values: dict[str, str]) -> None:
    """Separate a door number from the room name that ran into its cell.

    Where a column boundary falls slightly wrong the neighbouring cell's text
    lands in the number's: "114 ALTERATIOM ROOM" becomes the door's name
    everywhere downstream, matches nothing on the plan, and is reported as a
    scheduled door that was never drawn.

    The words are *moved*, not dropped. They are the room this door comes from,
    and that cell is empty precisely because its text ended up here -- so
    trimming the tag and stopping would fix the number by losing the location.

    Only ever splits when the first token is tag-shaped on its own and what
    follows holds a real word. "105 B" is a mark and is joined before this runs.
    """
    tag = values.get("door_tag", "")
    found = _TRAILING_WORDS.match(tag.strip())
    if not found or not page_finder.TAG_RE.match(found.group(1)):
        return
    # "101 THRU 114" is a run of doors, not door 101 from room "THRU 114".
    if "^" in _marked(tag.strip(), False):
        return
    values["door_tag"] = found.group(1)
    if not values.get("from_space"):
        values["from_space"] = found.group(2).strip()


# A heading that survived into the rows. The first line is dropped by matching
# it against the joined header text, but a schedule with a stacked heading has a
# second line -- "DOOR NO. | W | SIZE HT | TYPE | MATL" -- that matches nothing
# and becomes a door. It is then reported as scheduled and never drawn, which is
# the most expensive wrong answer this service gives.
_HEADING_TAGS = frozenset(
    header_mapper.normalize(a)
    for field, aliases in header_mapper.HEADER_ALIASES if field == "door_tag"
    for a in aliases
) | {"DOOR", "MARK", "NO", "DOOR NO", "NUMBER", "TAG", "SYMBOL"}


def _is_heading_row(tag: str) -> bool:
    """Is this row's "door number" a label rather than a door?

    Two kinds, and both were being priced as doors. A stacked heading's second
    line lands in the rows as "DOOR NO."; and a schedule that groups its doors
    by storey prints "FIRST FLOOR" across the number column as a band, which
    came back four times over on one set.

    A door number always carries a digit -- that is what `TAG_RE` is built on
    and what the whole matcher relies on -- so a run of letters in the number
    column is a caption, whatever it says.
    """
    text = header_mapper.normalize(tag)
    if not text:
        return False
    if text in _HEADING_TAGS:
        return True
    return not any(ch.isdigit() for ch in text) and len(text) >= _MIN_LABEL_LEN


# Shorter than this and a letters-only mark could be a real door -- some sets
# letter their openings A, B, C.
_MIN_LABEL_LEN = 3


def _join_split_mark(tag: str) -> str:
    """"105 B" is door 105B. Everything downstream matches on this string.

    Left alone it fails twice over: the plan prints 105B, so the door is never
    located, and the schedule reads as though 105 and B were separate marks. On
    one 34-door schedule every single row was split this way.
    """
    found = _SPLIT_MARK.match(tag.strip())
    return f"{found.group(1)}{found.group(2)}" if found else tag


def _looks_like_header(cells: list[str], header_strings: list[str]) -> bool:
    norm_row = {header_mapper.normalize(c) for c in cells if c}
    norm_hdr = {header_mapper.normalize(h) for h in header_strings if h}
    if not norm_row or not norm_hdr:
        return False
    return len(norm_row & norm_hdr) >= max(2, len(norm_row) // 2)


def _one_reading_per_table(found: list[PageExtraction]) -> list[PageExtraction]:
    """Drop a table we have already read, however we came to read it twice.

    Looking for every schedule on a sheet means offering the locator several
    header bands, and more than one of them can land on the same table -- a
    stray band on one sheet produced a third "table" that was the left-hand
    schedule again, its rows sheared across the wrong columns.

    Door numbers settle it. Two readings of one page that share most of their
    numbers are one table, and the better reading is the one that understood
    more columns, then the one with more rows. Nothing here can merge two
    genuinely different schedules: side by side or stacked, they have entirely
    different door numbers.
    """
    # More columns breaks the remaining ties. Two readings of one table differ
    # by where they took the header from, and a stacked header read at the group
    # row yields one column where the sheet has three: "DETAILS JAMB SILL HEAD"
    # holding all three details in a single cell. Neither reading maps those to
    # a canonical field, so they tied, and the merged one won on list order --
    # losing the split on every set built that way. Between two readings of the
    # same rows, the one that resolved more columns has strictly more of the
    # sheet in it.
    #
    # Columns with no heading at all break a tie before that. A reading that
    # cut the table into slivers -- every value's left edge its own column --
    # has more columns, but most of them headed by nothing, and each heading
    # filed one sliver to the left of its values: WIDTH held the door type and
    # HEIGHT the width. A reading that found the sheet's columns heads them all.
    kept: list[PageExtraction] = []
    for extraction in sorted(
        found, key=lambda e: (-len({f for f in e.mapped if f}),
                              sum(1 for h in e.headers if not h.strip()),
                              -len(e.headers), -len(e.rows))
    ):
        tags = {r.door_tag for r in extraction.rows if r.door_tag}
        if tags and any(
            e.page == extraction.page
            and len(tags & {r.door_tag for r in e.rows if r.door_tag})
            > len(tags) / 2
            for e in kept
        ):
            log.info("dropping a second reading of the same table on page %s "
                     "(%d rows)", extraction.page, len(extraction.rows))
            continue
        kept.append(extraction)
    return sorted(kept, key=lambda e: (e.page, -len(e.rows)))


# Heading lines within this distance of a band already read are that band.
_SAME_LINE = 3.0


def _same_headings_again(items: list[TextItem], candidate: PageCandidate,
                         read_here: list[PageExtraction],
                         bands: list[PageCandidate]) -> list[PageCandidate]:
    """Further tables on a schedule sheet, found by their headings alone.

    A table of one or two doors has no column of door numbers to be found by,
    however plainly it is a door schedule. Storage King prints a STORAGE DOOR
    SCHEDULE of one door, A, over its DOOR SCHEDULE, under the same MARK /
    WIDTH / HEIGHT / DOOR TYPE / FRAME TYPE / REMARKS; it was never read, so
    the warehouse's overhead doors were never counted. The sheet itself says
    what it is: the line of headings of a schedule read on it, printed again.
    Its door numbers stand under the heading of that schedule's door column.
    """
    lines: dict[int, list[TextItem]] = {}
    for item in items:
        if item.horizontal:
            lines.setdefault(int(round(item.cy / _SAME_LINE)), []).append(item)
    taken = [b.header_y for b in bands]
    out: list[PageCandidate] = []
    for extraction in read_here:
        if "door_tag" not in extraction.mapped:
            continue
        tag_heading = " ".join(
            extraction.headers[extraction.mapped.index("door_tag")].split()).upper()
        for line in lines.values():
            if not repeats_heading([i.text for i in line], extraction.headers):
                continue
            y = min(i.y0 for i in line)
            if any(abs(y - t) <= 2 * _SAME_LINE for t in taken):
                continue
            tag = [i for i in line if " ".join(i.text.split()).upper() == tag_heading]
            if not tag:
                continue
            taken.append(y)
            out.append(PageCandidate(candidate.page, candidate.header_hits, y,
                                     0, tag[0].x0, 0, True,
                                     candidate.item_count))
    return out


def extract_pages(doc: PdfDoc, candidates: list[PageCandidate]) -> list[PageExtraction]:
    """Every schedule on every candidate page. A page that throws is recorded,
    not fatal.

    One sheet often stacks several schedules, so each candidate page is searched
    for all of its header rows rather than just the strongest.
    """
    out: list[PageExtraction] = []
    skipped: list[PageExtraction] = []
    rejected: list[PageExtraction] = []
    seen: set[tuple[int, int]] = set()

    def read(band: PageCandidate, *, repeated: bool = False) -> None:
        # Where the table sits, on both axes. Keyed on height alone, two
        # schedules printed side by side share a key and the second is
        # thrown away -- see page_finder.header_bands.
        key = (band.page, int(round(band.header_y)), int(round(band.tag_x)))
        if key in seen:
            return
        seen.add(key)
        try:
            extraction = extract_page(doc, band)
        except (TableNotFoundError, IndexError, ValueError) as exc:
            out.append(PageExtraction(
                band.page, ExtractionMethod.NONE, [], [],
                [f"page {band.page}: a table at y={band.header_y:.0f} "
                 f"could not be read ({exc})"],
            ))
            return

        if is_other_schedule(extraction.title):
            skipped.append(extraction)
            return

        # A table under a read schedule's own headings has nothing left to
        # prove but its doors -- see _same_headings_again.
        if repeated:
            if extraction.rows and "door_tag" in extraction.mapped:
                out.append(extraction)
            return
        if not looks_like_a_schedule(extraction.mapped, extraction.headers,
                                     extraction.rows):
            rejected.append(extraction)
            return
        out.append(extraction)

    for candidate in candidates:
        # This page already passed the structural gates, so the expensive
        # question -- is this a schedule sheet? -- is settled. Additional
        # tables on it can be admitted on a lower bar; a guestroom schedule
        # with seven rows is still a schedule.
        items = doc.text_items(candidate.page - 1)
        bands = page_finder.header_bands(
            items, candidate.page, min_tag_run=_SECONDARY_TAG_RUN,
        ) or [candidate]
        for band in bands:
            read(band)
        # And a table too short for any bar: one printed under the same
        # headings as a schedule read here -- see _same_headings_again --
        # whether or not its band was found.
        read_here = [e for e in out if e.page == candidate.page and e.rows]
        for band in _same_headings_again(items, candidate, read_here, bands):
            read(band, repeated=True)
        for extraction in [e for e in rejected if e.page == candidate.page]:
            if (extraction.rows and "door_tag" in extraction.mapped
                    and any(repeats_heading(extraction.headers, e.headers)
                            for e in read_here)):
                rejected.remove(extraction)
                out.append(extraction)

    # The test above is meant to remove junk that sits *alongside* a real
    # schedule. When it rejects everything, the page still passed the full
    # structural gates, so the strongest block is more likely a schedule we
    # mapped badly than a legend -- return it rather than nothing, and say so.
    if not any(e.rows for e in out) and rejected:
        best = max(rejected, key=lambda e: (len({f for f in e.mapped if f}),
                                            len(e.rows)))
        best.warnings.append(
            "Check these rows against the drawing before pricing."
        )
        out.append(best)

    out = _one_reading_per_table(out)

    # Only worth mentioning when it is the difference between rows and nothing:
    # otherwise it is noise on every multi-schedule sheet.
    if skipped and not any(e.rows for e in out):
        names = ", ".join(f"{e.title} ({len(e.rows)} rows)" for e in skipped)
        out.append(PageExtraction(
            skipped[0].page, ExtractionMethod.NONE, [], [],
            [f"Found no door schedule. Other schedules on this sheet: {names}."],
        ))
    return out




