"""Pipeline 2 -- the schedule set against the drawings.

Pipeline 1 answers "what does the schedule say". This one answers "and does the
building agree", which is the question that costs money when nobody asks it.

Deliberately separate from `app.pipeline`: it reuses that pipeline's result
rather than re-reading the schedule, so the two can never disagree about what
the schedule contained. It also makes no AI call on this path at all -- every
door here is placed from text the drawing already carries.
"""

from __future__ import annotations

import logging
import math
import time
from collections import Counter
from contextvars import ContextVar
from pathlib import Path

from app.config import get_settings
from app.core import (
    table_locator,
    dimensions,
    wall_tags,
    door_match,
    door_reconcile,
    page_finder,
    plan_index,
    swing_finder,
    tag_evidence,
)
from app.core.door_locator import DoorSighting, locate
from app.core.pdf_doc import PdfDoc
from app.schemas import (
    DetectedDoorOut,
    DoorSwing,
    DoorLocation,
    DoorRow,
    DoorSightingOut,
    PageRef,
    PlanAudit,
    ScanCost,
    SheetRef,
    UnreadRegion,
    UnscheduledDoorOut,
)

log = logging.getLogger(__name__)

# What the median door on a sheet measures, in points. Everything else is
# scaled off it from the schedule's own widths -- see app/core/dimensions.py.
_BASE_DOOR_PT = 36.0
# What share of a sheet's doors must be new before it is a different part of
# the building rather than the same rooms drawn again. A furniture plan repeats
# its floor plan almost exactly; a second storey repeats nothing.
_NEW_BUILDING_SHARE = 0.5
# How wide an opening must be, in leaf-lengths, before it can hold a pair.
# Halfway between one leaf and two, so slop in either measurement lands on
# the right side of it.
_PAIR_OPENING = 1.5
# How far a door's own swing may be from its printed number, in leaf
# lengths. Measured, and the drawings draw the line themselves. On a sheet
# that numbers its doors at the opening, eighteen of twenty tags sit
# 0.48-0.52 leaves from their own hinge and two more at 0.83-0.86. The next
# values are 1.52 and beyond, and those are the door next along. A sheet
# that numbers on leader lines has nothing nearer than 2.0.
#
# So one leaf sits in the gap: past it, the arc belongs to somebody else,
# and drawing this door on it is worse than leaving it unmeasured.
_TAG_REACH = 1.0
_DRY_RUN: ContextVar[bool] = ContextVar("plan_audit_dry_run", default=False)
# Below this share of the schedule shown on the sheets found by door number,
# the sheets named as floor plans are searched as well.
_FEW_SHOWN = 0.5
# Fewer door numbers than this found as text on a sheet do not say where its
# floor plan is or how big its doors are; the model is asked both
# (app/ai/sheet_survey.py).
_MIN_MARKS_TO_BOUND = 3
# The door a printed scale is turned into points with, where the schedule
# gives no widths: a 3'-0" leaf, the commonest there is.
_ASSUMED_DOOR_FT = 3.0
# Floor plans that are pictures, read whole by the vision pass when the text
# placed too few doors -- see `audit`. More can be asked for by name.
_MAX_PICTURE_PLANS = 1
# Below this many pieces of text, a page's drawing cannot be read as text. A
# sheet whose lettering was drawn as lines keeps only its title block: 20 to 58
# pieces on every plan of one such set, where vector sheets in the other sets
# carry 70 and up. A scan carries none at all.
_UNREADABLE_SPANS = 60

_COVERAGE_NOTE = (
    "Doors are matched by their number as printed on the floor plans. This "
    "finds a door the schedule left out only if it is tagged on the drawing. "
    "A door drawn with no tag at all cannot be seen this way."
)
_DETECT_NOTE = (
    "Doors were found as shapes on the drawing, so a door with no number can "
    "be seen. Measured on one sheet with 36 known doors: 94% were found. The "
    "type comes from the model and is not verified against anything -- treat a "
    "door with no number as something to look at, not as a fact."
)


class NoDoorScheduleError(RuntimeError):
    def __init__(self, pages_scanned: int):
        self.pages_scanned = pages_scanned
        super().__init__(
            f"No door schedule found in this set - scanned {pages_scanned} pages. "
            "The audit compares the schedule against the plans, so it needs both."
        )


# `_plan_per_level` used to elect one "lead" sheet per storey by greedy set
# cover, and it was removed. It measured each sheet against its own size, so
# two sheets contributing the same eight doors got opposite answers -- BMK's
# A3.11 was taken and A3.12 rejected on nothing but A3.12 being the larger
# drawing. It also denied CR1.01, carrying 51 doors, by a margin of 1.5.
#
# A reader opening a set wants to know which tabs have doors on them. That is
# `scanned`, it needs no election, and it cannot be wrong.
def _sheets_worth_scanning(plans, tags_on: dict[int, set[str]]):
    """The sheets that are each a different part of the building.

    A set draws the same rooms over and over: an overall floor plan, then
    enlargements of its halves, then the same floor again for finishes. The
    same door is on all of them, and scanning all of them pays several times
    for one answer -- on one project 97 tiles where 12 covered every door,
    $3.78 against $0.47.

    Plain set-cover fixed the gross waste and left a subtler version of it. On
    a 37-door set the floor plan carried 36 and the furniture plan was then
    scanned in full to reach the one door left over: eight tiles for one door,
    half the bill, and 22 duplicate answers that contradicted the floor plan
    about what kind of door each was.

    So the test is not "does this sheet add a door" but "is this sheet a
    different part of the building". A redraw shares nearly all its doors with
    a sheet already chosen; another floor shares almost none:

        A8.1 FINISH & FURNITURE PLAN   35 of 36 doors also on A2.1  -> redraw
        A-102 SECOND FLOOR PLAN         0 of 24 doors also on A-101 -> scan it

    Whatever is skipped is named to the caller, never dropped quietly.
    """
    by_page = {s.page: s for s in plans}
    pages = [p for p in tags_on if p in by_page and tags_on[p]]
    if not pages:
        # No door number was found on any of them as text -- a scanned set,
        # or one that draws its numbers as linework. Sweeping a sheet with
        # nothing known on it is a whole-page scan, about 60 tiles, so none is
        # read here; the person chooses which to read (POST .../reprocess).
        return [], [s.number or f"p{s.page}" for s in plans]

    # The sheet showing the most doors is the main plan by definition.
    pages.sort(key=lambda p: (-len(tags_on[p]), p))
    chosen = [by_page[pages[0]]]
    covered = set(tags_on[pages[0]])

    for page in pages[1:]:
        tags = tags_on[page]
        fresh = tags - covered
        if len(fresh) < len(tags) * _NEW_BUILDING_SHARE:
            continue
        chosen.append(by_page[page])
        covered |= tags

    # A door on none of the chosen sheets is not a redraw -- it is a door with
    # nowhere to be measured. This happens where a set prints a few doors only
    # on a sheet the overlap rule rejected: one project's exit plans carry six
    # doors (150, 160, 172, 174, 175, 177) that appear on no other drawing,
    # while sharing enough of their other doors to read as copies.
    #
    # So having decided which sheets are worth reading whole, add whatever else
    # is needed to reach the stragglers -- fewest sheets first, so one sheet
    # holding five leftovers is preferred to five sheets holding one each.
    leftover = {t for tags in tags_on.values() for t in tags} - covered
    while leftover:
        page = max(pages, key=lambda p: (len(tags_on[p] & leftover), -p))
        gained = tags_on[page] & leftover
        if not gained:
            break
        chosen.append(by_page[page])
        covered |= tags_on[page]
        leftover -= gained

    chosen.sort(key=lambda s: s.page)
    picked = {s.page for s in chosen}
    skipped = [s.number or f"p{s.page}" for s in plans if s.page not in picked]
    log.info("plan_scan will read %s and skip %s",
             [s.number for s in chosen] or "nothing", skipped or "nothing")
    return chosen, skipped


def _read_schedule(doc: PdfDoc, sheets, pages_scanned: int):
    """The door schedule, found the same way the schedule read finds it.

    This audit used to carry its own rules for picking the schedule, and two
    sets of rules for one question give two answers. It asks `detect` now --
    the sheet index first, every table weighed -- so a schedule the read
    accepts is the schedule the audit sets against the plans, and one it
    rejects is rejected here too.

    `sheets` is no longer needed for this; it is kept for the caller.
    """
    from app.pipeline import detect

    located = detect(doc)
    tables = [e for _, e in (located.found or located.unsure)]
    if not tables:
        raise NoDoorScheduleError(pages_scanned)
    return _every_door(tables)


def _schedule_table(doc: PdfDoc, page: int
                    ) -> dict[int, list[tuple[float, float, float, float]]]:
    """Every schedule table on this page, so none is mistaken for a drawing.

    All of them, not the strongest. A sheet that prints its schedule in two
    halves side by side needs both blanked out: blanking only the left one, the
    audit went straight on to "find" doors 118-126 stacked in a neat column
    inside the right one, and again called it agreement.

    Empty when a table cannot be measured -- better to search a page twice than
    to blank out part of a plan.
    """
    if not page:
        return {}
    try:
        items = doc.text_items(page - 1)
        rulings = doc.rulings(page - 1)
        bands = (page_finder.header_bands(items, page)
                 or [page_finder.score_page(items, page)])
    except Exception:  # noqa: BLE001 - a page we cannot read is not fatal
        return {}

    boxes: list[tuple[float, float, float, float]] = []
    for band in bands:
        try:
            grid, _headers = table_locator.locate_table(
                items, rulings, band.header_y, band.tag_x)
        except Exception:  # noqa: BLE001 - one unreadable table is not fatal
            continue
        # The table ends at its last ruled row. Taking instead the lowest text
        # that happens to fall inside one of its columns reaches all the way
        # down the sheet -- the plan sits under the table and shares its x
        # range -- and blanks out the very drawing we came to search.
        if grid.row_bounds:
            bottom = grid.row_bounds[-1]
        else:
            inside = [i.y1 for i in items
                      if i.horizontal and i.cy > grid.header_bottom
                      and grid.column_of(i.x0) is not None]
            bottom = max(inside, default=grid.header_bottom)
        boxes.append((grid.left, grid.header_top, grid.right, bottom))

    if not boxes:
        log.info("plan_audit could not measure the schedule on page %d; its "
                 "own door numbers may be read as doors on the drawing", page)
        return {}
    log.info("plan_audit will ignore %d schedule table(s) on page %d: %s",
             len(boxes), page,
             ["x %.0f-%.0f y %.0f-%.0f" % (b[0], b[2], b[1], b[3])
              for b in boxes])
    return {page: boxes}


def _every_door(found: list) -> tuple[list[DoorRow], int]:
    """All the doors the set schedules, not the biggest table's doors.

    One sheet can carry a schedule in two halves printed side by side -- doors
    101-117 on the left, 118-126 on the right. Auditing the winner alone left
    ten of that project's twenty-five doors never looked for on the drawings,
    and nothing said so. Every table here has already been judged to be a door
    schedule, so every one counts; a door number met twice is counted once.
    """
    doors = sorted(found, key=lambda e: e.page)
    rows: list[DoorRow] = []
    seen: set[str] = set()
    for extraction in doors:
        for row in extraction.rows:
            if row.door_tag and row.door_tag in seen:
                continue
            if row.door_tag:
                seen.add(row.door_tag)
            rows.append(row)

    page = doors[0].page
    log.info("plan_audit read %d schedule(s) from page %d: %d doors",
             len(doors), page, len(rows))
    return rows, page


def _fraction(location, width: float, height: float) -> DoorLocation:
    return DoorLocation(
        page=location.page, sheet=location.sheet,
        x0=location.x0 / width, y0=location.y0 / height,
        x1=location.x1 / width, y1=location.y1 / height,
    )


def _out(sighting: DoorSighting, sizes: dict[int, tuple[float, float]]) -> DoorSightingOut:
    return DoorSightingOut(
        tag=sighting.tag,
        confidence=sighting.confidence,
        locations=[
            _fraction(c, *sizes[c.page]) for c in sighting.candidates
            if c.page in sizes
        ],
    )


def _kind(leaves: int, width_ft: float | None, per_foot: float | None,
          radius: float) -> str:
    """Single or pair, from the drawing and the schedule together.

    A pair hangs two leaves in one opening, so the opening is two leaves wide.
    The drawing gives the leaf -- the arc's radius -- and the schedule gives
    the opening. When they agree the answer is certain, and when the schedule
    says three feet no arrangement of arcs makes it a pair.

    Geometry alone could not do it. On one sheet it called 102B and 136B pairs
    -- both 3'-0" singles -- and missed 114, the only 6'-0" opening on the
    plan. What fooled it was the next door along standing about one leaf away,
    which is a distance nothing in a single arc can distinguish from a jamb.
    """
    if width_ft and per_foot:
        opening = width_ft * per_foot
        return "double_swing" if opening >= radius * _PAIR_OPENING else "single_swing"
    # No width to check against: fall back to what the arcs suggest.
    return "double_swing" if leaves >= 2 else "single_swing"


def _measure_from_tags(doc: PdfDoc, plans, sightings, rows, sizes,
                       want_shape: str = "") -> list[DetectedDoorOut]:
    """Measure each door's swing starting from its printed number. No AI.

    The detector exists to find doors nobody numbered. But every door that IS
    numbered has already been found, for nothing, by `door_locator` -- and a
    door tag is printed at its door. So the tag is as good a starting point as
    a model's guess, and it is free and exact.

    That gives the same measured swing, leaf length and box the paid pass
    produces, on every numbered door, at no cost: on one sheet 27 of its 36
    doors come back with a fitted arc this way.

    What it cannot do is see a door with no number on it. That is the one thing
    the model is for, and why this does not replace it.

    `want_shape` is the mark this set draws its door numbers in -- "circle",
    "hexagon", "diamond", "square" -- named by the person who has the drawing
    open. Given one, it is the test rather than a tidy-up afterwards: a number
    not drawn in that mark, or with no door beside it, is not a door and never
    becomes a sighting. Left empty, the convention is learned from the sheet
    and applied per door as before -- see `_drop_wrong_shape`.

    Two things on one sheet are what this is for. On Austin OBGYN's A2.1 the
    same number is printed twice: once in a circle, where it is the door, and
    once bare a few inches away, where it is the room -- 15 of its 37 doors
    collide with a room that way, and nothing but the circle separates them.
    And a circle alone is not enough either, because that sheet draws its
    wall-type tags in circles too. What settles those is the second half of the
    rule: measured there, every circled mark that is a real door has its swing
    0.46 to 0.72 leaf-lengths away, while the circled wall tags have no door
    beside them at all.
    """
    widths = [r.door_width for r in rows if r.door_width]
    median_ft = dimensions.median_width_ft(widths)
    by_tag = {
        r.door_tag: {k: v for k, v in
                     {**r.model_dump(exclude={"extra"}), **r.extra}.items()
                     if isinstance(v, str) and v and k != "door_tag"}
        for r in rows if r.door_tag
    }

    # The number's own rectangle travels with its centre. The centre is what
    # finds the arc; the rectangle is what a viewer highlights, and it used to
    # be discarded here -- so a door whose swing was measured kept only the
    # arc's box and nothing that said where its number was printed.
    seeds: dict[int, list[tuple[str, float, float, tuple]]] = {}
    for sighting in sightings:
        for c in sighting.candidates:
            width, height = sizes.get(c.page, (0.0, 0.0))
            if width and height:
                seeds.setdefault(c.page, []).append(
                    (sighting.tag, (c.x0 + c.x1) / 2, (c.y0 + c.y1) / 2,
                     (c.x0, c.y0, c.x1, c.y1)))

    # Every sheet, not a chosen few. Reading only the sheet with the most doors
    # on it costs the arcs: that sheet is the overall plan, where a door is a
    # few points across and its swing is drawn over by dimensions and hatching.
    # The enlargement of the same rooms is the drawing that can actually be
    # measured -- on one project the two enlarged sheets held 11 of the 13
    # swings found, and selecting sheets by door count threw both away.
    #
    # So measure the door wherever it is drawn, and decide afterwards which
    # drawing to believe. `_group_by_door` does that.
    sheet_of = {s.page: (s.number or f"p{s.page}") for s in plans}
    scale_of: dict[int, float] = {}

    out: list[DetectedDoorOut] = []
    # Whether a door is actually drawn where each number sits, aligned to
    # `out`. Kept beside it rather than on the model: it is evidence about the
    # reading, not something a caller should be told.
    beside: list[bool] = []
    for page, found in seeds.items():
        if page not in sheet_of:
            continue
        width, height = sizes[page]
        points = [(x, y) for _tag, x, y, _box in found]
        radius = swing_finder.calibrate(doc, page, points)
        door_pt = radius if radius else _BASE_DOOR_PT
        # The calibrated leaf length *is* the scale, measured off the drawing.
        # Zero where calibration found nothing, which ranks the sheet last
        # rather than pretending the fallback figure was measured.
        scale_of[page] = radius or 0.0
        per_foot = (radius / median_ft) if (radius and median_ft) else None
        # Whose arc is it, not how near is it -- see arcs_for_tags. A fixed
        # reach cannot serve a sheet that numbers at the opening and one that
        # numbers on leader lines, and this project has both.
        arcs = swing_finder.arcs_for_tags(doc, page, points, expected_r=radius,
                                          door_pt=door_pt)

        for (tag, x, y, box), arc in zip(found, arcs):
            at_opening = False
            # The mark the number is drawn in, measured -- not the glyph's own
            # rectangle. Where the set was named, a number drawn in anything
            # else is a room number or a keynote and is dropped here, before
            # anything is measured, rather than filtered out downstream.
            mark = wall_tags.enclosure(doc, page, x, y, box[3] - box[1])
            if want_shape and (mark is None or mark.shape != want_shape):
                continue
            half = door_pt / 2
            entry = DetectedDoorOut(
                location=DoorLocation(
                    page=page, sheet=sheet_of[page],
                    x0=(x - half) / width, y0=(y - half) / height,
                    x1=(x + half) / width, y1=(y + half) / height),
                type="unknown", tag=tag, schedule=by_tag.get(tag, {}),
                confidence="unique",
                tag_box=DoorLocation(
                    page=page, sheet=sheet_of[page],
                    x0=(mark.x0 if mark else box[0]) / width,
                    y0=(mark.y0 if mark else box[1]) / height,
                    x1=(mark.x1 if mark else box[2]) / width,
                    y1=(mark.y1 if mark else box[3]) / height),
                tag_shape=mark.shape if mark else "",
            )
            # No fixed cap here any more. arcs_for_tags refuses an arc whose
            # own nearest number is somebody else, which is the real test --
            # and it lets a leadered number reach as far as it needs to.
            if arc is not None:
                entry.location = DoorLocation(
                    page=page, sheet=sheet_of[page],
                    x0=arc.x0 / width, y0=arc.y0 / height,
                    x1=arc.x1 / width, y1=arc.y1 / height)
                entry.source = "geometry"
                entry.arc = DoorSwing(
                    hinge_x=arc.hinge_x, hinge_y=arc.hinge_y,
                    radius=arc.radius, start_deg=arc.start_deg,
                    end_deg=arc.end_deg, residual=arc.residual)
                leaves = swing_finder.leaves_at(doc, page, x, y,
                                                expected_r=radius,
                                                door_pt=door_pt)
                entry.type = _kind(
                    leaves, dimensions.parse_feet(
                        (by_tag.get(tag) or {}).get("door_width", "")),
                    per_foot, radius or arc.radius)
                if entry.type == "double_swing":
                    mate = swing_finder.other_leaf(doc, page, arc, radius,
                                                   door_pt)
                    if mate:
                        entry.other_leaf = DoorSwing(
                            hinge_x=mate.hinge_x, hinge_y=mate.hinge_y,
                            radius=mate.radius, start_deg=mate.start_deg,
                            end_deg=mate.end_deg, residual=mate.residual)
                        entry.location = DoorLocation(
                            page=page, sheet=sheet_of[page],
                            x0=min(arc.x0, mate.x0) / width,
                            y0=min(arc.y0, mate.y0) / height,
                            x1=max(arc.x1, mate.x1) / width,
                            y1=max(arc.y1, mate.y1) / height)
                if per_foot:
                    entry.measured_width = dimensions.feet_inches(
                        arc.radius / per_foot)
            else:
                # No arc, so ask whether a door panel is drawn beside the
                # number at all -- a slider, a pocket or a cased opening has
                # no swing but still has a leaf. Recorded as evidence only:
                # the *type* stays unknown, because nothing here measured one.
                #
                # `find_leaf`, not `leaves_at`. The latter counts arcs, so in
                # this branch -- reached only because no arc was fitted -- it
                # can only ever answer zero, and every door drawn without a
                # swing was condemned for not having one. On Austin OBGYN that
                # was five properly circled doors, 110, 113, 114, 118 and 122,
                # each with a 17-25 pt panel plainly drawn at its opening.
                at_opening = swing_finder.find_leaf(
                    doc, page, x, y, door_pt=door_pt) is not None
            near = arc is not None or at_opening
            # Half the rule, and the half a shape cannot supply: a door mark
            # sits at an opening. A wall tag is drawn in the same circle and
            # has nothing beside it.
            if want_shape and not near:
                continue
            entry.sheet_scale = round(scale_of[page], 2)
            out.append(entry)
            beside.append(near)

    if want_shape:
        # Both tests have already been applied to every sighting, and applied
        # strictly. Learning a convention now would only second-guess the one
        # we were given.
        log.info("plan_audit kept %d number(s) drawn in a %s with a door "
                 "beside them", len(out), want_shape)
    else:
        out = _drop_far_from_doors(out, beside)
        out = _drop_wrong_shape(out)
    _group_by_door(out)
    counted = [d for d in out if d.primary]
    log.info("plan_audit measured %d drawing(s) of %d door(s), %d with a "
             "fitted swing", len(out), len(counted),
             sum(1 for d in counted if d.arc))
    return out


# How many numbers must share an enclosure before it is this set's door-tag
# convention rather than a coincidence. Measured across thirteen sets: where a
# set marks its doors, the shape appears 22 to 153 times; where it does not,
# the stray enclosures number one to thirteen. Five sits in that gap, and the
# rule below is safe either way -- a door with no correctly-shaped sighting
# keeps the ones it has.
_MIN_SHAPED_TAGS = 5


def _drop_far_from_doors(doors: list[DetectedDoorOut],
                        beside: list[bool]) -> list[DetectedDoorOut]:
    """Drop numbers with no door beside them.

    A schedule number matches text on a plan, and a plan numbers its rooms with
    the same numbers it gives their doors: "A115" is both the classroom and the
    door into it. One school set schedules 109 doors and this pass found 354,
    because every room number on the overall plan matched.

    What tells them apart is not the character -- it is that a door mark sits at
    an opening and a room number sits in the middle of the floor. We already
    measure the openings: an arc fitted to the swing, or a leaf where there is
    no swing to fit.

    Decided per door, for the same reason as `_drop_wrong_shape`: a door drawn
    at a scale too small to measure has neither arc nor leaf on that sheet, and
    would otherwise be thrown away for being drawn badly. A door with an opening
    beside it *somewhere* keeps those sightings and loses the rest; a door with
    none anywhere keeps what it has.
    """
    at_an_opening = {d.tag for d, near in zip(doors, beside) if d.tag and near}
    if not at_an_opening:
        return doors
    kept = [d for d, near in zip(doors, beside)
            if near or d.tag not in at_an_opening]
    if len(kept) != len(doors):
        log.info("plan_audit: dropped %d number(s) with no door drawn beside "
                 "them, where the same door is at an opening elsewhere",
                 len(doors) - len(kept))
    return kept


def _drop_wrong_shape(doors: list[DetectedDoorOut]) -> list[DetectedDoorOut]:
    """Drop numbers that are not drawn the way this set draws a door number.

    A plan is covered in short numbers and a door mark is only one of them. A
    room is numbered too, and with the same numbers: one school set schedules
    109 doors and this pass found 354, because every room number on the overall
    plan matched a door in the schedule. An estimator reading that sheet is
    never confused, because the drawing says which is which -- the door numbers
    are in bubbles and the room numbers are bare.

    So: learn the enclosure this set puts its door numbers in, and prefer it.
    Measured, the convention is never in doubt where one exists:

        A-103 … A-106, A-112 … A-114   100% circles     the door tags
        A-101, A-102  OVERALL PLAN      79 bare         the room numbers
        A-703, A-704  GRAPHICS PLAN     92              a signage sheet

    Nothing about circles is written down anywhere: `enclosure_shape` bins the
    angles of the edges around a glyph, so a hexagon is {0, 60, 120} and the
    next set's convention is whatever that set uses.

    Decided per door, not per document, and this is the part that matters. A
    door is routinely bubbled on one sheet and printed bare on another, so
    dropping every bare number outright takes away doors whose only sighting is
    bare -- one set lost 62 of its 63 doors that way, another 57 of 127. A door
    that has a properly drawn tag somewhere keeps those and loses its bare
    duplicates; a door that is only ever printed bare keeps what it has.

    It also settles which sheets count, without a rule about sheet titles. A
    graphics plan and a fire-lane plan carry no door-shaped numbers and fall
    away on their own, while a set whose only plans are titled "ENLARGED FLOOR
    PLAN" keeps every one of them.
    """
    shapes = Counter(d.tag_shape for d in doors if d.tag_shape)
    if not shapes:
        return doors
    convention, seen = shapes.most_common(1)[0]
    if seen < _MIN_SHAPED_TAGS:
        # A handful of enclosures on a set that marks its doors bare: one had a
        # single boxed number against 62 plain ones. Reading that as the
        # convention would throw the set away.
        return doors

    properly_drawn = {d.tag for d in doors
                      if d.tag and d.tag_shape == convention}
    kept = [d for d in doors
            if d.tag_shape == convention or d.tag not in properly_drawn]
    if len(kept) != len(doors):
        log.info("plan_audit: this set draws its door numbers in a %s; "
                 "dropped %d number(s) drawn otherwise where the same door is "
                 "marked properly elsewhere", convention, len(doors) - len(kept))
    return kept


def _group_by_door(doors: list[DetectedDoorOut]) -> None:
    """One door, one line -- whichever sheet drew it best.

    The same door is drawn on several sheets and each drawing was measured, so
    an 85-door project produced 144 rows. Deleting the extras is the wrong fix:
    the viewer needs them to draw the door on whatever sheet is open, and the
    sheet with the most doors on it is rarely the sheet that measured them
    best. So keep every drawing and elect one of them.

    The election, in order:

      1. a drawing with a fitted swing beats one without -- a measurement beats
         an assumption, whatever sheet either came from
      2. then the larger scale, because a door drawn twice the size was read
         with twice the certainty
      3. then the earlier sheet, so the answer does not move between runs

    Marks the winner `primary` and gives every drawing of that door the same
    `also_on` list, smallest scale first: overall plan, partial, enlargement.
    """
    by_tag: dict[str, list[DetectedDoorOut]] = {}
    for door in doors:
        if door.tag:
            by_tag.setdefault(door.tag, []).append(door)

    for drawings in by_tag.values():
        best = max(drawings, key=lambda d: (d.arc is not None, d.sheet_scale,
                                            -d.location.page))
        # Smallest scale first is the order a set is read in: the overall plan
        # tells you where the door is, the enlargement tells you what it is.
        chain = [d.location.sheet for d in
                 sorted(drawings, key=lambda d: (d.sheet_scale,
                                                 d.location.page))]
        for door in drawings:
            door.primary = door is best
            door.also_on = chain
            # Which of `also_on` won, said once rather than worked out by every
            # caller that wants to send a person to the sheet a door is counted
            # on. On a repeat it names the primary's sheet; on the primary, its
            # own.
            door.counted_on = best.location.sheet


async def _detect(doc: PdfDoc, plans, sightings, rows, sizes,
                  budget_usd: float | None, names: dict[int, str],
                  every_sheet: bool = False, sweep=(),
                  regions: dict[int, list[tuple[float, float, float, float]]] | None = None,
                  unread: list[UnreadRegion] | None = None
                  ) -> tuple[list[DetectedDoorOut], ScanCost, list[str]]:
    """Find the doors as shapes, and match each to the schedule door beside it.

    Measured on one sheet with 36 known doors: 94% of them found, and the boxes
    land on the doors rather than on their number labels. Two things earned
    that, and both are worth keeping when this is tuned again:

      zoom   a door must be about 160 px in the picture the model sees. At 80 px
             recall was 78% and the boxes landed in the middle of open rooms.
      point  ask where the door *is*, not for a rectangle around it. Asked for a
             rectangle, one model returned a lattice of identical boxes stepping
             down a column, every one "high confidence".

    The box's size never comes from the model, which has no way to know it. It
    comes from the schedule -- so a pair written "(2)3' - 0"" is drawn twice the
    width of a single.
    """
    from app.ai.client import AiUpstreamError
    from app.ai.plan_scan import scan_sheet

    settings = get_settings()
    widths = [r.door_width for r in rows if r.door_width]
    median_ft = dimensions.median_width_ft(widths)
    spans = {
        r.door_tag: dimensions.door_span_pt(r.door_width, median_ft, _BASE_DOOR_PT)
        for r in rows if r.door_tag
    }
    # The schedule row for each door, so the panel that opens when one is
    # clicked can show what the schedule says without a second request.
    by_tag = {
        r.door_tag: {k: v for k, v in
                     {**r.model_dump(exclude={"extra"}), **r.extra}.items()
                     if isinstance(v, str) and v and k != "door_tag"}
        for r in rows if r.door_tag
    }

    by_page: dict[int, list[tuple[float, float]]] = {}
    tags_on: dict[int, set[str]] = {}
    for sighting in sightings:
        for candidate in sighting.candidates:
            width, height = sizes.get(candidate.page, (0.0, 0.0))
            if width and height:
                by_page.setdefault(candidate.page, []).append(
                    ((candidate.x0 + candidate.x1) / 2 / width,
                     (candidate.y0 + candidate.y1) / 2 / height))
                tags_on.setdefault(candidate.page, set()).add(sighting.tag)

    cost = ScanCost(model=settings.ai_detect, dry_run=_DRY_RUN.get(False))
    found: list[DetectedDoorOut] = []
    warnings: list[str] = []
    cache: dict[str, list[dict]] = {}

    # Sheets a person named are read whole, every one of them. They named them
    # because the election got it wrong -- on one set it skipped every plan,
    # because none printed its door numbers as text -- so it does not get a
    # second vote.
    chosen, skipped = ((list(plans), []) if every_sheet
                       else _sheets_worth_scanning(plans, tags_on))
    # Floor plans that are pictures, read whole. Nothing on them can be found
    # by number, so the election above never sees them -- see `audit`.
    have = {s.page for s in chosen}
    swept = [s for s in sweep if s.page not in have]
    chosen = sorted(chosen + swept, key=lambda s: s.page)
    swept_names = {s.number or f"p{s.page}" for s in swept}
    skipped = [s for s in skipped if s not in swept_names]
    scanned_tags = {t for s in chosen for t in tags_on.get(s.page, set())}
    if skipped and not chosen:
        # Not "the same rooms as a sheet being scanned": none is being scanned.
        warnings.append(
            "No door number could be read on " + ", ".join(skipped)
            + ", so no sheet was read for doors. Choose the sheets to read.")
    elif skipped:
        warnings.append(
            "Skipped " + ", ".join(skipped) + ": "
            + ("that sheet draws" if len(skipped) == 1 else "those sheets draw")
            + " the same rooms as a sheet being scanned, so every door on "
            + ("it is" if len(skipped) == 1 else "them is")
            + " already accounted for."
        )
    # Named, never dropped quietly: these doors are on the drawings and were
    # found there by number, but the sheet they are on is not being looked at,
    # so no shape will be detected for them.
    elsewhere = sorted({t for tags in tags_on.values() for t in tags}
                       - scanned_tags)
    if elsewhere:
        where = {
            tag: "/".join(sorted({names.get(page, f"p{page}")
                                  for page, tags in tags_on.items()
                                  if tag in tags}))
            for tag in elsewhere
        }
        warnings.append(
            "Not looked for as a shape: " + ", ".join(
                f"{tag} (on {where[tag]})" for tag in elsewhere)
            + " -- printed only on a sheet that is not being scanned."
        )

    # The second model, for a sheet the first could not read. Its own cache:
    # the cache is keyed on the tile's picture alone, and sharing it would hand
    # the second model the first one's answers.
    fallback = (getattr(settings, "ai_detect_fallback_model", "") or "").strip()
    if fallback == cost.model:
        fallback = ""
    fallback_cache: dict[str, list[dict]] = {}
    models = [cost.model]

    # Measure every sheet before photographing any. The zoom is chosen to put
    # a door near 160 px, and that needs to know how big a door is *here*:
    # assuming 36 pt everywhere put an AT&T door -- drawn at 1/16" scale,
    # 27 pt wide -- at about 120 px, in the range where the model starts
    # missing them. This costs nothing; it reads arcs already in the file.
    prepared = []
    for sheet in chosen:
        width, height = doc.page_size(sheet.page - 1)
        known = by_page.get(sheet.page, [])
        radius = swing_finder.calibrate(
            doc, sheet.page, [(x * width, y * height) for x, y in known])
        # The fitted radius IS the door's width: a swing arc is struck from the
        # hinge with the leaf as the radius, so the leaf's length is the radius.
        # Doubling it here told the renderer every door was twice its real size,
        # which put all six projects at about 80 px a door instead of 160 -- the
        # difference between finding 78% of them and 94%.
        door_pt = radius if radius else _BASE_DOOR_PT
        per_foot = (radius / median_ft) if (radius and median_ft) else None
        if radius:
            log.info("plan_scan page %s: doors measure %.0f pt across, so the "
                     "sheet is rendered for that rather than the assumed %.0f",
                     sheet.page, door_pt, _BASE_DOOR_PT)
        # Where a person sent back part of a sheet, only that part.
        area = [(r[0] * width, r[1] * height, r[2] * width, r[3] * height)
                for r in (regions or {}).get(sheet.page, [])] or None

        if len(known) < _MIN_MARKS_TO_BOUND and not cost.dry_run:
            # Too few door numbers on this sheet are text to say where its plan
            # is or how big its doors are -- a scan, or lettering drawn as
            # lines. The model is asked both: where the floor plan is, and the
            # scale printed for it. See app/ai/sheet_survey.py.
            survey = await _survey(doc, sheet.page, [cost.model, fallback], cost, models)
            if survey is not None:
                drawn = survey.door_pt(median_ft or _ASSUMED_DOOR_FT)
                if drawn and not radius:
                    door_pt = drawn
                    per_foot = survey.inches_per_foot * 72
                    log.info("plan_scan page %s: printed at %s, so a door is "
                             "drawn %.0f pt across", sheet.page, survey.scale, door_pt)
                if survey.box and not area:
                    # One or two stray numbers are not the plan; the plan is.
                    known = []
                    area = [survey.box]
        prepared.append((sheet, width, height, known, radius, door_pt,
                         per_foot, area))

    # The limit is the work. Every sheet chosen is priced before a tile is
    # sent, and the pass may spend that plus headroom -- so a sheet the pass
    # chose is read whole. A fixed $1.50 stopped passes part-way: one scanned
    # floor plan alone is about $1.60, and the doors on the part not read were
    # missing with no way to read just that part. A limit named on the request
    # still holds; the settings' maximum is a backstop against a loop bug.
    settings = get_settings()
    budget_named = budget_usd is not None
    planned = 0.0
    for sheet, _w, _h, known, _r, door_pt, _pf, area in prepared:
        plan = await scan_sheet(doc, sheet.page, known, door_pt=door_pt,
                                spans=spans, dry_run=True, regions=area)
        planned += plan.predicted_usd
    if budget_usd is None:
        budget_usd = min(planned * settings.detect_headroom,
                         settings.detect_max_usd)
    log.info("plan_scan: %d sheet(s) priced at $%.2f; this pass may spend $%.2f",
             len(prepared), planned, budget_usd)

    def tally(report) -> None:
        cost.predicted_usd += report.predicted_usd
        cost.tiles_planned += report.tiles_planned
        cost.tiles_sent += report.tiles_sent
        cost.prompt_tokens += report.prompt_tokens
        cost.completion_tokens += report.completion_tokens
        # Each report priced on the model it called; the running total, so the
        # next sheet's limit counts what this one spent -- the limit is for the
        # request, not for each sheet.
        cost.estimated_usd += report.estimated_usd

    for sheet, width, height, known, radius, door_pt, per_foot, area in prepared:
        report = await scan_sheet(doc, sheet.page, known,
                                  door_pt=door_pt,
                                  spans=spans, dry_run=cost.dry_run, cache=cache,
                                  budget_usd=budget_usd,
                                  spent_usd=cost.estimated_usd,
                                  regions=area)
        cost.sheets += 1
        tally(report)
        confirmed, unverified = _shapes_on(
            doc, sheet, width, height, radius, door_pt, per_foot, report,
            sightings, spans, by_tag)
        few_as_text = len(tags_on.get(sheet.page, set())) < _MIN_MARKS_TO_BOUND
        if few_as_text and not cost.dry_run:
            confirmed, unverified = await _number_doors(
                doc, sheet.page, width, height, door_pt, confirmed + unverified,
                by_tag, cost.model, cost, models)

        # The first model named none of this sheet's scheduled doors, or under
        # half of the ones printed on it as text: read it again with the second.
        expected = len(tags_on.get(sheet.page, set()))
        named = sum(1 for d in confirmed if d.tag)
        if (fallback and not cost.dry_run
                and (named == 0 or (expected and named < expected * _FEW_SHOWN))):
            if not budget_named:
                # The limit was worked out for the first model only. Widen it
                # by this sheet at the second model's price, under the same
                # backstop; a limit named on the request still holds.
                extra = await scan_sheet(doc, sheet.page, known, door_pt=door_pt,
                                         spans=spans, dry_run=True, regions=area,
                                         model=fallback)
                budget_usd = min(budget_usd + extra.predicted_usd * settings.detect_headroom,
                                 settings.detect_max_usd)
            log.info("plan_scan page %s: %s named %d of %d scheduled door(s); "
                     "reading it again with %s", sheet.page, cost.model, named,
                     expected, fallback)
            try:
                second = await scan_sheet(doc, sheet.page, known,
                                          door_pt=door_pt, spans=spans,
                                          cache=fallback_cache,
                                          budget_usd=budget_usd,
                                          spent_usd=cost.estimated_usd,
                                          regions=area, model=fallback)
            except AiUpstreamError as exc:
                log.warning("plan_scan page %s: %s could not be reached: %s",
                            sheet.page, fallback, exc)
            else:
                tally(second)
                if fallback not in models:
                    models.append(fallback)
                again, again_unverified = _shapes_on(
                    doc, sheet, width, height, radius, door_pt, per_foot, second,
                    sightings, spans, by_tag)
                if few_as_text:
                    again, again_unverified = await _number_doors(
                        doc, sheet.page, width, height, door_pt,
                        again + again_unverified, by_tag, fallback, cost, models)
                named_again = sum(1 for d in again if d.tag)
                log.info("plan_scan page %s: %s named %d scheduled door(s), %s "
                         "named %d", sheet.page, cost.model, named, fallback,
                         named_again)
                if (named_again, len(again)) > (named, len(confirmed)):
                    report, confirmed, unverified = second, again, again_unverified

        warnings.extend(report.warnings)
        if unread is not None:
            unread.extend(
                UnreadRegion(page=sheet.page, sheet=sheet.number,
                             x0=t[0] / width, y0=t[1] / height,
                             x1=t[2] / width, y1=t[3] / height, reason=why)
                for t, why in report.unread)

        if unverified:
            kinds = sorted({d.type or "unknown" for d in unverified})
            warnings.append(
                f"{len(unverified)} shape(s) on {sheet.number} were called a "
                f"door ({', '.join(kinds)}) but carry no schedule number and "
                "have no swing arc to measure, so nothing confirms them. "
                "Not shown."
            )
        found.extend(confirmed)

    found = _one_per_door(found)

    cost.model = ", ".join(models)
    cost.estimated_usd = round(cost.estimated_usd, 4)
    cost.predicted_usd = round(cost.predicted_usd, 4)
    if unread and not cost.dry_run:
        sheets_left = sorted({u.sheet or f"p{u.page}" for u in unread})
        warnings.append(
            f"{len(unread)} part(s) of {', '.join(sheets_left)} were not read, "
            "so doors there may be missing. They are listed as unread and can be "
            "read on their own.")
    return found, cost, warnings


async def _survey(doc: PdfDoc, page: int, models: list[str], cost: ScanCost,
                  used: list[str]):
    """Ask the detect model where this sheet's floor plan is and its scale,
    then the fallback if the first could say neither. Its cost is the pass's."""
    from app.ai.sheet_survey import survey_sheet

    for model in [m for m in models if m]:
        survey = await survey_sheet(doc, page, model)
        cost.prompt_tokens += survey.prompt_tokens
        cost.completion_tokens += survey.completion_tokens
        cost.estimated_usd += survey.estimated_usd
        if survey.prompt_tokens and model not in used:
            used.append(model)
        if survey.box or survey.inches_per_foot:
            return survey
    return None


async def _number_doors(doc: PdfDoc, page: int, width: float, height: float,
                        door_pt: float, doors: list[DetectedDoorOut],
                        by_tag: dict, model: str, cost: ScanCost, used: list[str]
                        ) -> tuple[list[DetectedDoorOut], list[DetectedDoorOut]]:
    """Read the number of each door still without one, a door at a time, and
    split them again into (shown, withheld). See app/ai/door_numbers.py.

    The same terms as every other naming: a scheduled number, not already
    given on this sheet, read for one door alone -- two doors read as the same
    number both stay blank."""
    from app.ai.door_numbers import read_numbers

    blank = [d for d in doors if not d.tag]
    taken = {d.tag for d in doors if d.tag}
    numbers = sorted(t for t in by_tag if t and t not in taken)
    if blank and numbers:
        centres = [((d.location.x0 + d.location.x1) / 2 * width,
                    (d.location.y0 + d.location.y1) / 2 * height) for d in blank]
        tags, reading = await read_numbers(doc, page, centres, door_pt, numbers, model)
        cost.prompt_tokens += reading.prompt_tokens
        cost.completion_tokens += reading.completion_tokens
        cost.estimated_usd += reading.estimated_usd
        if reading.asked and model not in used:
            used.append(model)
        counts = Counter(t for t in tags if t)
        for door, tag in zip(blank, tags):
            if tag and counts[tag] == 1:
                door.tag = tag
                door.schedule = by_tag.get(tag, {})
    return _confirmed(doors)


def _shapes_on(doc: PdfDoc, sheet, width: float, height: float,
               radius: float | None, door_pt: float, per_foot: float | None,
               report, sightings, spans: dict, by_tag: dict
               ) -> tuple[list[DetectedDoorOut], list[DetectedDoorOut]]:
    """The doors one model's reading of a sheet comes to, measured against the
    drawing and named from the schedule. Returns (shown, withheld)."""
    # Measure every shape first, and only then decide which door it is.
    #
    # The other way round -- label from the model's approximate point, then
    # move the box onto the arc -- means the number and the rectangle can
    # end up describing two different doors, which is exactly what showed
    # up on screen: a box drawn on one door carrying its neighbour's
    # number. Nothing is named here until its box has stopped moving.
    # Every shape's swing settled together, so no two of them are handed
    # the same arc -- see swing_finder.assign_swings. Doing it one at a
    # time let a door's swing be taken by its neighbour, and twelve real
    # doors on one sheet were then reported as not drawn.
    rank = {"high": 3, "medium": 2, "low": 1, "": 0}
    seen = sorted(report.doors, key=lambda d: -rank.get(d.confidence, 0))
    arcs = swing_finder.assign_swings(
        doc, sheet.page,
        [(d.cx * width, d.cy * height) for d in seen],
        expected_r=radius)

    on_sheet: list[DetectedDoorOut] = []
    read: list[str] = []  # what the model said each one's number was

    for door, arc in zip(seen, arcs):
        entry = DetectedDoorOut(
            location=DoorLocation(page=door.page, sheet=sheet.number,
                                  x0=door.x0, y0=door.y0,
                                  x1=door.x1, y1=door.y1),
            type=door.type, swing=door.swing, confidence=door.confidence,
        )
        if arc is not None:
            # The drawing wins over the model, every time. This box is the
            # measured extent of the arc and its leaf, not a rectangle
            # guessed from an assumed size around an approximate point.
            entry.location = DoorLocation(
                page=door.page, sheet=sheet.number,
                x0=arc.x0 / width, y0=arc.y0 / height,
                x1=arc.x1 / width, y1=arc.y1 / height)
            entry.source = "geometry"
            # An arc means it swings, whatever the model called it. This
            # is not a preference, it is the drawing: a pocket door slides
            # into the wall and a cased opening has no leaf, so neither can
            # have a quarter-circle struck from a hinge.
            #
            # Measured on one sheet: 10 of 33 numbered doors came back
            # "pocket", "sliding" or "opening, no door" while carrying a
            # fitted arc at 26.9-27.4 pt against the sheet's own door
            # radius of 27.0. Every one of them swings.
            #
            # How many leaves turn about the opening then says single or
            # pair -- again counted off the ink, not guessed.
            leaves = swing_finder.leaves_at(
                doc, sheet.page, door.cx * width, door.cy * height,
                expected_r=radius, door_pt=door_pt)
            was = entry.type
            entry.type = _kind(
                leaves, dimensions.parse_feet(
                    (by_tag.get(door.tag.strip()) or {}).get(
                        "door_width", "") if door.tag else ""),
                per_foot, radius or arc.radius)
            if was != entry.type:
                log.info("plan_scan page %s: door %r called %r by the "
                         "model, but the drawing has %d swing arc(s) -- "
                         "recorded as %r", sheet.page, door.tag or "?",
                         was, leaves, entry.type)
            # The measurement itself, not just the box it implies. A box
            # says "a door is about here"; this says which way it opens and
            # how far, which is what makes it drawable as a door.
            entry.arc = DoorSwing(
                hinge_x=arc.hinge_x, hinge_y=arc.hinge_y,
                radius=arc.radius, start_deg=arc.start_deg,
                end_deg=arc.end_deg, residual=arc.residual)
            if per_foot:
                entry.measured_width = dimensions.feet_inches(arc.radius / per_foot)
        else:
            # No arc. That is not the same as no door: a pocket door, a
            # slider, a barn door and a roll-up shutter are all drawn as a
            # panel with no arc at all. One warehouse schedules two thirds
            # of its doors as sectional overhead, and every one of them was
            # coming back as "nothing confirms this".
            #
            # So look for the panel, sized from that door's own scheduled
            # width -- an 8'-0" shutter is not the same length of line as a
            # 3'-0" door, and a sheet carries both.
            span = spans.get(door.tag.strip()) if door.tag else None
            leaf_pt = (span * door_pt / _BASE_DOOR_PT) if span else door_pt
            leaf = swing_finder.find_leaf(
                doc, sheet.page, door.cx * width, door.cy * height, leaf_pt)
            if leaf is not None:
                entry.location = DoorLocation(
                    page=door.page, sheet=sheet.number,
                    x0=min(leaf.x0, leaf.x1) / width,
                    y0=min(leaf.y0, leaf.y1) / height,
                    x1=max(leaf.x0, leaf.x1) / width,
                    y1=max(leaf.y0, leaf.y1) / height)
                entry.source = "geometry"
                if per_foot:
                    entry.measured_width = dimensions.feet_inches(
                        leaf.length / per_foot)
            elif swing_finder.swings(door.type) and radius:
                # It was called a swinging door, and the drawing has
                # neither a swing nor a panel. Asserting a door here would
                # be inventing one.
                #
                # Only where the sheet draws door arcs at all. A scanned plan
                # is a picture with no arc in it to find, and holding every
                # door to one threw away all the model saw: the scan was paid
                # for and came back empty. There the model's door stands, and
                # `_confirmed` still shows it only if it carries a scheduled
                # door's number.
                continue
        on_sheet.append(entry)
        read.append(door.tag)

    _name_doors(on_sheet, read, sightings, sheet.page, width, height, by_tag)

    # A shape with no measured arc AND no schedule number is the model's
    # word and nothing else. Neither the drawing nor the schedule says a
    # door is there, and there is no way to check it.
    #
    # Only the types that have no arc to find can reach this point --
    # openings, pockets, sliders -- so the geometry gate never applied to
    # them and they were drawn on the sheet as confidently as a measured
    # door. On one real plan that put red boxes labelled "? opening" on
    # walls and dimension lines and a "? pocket" on a structural column.
    #
    # A door that is not there is worse than a door we missed: it gets
    # priced, and the estimator stops trusting the whole report. So these
    # are counted and named, not shown.
    return _confirmed(on_sheet)


def _name_doors(doors: list[DetectedDoorOut], read: list[str], sightings,
                page: int, width: float, height: float,
                by_tag: dict[str, dict]) -> None:
    """Put a schedule number on each shape, in one decision for the sheet.

    Modifies the entries in place. See `app/core/door_match.py` for why this
    cannot be done one door at a time.
    """
    tags = {
        sighting.tag: door_match.Spot(c.x0, c.y0, c.x1, c.y1)
        for sighting in sightings
        for c in sighting.candidates if c.page == page
    }
    boxes = [
        door_match.Spot(d.location.x0 * width, d.location.y0 * height,
                        d.location.x1 * width, d.location.y1 * height)
        for d in doors
    ]
    if not tags:
        # A picture: no number on this sheet is text, so nothing can be
        # checked against where it is printed, and the matching below -- which
        # uses the model's reading only to break a tie -- names nothing. On
        # Caliber's A1.0 it found 60 doors and numbered none of them. Here the
        # reading is all there is: taken where it is a scheduled door and the
        # model gave that number to this shape alone. Two shapes claiming one
        # number both stay blank -- a blank can be checked; a confident wrong
        # number looks exactly like a right one.
        said = [(r or "").strip() for r in read]
        counts = Counter(t for t in said if t)
        for index, tag in enumerate(said):
            if tag in by_tag and counts[tag] == 1 and index < len(doors):
                doors[index].tag = tag
                doors[index].schedule = by_tag.get(tag, {})
        return
    assigned = door_match.assign(boxes, read, tags)
    for index, tag in assigned.items():
        doors[index].tag = tag
        doors[index].schedule = by_tag.get(tag, {})
    if len(tags) >= _MIN_MARKS_TO_BOUND:
        return
    # One or two numbers on this sheet are text and the rest are not: the
    # matching above can only name the doors beside those. Christian Brothers'
    # A-2 prints one stray "1" as text, and 16 doors found on it were named
    # nothing because of it -- the model's reading was never used, as it is on
    # a sheet with no text at all. Use it for the rest, on the same terms: a
    # scheduled number, not already given, read for this shape alone.
    taken = set(assigned.values())
    said = [(r or "").strip() for r in read]
    counts = Counter(t for t in said if t)
    for index, tag in enumerate(said):
        if (index in assigned or index >= len(doors) or tag in taken
                or tag not in by_tag or counts[tag] != 1):
            continue
        doors[index].tag = tag
        doors[index].schedule = by_tag.get(tag, {})
        taken.add(tag)


def _confirmed(doors: list[DetectedDoorOut]
               ) -> tuple[list[DetectedDoorOut], list[DetectedDoorOut]]:
    """Split off the shapes nothing corroborates. Returns (shown, withheld).

    A detection earns its place two ways: the drawing agrees -- an arc was
    fitted to real ink and the box is its measured extent -- or the schedule
    agrees, because a scheduled door number is printed beside it. A shape with
    neither is the model's word alone.

    Only the types that have no arc to find can end up in that position:
    openings, pockets, sliders. The swing test never applied to them, so they
    were drawn on the sheet as confidently as a measured door -- and on one
    real plan that meant red boxes reading "? opening" on walls and dimension
    lines, and a "? pocket" on a structural steel column.

    A door that is not there is worse than one that was missed. It gets priced,
    and it is the reason the whole report stops being believed. So these are
    counted and named to the caller, and left off the drawing.
    """
    shown, withheld = [], []
    for door in doors:
        # A schedule number is corroboration enough on its own: the schedule
        # says the door exists and its number is printed right there.
        #
        # With no number, the claim is "here is a door nobody scheduled" --
        # the most expensive thing this service says, because somebody prices
        # it. That needs the strongest evidence available, which is a fitted
        # arc. A found leaf is not enough: a leaf is a straight line about as
        # long as a door, and a busy plan is full of those. Measured on one
        # sheet, accepting a leaf turned 6 unscheduled finds into 38, and 32 of
        # the 38 rested on a line alone.
        vouched = door.tag or door.arc is not None
        (shown if vouched else withheld).append(door)
    return shown, withheld


def _one_per_door(doors: list[DetectedDoorOut]) -> list[DetectedDoorOut]:
    """Collapse detections that turned out to be the same door.

    Runs once over every sheet together, not once per sheet. Per sheet it could
    not see the duplicate that matters most: a building drawn twice puts the
    same door on two sheets, and one 37-door set came back as 53 rows whose two
    halves disagreed about what kind of door several of them were.

    A door number is the identity here -- two detections resolving to the same
    number ARE one door, whatever the geometry says, and no distance threshold
    can tell "the same door twice" from "a pair of doors side by side" because
    those are the same distance apart. Detections with no number keep the
    distance test, since there is nothing else to go on.
    """
    rank = {"high": 3, "medium": 2, "low": 1, "": 0}
    best: dict[str, DetectedDoorOut] = {}
    loose: list[DetectedDoorOut] = []

    # A measured box outranks a guessed one, then the model's own confidence.
    # Numbered doors are settled first, so an unnumbered shape is judged
    # against the doors we are sure of rather than against whatever happened
    # to come first.
    ordered = sorted(doors, key=lambda d: (not d.tag, d.source != "geometry",
                                           -rank.get(d.confidence, 0)))
    for door in ordered:
        if door.tag:
            best.setdefault(door.tag, door)
            continue
        # An unnumbered shape sitting on top of a door we have already placed
        # is that same door looked at twice, not a door nobody scheduled. Two
        # doors cannot occupy one piece of floor, so overlap says it outright
        # -- no threshold to pick, and none to be wrong about. Measured on one
        # sheet: three of four unnumbered shapes overlapped a numbered door
        # (by 2, 13 and 27 pt), and the fourth stood 37 pt clear of everything.
        if not any(_overlaps(door.location, o.location)
                   for o in [*best.values(), *loose]):
            loose.append(door)

    return [*best.values(), *loose]


def _overlaps(a: DoorLocation, b: DoorLocation) -> bool:
    """Do these two boxes cover any of the same drawing?"""
    return (a.page == b.page
            and a.x0 < b.x1 and b.x0 < a.x1
            and a.y0 < b.y1 and b.y0 < a.y1)



def _name_walls(doc, plans, detected) -> None:
    """Tag each detected door with the wall type it sits in, in place.

    Best effort throughout. A set with no readable legend keeps its doors and
    loses only this, which is how it behaved before wall types existed.
    """
    from app.core import plan_index, wall_tags

    try:
        sheets = plan_index.index_sheets(doc)
        arch = [(s.page, s.title) for s in sheets if s.is_architectural]
        types = wall_tags.legend_symbols(doc, arch)
        vocabulary = {t.symbol for t in types}
        if not vocabulary:
            log.info("plan_audit: no wall legend read; wall types skipped")
            return

        pages = {d.location.page for d in detected}
        tags = {page: wall_tags.tags_on(doc, page, vocabulary) for page in pages}
        named = 0
        for door in detected:
            found = tags.get(door.location.page) or []
            if not found:
                continue
            arc = door.arc
            if arc is not None and arc.radius:
                x, y, door_pt = arc.hinge_x, arc.hinge_y, arc.radius
            else:
                width, height = doc.page_size(door.location.page - 1)
                box = door.location
                x = (box.x0 + box.x1) / 2 * width
                y = (box.y0 + box.y1) / 2 * height
                door_pt = max(abs(box.x1 - box.x0) * width,
                              abs(box.y1 - box.y0) * height) or _BASE_DOOR_PT
            choice = wall_tags.choose(found, x, y, door_pt)
            if choice.decided:
                door.wall_type = choice.symbol
                door.wall_type_source = "tag"
                named += 1
            elif choice.candidates:
                door.wall_type_options = choice.candidates
                door.wall_type_source = "tag"
        log.info("plan_audit: wall type decided for %d of %d door(s) from %d "
                 "type(s) in the legend", named, len(detected), len(vocabulary))
    except Exception as exc:  # noqa: BLE001 - a takeoff must not fail for this
        log.warning("plan_audit: wall types skipped (%s)", exc)


_NOT_FOUND = "These doors are scheduled but were not found on any floor plan: "


def _found_by_shape(result, detected: list[DetectedDoorOut]) -> None:
    """Take the doors the vision pass found off the not-found list.

    That list is made from door numbers printed as text, before the vision
    pass runs. On a picture plan nothing is text, so it named every door --
    while the pass, a moment later, found and numbered 14 of Caliber's 26 on
    A1.0. Telling a person a door is missing when its box is on the sheet is
    how a report stops being believed.
    """
    seen = {d.tag for d in detected if d.tag}
    if not seen:
        return
    result.missing_from_plans = [s for s in result.missing_from_plans
                                 if s.tag not in seen]
    left = [s.tag for s in result.missing_from_plans]
    result.warnings = [w for w in result.warnings if not w.startswith(_NOT_FOUND)]
    if left:
        result.warnings.append(_NOT_FOUND + ", ".join(left))


def _inside(location, regions: dict[int, list[tuple[float, float, float, float]]]
            ) -> bool:
    """Does this box's centre fall in one of the parts of its sheet named?"""
    cx, cy = (location.x0 + location.x1) / 2, (location.y0 + location.y1) / 2
    return any(r[0] <= cx <= r[2] and r[1] <= cy <= r[3]
               for r in regions.get(location.page, []))


def _unreadable(doc: PdfDoc, page: int) -> bool:
    """Is this page's drawing too bare of text for anything but the vision
    model? A page that cannot be read at all is not called unreadable."""
    try:
        return doc.span_count(page - 1) < _UNREADABLE_SPANS
    except Exception:  # noqa: BLE001 - a broken page is judged elsewhere
        return False


def _every_page(doc: PdfDoc, sheets: list) -> list[PageRef]:
    """Every page, named where it could be, so a person can choose any of them
    to be read again -- above all the ones no text could be read from."""
    named = {s.page: s for s in sheets}
    out = []
    for page in range(1, doc.page_count + 1):
        sheet = named.get(page)
        out.append(PageRef(page=page, number=sheet.number if sheet else "",
                           title=sheet.title if sheet else "",
                           unreadable=_unreadable(doc, page)))
    return out


async def audit(source: bytes | str | Path, *, detect: bool = False,
                dry_run: bool = False,
                budget_usd: float | None = None,
                rows: list[DoorRow] | None = None,
                schedule_page: int = 0,
                tag_shape: str = "",
                pages: list[int] | None = None,
                doors: set[str] | None = None,
                regions: dict[int, list[tuple[float, float, float, float]]] | None = None,
                skip_pages: set[int] | None = None
                ) -> PlanAudit:
    """PDF in, reconciliation out. Stateless.

    `rows` is a schedule that has already been read. Pass it and this does not
    read one: the search and the extraction are skipped entirely.

    That matters for three reasons. It halves the work -- the caller has just
    extracted this schedule and re-reading a 438 MB set costs another 40
    seconds. It removes a way for the two to disagree, since the audit is now
    reconciling exactly the rows on the caller's screen. And it is the only way
    to audit a set whose schedule lives in a *different* file, which is real:
    one project ships `Drawings.pdf` and `Takeoff/Door Schedule.pdf` separately.

    `detect` turns on the vision pass that finds doors as shapes. It is off by
    default because it is the only part of this that costs money; `dry_run`
    reports what it would send and sends nothing.

    `tag_shape` is the mark this set draws its door numbers in -- "circle",
    "hexagon", "diamond", "square" -- as named by whoever has the drawing open.
    It is optional, and naming it is worth more than any amount of guessing: a
    plan prints its room numbers with the same characters as its door numbers,
    and the mark around them is the only thing that tells the two apart. Given
    one, it is applied strictly, and the font-size filter -- which is a hard
    reject built on the assumption that a sheet uses one size, and on some
    sheets it does not -- stands down in its favour. Left empty, the convention
    is learned from the drawing and applied leniently, as it was before.

    `pages` and `doors` narrow the pass to what a person asked to be redone:
    `pages` are the sheets to look on, read whole and in place of the ones the
    set's own door numbers would pick; `doors` are the numbers to look for, and
    only those come back. Either, or both -- "door 117, on A-112".

    `regions` are parts of those sheets -- page to rectangles, as page
    fractions -- usually the `unread` a pass reported. Only they are read, and
    only doors inside them come back, so finishing a sheet never doubles a
    door already found beside the part left over.

    `skip_pages` are pages a person removed from the set: never looked at,
    whatever else asks for them.
    """
    started = time.perf_counter()
    skip = set(skip_pages or ())
    _DRY_RUN.set(dry_run)

    with PdfDoc(source) as doc:
        pages_scanned = doc.page_count

        sheets = plan_index.index_sheets(doc)

        if rows:
            # None and 0 both say the rows came from no page of this file: a
            # set of drawings whose doors another set schedules (TRWD Volume
            # II) has no schedule page of its own. None reached the result
            # unchanged and failed it, after the whole pass had run.
            best_page = schedule_page or 0
            log.info("plan_audit using %d rows supplied by the caller; "
                     "not re-reading the schedule", len(rows))
        else:
            rows, best_page = _read_schedule(doc, sheets, pages_scanned)

        tags = {r.door_tag for r in rows if r.door_tag}
        if doors:
            tags &= doors
        # Floor plans that are pictures: titled as plans, too bare of text for
        # any door number on them to be read. Kept apart because searching them
        # by number finds nothing -- and searching a sheet whose lettering is
        # linework took one set from two minutes to fifteen -- but read whole
        # by the vision pass when the text found too few doors. Caliber's plans
        # are all like this, and the only sheet that printed door numbers as
        # text was a code sheet with two of them: no pass, paid or not, ever
        # looked at its floor plans.
        pictures: list = []
        if pages:
            # Where a person said to look. Named by the index where it knows
            # the page, so the sheet still carries its number and title.
            named = {s.page: s for s in sheets}
            plans = [named.get(p) or plan_index.PlanSheet(page=p, number="", title="")
                     for p in sorted(set(pages))
                     if 1 <= p <= pages_scanned and p not in skip]
        else:
            # The sheets this set's door numbers are printed on, where they
            # are printed as text; titles where they are not.
            plans = plan_index.door_plans(doc, sheets, tags,
                                          {best_page} if best_page else set())
            titled = plan_index.floor_plans(sheets)
            if skip:
                plans = [s for s in plans if s.page not in skip]
                titled = [s for s in titled if s.page not in skip]
            pictures = [s for s in titled
                        if not s.is_enlargement and _unreadable(doc, s.page)]
            if not plans:
                plans = titled
            elif len(plan_index.shown_on(doc, plans, tags)) < len(tags) * _FEW_SHOWN:
                # A code sheet listing two room numbers is not where most of
                # the doors are. On one set the real plans were scans, with no
                # door number as text at all, and a single text sheet carrying
                # two of 26 kept every one of them from being looked at.
                # Only the ones with text to read. A plan whose lettering was
                # drawn as lines has nothing for this pass to find, and
                # searching its millions of strokes took that set from two
                # minutes to fifteen. It is listed as unreadable on the
                # document, for a person to send to the vision model.
                have = {s.page for s in plans}
                plans = sorted(plans + [s for s in titled if s.page not in have
                                        and not _unreadable(doc, s.page)],
                               key=lambda s: s.page)

        # A small project prints its schedule on the floor plan sheet, and the
        # schedule's own column of door numbers is then the easiest thing on
        # that page to find. Blank it out, or the audit compares the schedule
        # with itself and reports that everything agrees.
        avoid = _schedule_table(doc, best_page)

        numbers = {s.number for s in sheets if s.number}
        sightings = locate(doc, tags, plans, avoid, shape=tag_shape,
                           sheet_numbers=numbers)

        # Second pass, for the doors the plainly-titled plans did not account
        # for. Sheet titles are not dependable enough to be the only filter --
        # see plan_index.other_architectural.
        # Not where a person named the sheets: looking further than they said
        # would put their doors back on the sheets they were taken off.
        missing = {s.tag for s in sightings if not s.found}
        searched = list(plans)
        if missing and not pages:
            spare = [s for s in plan_index.other_architectural(sheets, plans)
                     if s.page not in skip]
            if spare:
                log.info("plan_audit widening to %d more architectural sheets "
                         "for %d unplaced doors", len(spare), len(missing))
                extra = {s.tag: s for s in locate(doc, missing, spare, avoid,
                                                  shape=tag_shape,
                                                  sheet_numbers=numbers)}
                sightings = [extra.get(s.tag, s) if not s.found else s
                             for s in sightings]
                searched += spare

        # Where `locate` picked a room's label for a door's number, put it on
        # the door's own tag, or leave it for a person -- never on the room.
        # A read of the whole set only: where a person named the sheets or the
        # tag shape, their word stands. See app/core/tag_evidence.py.
        left_for_person = 0
        if get_settings().room_tag_judge and not pages and not tag_shape:
            try:
                sightings, left_for_person = tag_evidence.apply(
                    doc, sightings, tags, plans, avoid, numbers,
                    seconds=get_settings().room_tag_judge_seconds)
            except Exception as exc:  # noqa: BLE001 - locate's answer still stands
                log.warning("plan_audit: room tag check skipped: %s", exc)

        unscheduled = door_reconcile.tagged_but_unscheduled(doc, tags, plans)
        # Reconciled against the doors asked about, or every door not asked
        # about is reported missing from the plans.
        asked = [r for r in rows if r.door_tag in tags] if doors else rows
        result = door_reconcile.reconcile(asked, sightings, plans, unscheduled)
        if left_for_person:
            # What happened, never why.
            result.warnings.append(
                f"{left_for_person} door(s) could not be placed with confidence "
                "on a plan sheet and need placing by hand.")

        # Page sizes are needed to express positions as fractions of the page,
        # which is what the preview draws with.
        # Named apart from `pages`, which is still the person's own choice and
        # decides below whether every sheet is read.
        sized = {c.page for s in sightings for c in s.candidates}
        sized |= {u.page for u in unscheduled}
        # Every floor plan too, whether or not a door was placed on it: a
        # viewer that draws arcs over the sheet needs its size to set up the
        # coordinate system, and a plan with nothing found on it is exactly the
        # one somebody will want to look at.
        sized |= {s.page for s in searched}
        # The picture plans are read only where the text left most doors
        # unplaced. Where the text placed them, a picture plan is a scanned
        # copy of a sheet already read, and reading it is money for nothing.
        # Only the likeliest, because a picture is read whole: Caliber has six,
        # and all six came to 369 tiles and a predicted $9.71 against a $1.50
        # ceiling. A sheet titled as the floor plan first, then page order --
        # the main plan comes before the enlargements and the plan details.
        in_plans = {s.page for s in plans}
        sweep = ([s for s in pictures if s.page not in in_plans]
                 if detect and len(result.found) < len(tags) * _FEW_SHOWN
                 else [])
        sweep = sorted(sweep, key=lambda s: (not plan_index._is_the_floor(s.title.upper()),
                                             s.page))[:_MAX_PICTURE_PLANS]
        sized |= {s.page for s in sweep}
        sizes = {p: doc.page_size(p - 1) for p in sized}

        detected: list[DetectedDoorOut] = []
        unread: list[UnreadRegion] = []
        scan_cost = None
        if detect:
            ceiling = (budget_usd if budget_usd is not None
                       else get_settings().detect_budget_usd)
            detected, scan_cost, scan_warnings = await _detect(
                doc, plans, sightings, rows, sizes, ceiling,
                {s.page: s.number or f"p{s.page}" for s in sheets},
                every_sheet=bool(pages), sweep=sweep,
                regions=regions, unread=unread)
            # The paid pass adds to the free one; it does not replace it. Each
            # door the vision pass did not find as a shape keeps the box the
            # free pass measured from its tag. Without this, Read again on
            # Victoria stored 3 boxes where the free pass had placed all 40,
            # and every door the model missed lost its place on the plan.
            found_by_shape = {d.tag for d in detected if d.tag}
            detected += [d for d in _measure_from_tags(doc, plans, sightings, rows,
                                                       sizes, tag_shape)
                         if d.tag and d.tag not in found_by_shape]
            plans = sorted(plans + sweep, key=lambda s: s.page)
            if doors:
                # The model reads the whole sheet; only the doors asked about
                # are an answer to this request.
                detected = [d for d in detected if d.tag in tags]
            if regions:
                # Tiles reach past the part asked for; what lies past it was
                # found on the first read and is not this request's answer.
                detected = [d for d in detected if _inside(d.location, regions)]
            _found_by_shape(result, detected)
            result.warnings.extend(scan_warnings)
            unlabelled = [d for d in detected if not d.tag]
            if unlabelled:
                result.warnings.append(
                    f"{len(unlabelled)} door(s) were found on the drawings with "
                    "no schedule number beside them; check each against its crop "
                    "before pricing it"
                )
        else:
            # No model, no bill. Every numbered door has already been placed
            # from the drawing's own text, and a door tag is printed at its
            # door -- so the tag seeds the same measurement the paid pass makes.
            # Floor plans only, never the sheets the widened search added. That
            # second pass exists to *locate* a door number when sheet titles are
            # unreliable, and on a code sheet it matches the number inside an
            # occupancy table -- "STER #013 / B / 175 / 1.18" is not door 175.
            # Measuring there drew boxes on calculation tables. A door printed
            # nowhere but a code sheet is reported as not found on any floor
            # plan, which is what it is.
            detected = _measure_from_tags(doc, plans, sightings, rows, sizes,
                                          tag_shape)

        if skip:
            detected = [d for d in detected if d.location.page not in skip]

        # Which sheet leads for each storey. Worked out from where the door
        # numbers actually landed, so it reflects the drawings rather than the
        # titles alone.
        tags_on: dict[int, set[str]] = {}
        for sighting in sightings:
            for c in sighting.candidates:
                tags_on.setdefault(c.page, set()).add(sighting.tag)
        # And where the vision pass found them: a picture plan has no door
        # number as text, and is still the sheet its doors are on.
        for door in detected:
            if door.tag:
                tags_on.setdefault(door.location.page, set()).add(door.tag)

        # Which wall each door sits in, read off the drawing's own tags. The
        # wall itself is never identified: the legend says which symbols this
        # set uses, those symbols are found on the plans inside whatever shape
        # the set draws them in, and the nearest one governs the door.
        _name_walls(doc, plans, detected)

        every_page = _every_page(doc, sheets)

    duration = int((time.perf_counter() - started) * 1000)
    log.info("plan_audit pages=%s doors=%s located=%s detected=%s ms=%s",
             pages_scanned, len(tags), len(result.found), len(detected),
             duration)

    return PlanAudit(
        pages_scanned=pages_scanned,
        duration_ms=duration,
        schedule_page=best_page,
        floor_plans=[
            # `scanned` says whether any door number was actually found here.
            # A sheet can be a genuine floor plan and still yield nothing: an
            # overall plan at 1/16" redraws doors the partial plans already
            # carry at 1/8". Without this, a deliberate skip and a real miss
            # both reach the caller as a bare zero.
            SheetRef(page=s.page, number=s.number, title=s.title,
                     width=sizes.get(s.page, (0.0, 0.0))[0],
                     height=sizes.get(s.page, (0.0, 0.0))[1],
                     level=s.level, leads=bool(tags_on.get(s.page)),
                     scanned=bool(tags_on.get(s.page)),
                     is_enlargement=s.is_enlargement)
            for s in plans
        ],
        pages=every_page,
        door_count=len(tags),
        located=[_out(s, sizes) for s in result.found],
        not_on_plans=[_out(s, sizes) for s in result.missing_from_plans],
        unscheduled=[
            UnscheduledDoorOut(
                label=u.label, reasons=u.reasons,
                location=_fraction(u, *sizes[u.page]),
            )
            for u in result.unscheduled if u.page in sizes
        ],
        warnings=result.warnings,
        coverage_note=_COVERAGE_NOTE if not detect else _DETECT_NOTE,
        detected=detected,
        scan_cost=scan_cost,
        unread=unread,
    )
