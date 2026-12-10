"""Which sheet is which, in a set that runs to hundreds of pages.

Pipeline 1 asks one question of a document -- where is the door schedule -- and
answers it by scoring every page. Pipeline 2 needs something different: it has
to know that page 126 is `A2.10 GROUND LEVEL - FLOOR PLAN` and page 184 is
`E5.02`, because a door number found on an electrical sheet is not a door.

That distinction is not cosmetic. On one 187-page set, searching every page for
the 65 scheduled door numbers returned 270 hits on a single electrical sheet
and 111 on a structural one -- all of them dimensions and circuit numbers that
happen to read as `11`, `12`, `13`. Restricting the search to architectural
floor plans removes that noise at source rather than trying to filter it later.

The sheet number lives in the title block, which is the one part of a drawing
set that is laid out consistently: it is set larger than the body text and
matches a tight pattern (`A2.10`, `E5.02`, `S6.01`).
"""

from __future__ import annotations

import logging
import re
from urllib.parse import unquote
from collections import defaultdict
from dataclasses import dataclass

from app.core import stacked_tags
from app.core.pdf_doc import PdfDoc

log = logging.getLogger(__name__)

# Sheet numbering is not standardised, and every set writes it differently:
# `A2.10` and `E5.02` on one, bare `A1` `A2` `G1` on another, `G-000` and
# `C03.01` on a third. Requiring a separator between the numbers -- which the
# first set happened to have -- found no architectural sheet at all on four of
# six real drawing sets.
#
# The trailing letter may be lower case: one set numbers its floor plans A300a
# and A300b, and an upper-case-only suffix rejected both. Its door numbers were
# then reported as missing from drawings they are printed on.
#
# Anchored, so a dimension or a note cannot match.
SHEET_NUMBER = re.compile(r"^[A-Z]{1,3}[-.]?\d{1,3}(?:[.\-]\d{1,3})?[A-Za-z]?$")
# Only the largest few spans on a page are title-block material. Reading every
# span would find `A2.10` inside a cross-reference in the middle of the drawing.
_TITLE_SPANS = 12
# The architectural discipline. Doors are drawn and scheduled here; other
# disciplines reference them but do not define them.
# Sheet-number prefixes whose drawings we treat as the architect's own.
#
# An allowlist, and deliberately. The alternative -- excluding the engineering
# disciplines -- fails open: a sheet whose number could not be read has an empty
# prefix, matches no exclusion, and is scanned. Measured on the BMK VE set that
# admits four sheets with no readable number, two of them title-block debris
# ("DATE:12.30.25 DRAWN BY: CHECKED BY:"). An allowlist fails closed instead:
# an unknown prefix is skipped, and the price is a list to extend.
#
# CR is why this exists at all. A clean-room package numbers its sheets CR1.00,
# and reading only the first letter called that Civil and threw away four floor
# plans -- with them, nineteen doors that were printed nowhere else.
# Disciplines that draw and schedule doors, by the first letter of the sheet
# number (US National CAD Standard): A architectural, I interiors.
_DRAWS_DOORS = frozenset("AI")
# Outside the standard, kept by name.
_ARCHITECTURAL = frozenset({
    "CR",    # clean room -- its own package, with its own doors. Its first
             # letter reads as civil, and BMK lost nineteen doors to that.
})
_NOT_ARCHITECTURAL = frozenset({
    "AV",    # audio-visual: an A that is not the architect's
})
# A sheet that draws doors in plan view says so in its own title.
_PLAN_WORDS = ("FLOOR PLAN", "ROOF PLAN", "SITE PLAN", "LEVEL", "PLAN")
# A plan of some other surface, or of another discipline's work. Never a floor
# plan, whatever else the title says -- "LEVEL 2 REFLECTED CEILING PLAN" names
# a level and is still a ceiling.
_NOT_A_FLOOR_PLAN = (
    "ROOF", "SITE", "LANDSCAPE", "CEILING", "RCP", "FRAMING", "FOUNDATION",
    "GRADING", "PAVING", "DRAINAGE", "UTILITY", "EROSION", "KEY PLAN",
    "HARDSCAPE",
    "PLAN DETAIL", "SLAB", "TRUSS", "PLUMBING", "MECHANICAL", "ELECTRICAL",
    # Named on its own, since a building named for a trade no longer counts
    # as the trade (see PlanSheet.is_floor_plan): TRWD titles its ductwork
    # ELECTRICAL BUILDING HVAC PLAN.
    "HVAC",
    # The building as it stands today, not as it will be built. Its doors are
    # the ones coming out, and the schedule is about the ones going in. One set
    # titles these "EXISTING CONDITIONS & DEMOLITION - FLOOR PLAN", so this
    # cannot be a rule the words FLOOR PLAN are allowed to overrule.
    "DEMOLITION", "DEMO PLAN", "EXISTING CONDITIONS",
    # The floor drawn again to show how people get out of it. Every door is on
    # it, drawn identically, so it is coverage we already have -- and it is the
    # commonest redraw there is: one set carries five EXIT PLAN sheets against
    # eight real plans, and they contributed 48 of 144 detections, all copies.
    #
    # Here rather than in `_ANOTHER_SUBJECT` because these titles name the floor
    # too -- "GROUND FLOOR EXIT PLAN" -- so a rule the floor test can overrule
    # would not catch them.
    "EXIT PLAN", "EGRESS", "SMOKE COMPARTMENT", "OCCUPANCY CLASSIFICATION",
    # A legend block, not a drawing. On a sheet with no bookmarks the title is
    # read off the page, and "CONSTRUCTION PLAN KEYNOTES" is set larger than
    # the drawing's own caption "CONSTRUCTION PLAN" right below the plan.
    "KEYNOTE", "LEGEND", "SYMBOLS", "GENERAL NOTES",
    # The floor drawn again for a trade that hangs nothing in a wall. A
    # graphics or signage plan repeats every room number and every door
    # number, so it matches the schedule as well as the real plan does and
    # contributes nothing but duplicates: one school set's two GRAPHICS PLAN
    # sheets produced 92 detections and not one door that another sheet did
    # not already have.
    "GRAPHICS", "FF&E",
    # Site work. These carry no doors at all -- one set's FIRE LANE STRIPING
    # PLAN and FENCING PLAN were read as floor plans because neither title
    # says "SITE", which is the word this list knew.
    "FIRE LANE", "STRIPING", "FENCING", "PAVEMENT MARKING",
)
# The floor drawn again for somebody else's benefit. Every door is on these,
# drawn identically, so scanning one is not more coverage -- it is the same
# answer bought twice, and the two copies disagree: on one set door 127 came
# back `single_swing` from the floor plan and `pocket` from the furniture plan.
#
# Excluded unless the title also names the floor itself, because a set that
# combines the two into one drawing does exist: "FLOOR & LIGHTING PLAN" is one
# real project's only floor plan, and its 15 doors are on it.
_ANOTHER_SUBJECT = (
    # "SIGN LOCATION" spelled out because "SIGN" alone is inside "DESIGN".
    "FINISH", "FURNITURE", "FURNISHING", "EQUIPMENT", "FIXTURE", "SIGNAGE",
    "SIGN LOCATION",
    "LIFE SAFETY", "EGRESS", "POWER", "LIGHTING", "DATA", "SECURITY",
    "FIRE PROTECTION",
)
# A plan of one part of the building, drawn large. Every door on it is already
# on the overall floor plan, so it is a second copy of an answer we have --
# `_sheets_worth_scanning` would skip most of them anyway, but only after
# paying to work out where their doors are.
#
# `UNIT` is deliberately absent: a residential set draws each apartment type
# once and never draws its doors on the overall plan at all, so those
# enlargements are the only place those doors exist.
_ONE_PART_OF_IT = (
    "STAIR", "ELEVATOR", "ESCALATOR", "RESTROOM", "TOILET", "STOREFRONT",
    "CASHWRAP", "BREAK ROOM", "STOCK ROOM", "SHAFT", "VESTIBULE", "CLOSET",
)
# The word PLAN, not the letters. Substring matching let a title block's firm
# name -- "SPECIALIZED PLANNING & ARCHITECTURE" -- register as a plan on four
# sheets, and would do the same for PLANT, PLANE and PLANNED, all of which
# appear in the specification pages of these sets.
_SAYS_PLAN = re.compile(r"\bPLANS?\b")
# "ELECTRICAL BUILDING", "MECHANICAL BUILDING": a building named for what it
# houses -- see PlanSheet.is_floor_plan.
_BUILDING_NAMED = re.compile(r"\b(?:PLUMBING|MECHANICAL|ELECTRICAL)\s+(?=BUILDINGS?\b)")
# Which storey a sheet draws. A set names the same thing several ways -- "LEVEL
# 1", "LEVEL 01", "FIRST FLOOR" -- and a building's doors belong to a storey,
# not to a sheet number, so this is what the audit groups by.
_LEVEL = re.compile(
    r"\bLEVEL\s+0*(B?\d{1,2})\b"
    r"|\b(GROUND|FIRST|SECOND|THIRD|FOURTH|FIFTH)\s+FLOOR\b"
    r"|\b(BASEMENT|MEZZANINE|MEZZ)\b"
)
_ORDINAL = {"FIRST": "1", "SECOND": "2", "THIRD": "3", "FOURTH": "4",
            "FIFTH": "5"}
# A phase is not a storey, but it divides a job the same way: one renovation
# set draws the same floor three times, once per phase, and those are three
# different scopes of work rather than three copies of one answer.
_PHASE = re.compile(r"\bPHASE\s+([IVX]+|\d)\b")
# The floor drawn large, in part. Never the sheet to lead with when a plan of
# the whole storey exists -- it is a corner of the building without its context.
# A sheet that draws one part of the floor larger, so a congested area is
# readable. Presentation only: doors are searched for on every plan sheet
# whatever its title, and where a door appears on several the primary is chosen
# by arc, then scale -- not by this.
#
# PARTIAL is deliberately absent. A PARTIAL FLOOR PLAN is not an enlargement:
# it is the floor plan, cut across sheets because the building does not fit on
# one. The drawings say so themselves -- BMK's three partial sheets carry match
# lines ("continues on A3.11") and share one 1/8" scale, while its enlarged
# sheets have no match lines and are drawn at 1/4".
_ENLARGED = ("ENLARGED", "ENL. PLAN", "UNIT PLAN")
# A title that says the drawing is of the floor itself.
_IS_THE_FLOOR = ("FLOOR PLAN", "FLOOR &", "FLOOR AND", "PLAN - FLOOR")
# Subjects a sheet may carry alongside its floor plan without ceasing to be
# one. A ceiling is drawn beside the floor; a roof or a demolition is not.
_SHARES_THE_SHEET = ("CEILING", "RCP")
# Headings that belong to a block of notes beside a drawing, never to the
# drawing. Only used when reading a title off the page, which is the fallback
# for a set with no bookmarks.
#
# "DRAWING NUMBER" and the scale note are title-block *labels* -- they sit
# beside the sheet number in every set. Recognised off an image they merge with
# whatever is next to them, and the resulting blob is both large and contains
# the word "Plans", so it was winning the title over the sheet's real caption:
# "A.121 Floor Plan and Reflected Ceiling Plan" came back as
# "DRAWING NUMBER: A.121 Plans 01 Scole: 1/4"=1'0"".
_NOT_A_TITLE = ("KEYNOTE", "LEGEND", "SYMBOLS", "GENERAL NOTES", "NOTES:",
                "DRAWING NUMBER", "DRAWING NO", "SCALE", "SCOLE",
                # A title block's own labels. Kraus prints "Sheet Name" as text
                # beside a title that is part of the picture.
                "SHEET NAME", "SHEET TITLE", "SHEET NO", "JOB NO")
# Below this many usable outline entries the outline is a cover-page list, not
# a per-sheet index, and reading the pages is the honest fallback.
_MIN_BOOKMARKS = 5
# A door plan adds at least this many doors no larger sheet shows, and this
# share of the schedule. Door numbers standing within _COLUMN_TOL of one
# another, this share of them, are a table's column.
_MIN_NEW_DOORS, _NEW_DOOR_SHARE = 2, 0.02
_COLUMN_TOL, _TABLE_SHARE = 6.0, 0.5


@dataclass(slots=True)
class PlanSheet:
    page: int  # 1-indexed
    number: str  # "A2.10"
    title: str  # "GROUND LEVEL - FLOOR PLAN"

    @property
    def discipline(self) -> str:
        """The letters before the first digit: 'A3.10' -> 'A', 'CR1.00' -> 'CR'.

        The whole prefix, not the first character. One character reads CR as C
        and calls a clean-room package civil; it does the same to ID, FP, FA
        and EQ, turning them into I, F, F and E.
        """
        found = re.match(r"[A-Z]+", (self.number or "").upper())
        return found.group(0) if found else ""

    @property
    def is_architectural(self) -> bool:
        """Is this sheet the architect's or the interiors team's?

        By the US National CAD Standard: the first letter of a sheet number is
        the discipline and any second letter only qualifies it -- AD is
        architectural demolition, AS architectural site, IA interiors
        architectural. A and I are the disciplines that draw and schedule
        doors. Still an allowlist, so a sheet whose number could not be read
        is skipped rather than scanned.

        The prefixes used to be listed one by one, and every new numbering
        scheme fell outside the list: a church renovation numbered its whole
        architectural set IA0.00 to IA10.11, and its floor plans were all
        rejected before their titles were read.
        """
        discipline = self.discipline
        if discipline in _NOT_ARCHITECTURAL:
            return False
        return discipline[:1] in _DRAWS_DOORS or discipline in _ARCHITECTURAL

    @property
    def level(self) -> str:
        """Which storey this sheet draws, named the same way every time.

        A door belongs to a floor of a building; it does not belong to a sheet
        number. One project draws its three storeys on five sheets and a reader
        asked for "the floor plan" means one of three things, not one of five.

        Empty where the title names no storey, which is most single-floor jobs
        and is not a failure -- it means "the building", and everything lands in
        one group as it should.
        """
        title = self.title.upper()
        found = _LEVEL.search(title)
        if found:
            number, ordinal, word = found.groups()
            if number:
                name = f"LEVEL {number}"
            elif ordinal:
                name = f"LEVEL {_ORDINAL[ordinal]}" if ordinal in _ORDINAL \
                    else ordinal
            else:
                name = "MEZZANINE" if word.startswith("MEZZ") else word
        else:
            name = ""
        phase = _PHASE.search(title)
        if phase:
            # Same floor, different scope of work. Keeping them apart is the
            # difference between three plans and three copies of one plan.
            return f"{name} PHASE {phase.group(1)}".strip()
        return name

    @property
    def is_enlargement(self) -> bool:
        """A room drawn large, rather than an area of the building.

        The word ENLARGED does not settle it. "ENLARGED FLOOR PLAN PART 'A'"
        is a floor plan -- an area with rooms and corridors, carrying 51 doors
        and its own key plan -- while "ENLARGED RESTROOM PLAN" beside it is one
        room blown up to show fixtures. Both say ENLARGED; only one is where a
        door gets counted.

        What separates them is whether the title still claims to be the floor
        plan. Where it does, the sheet draws part of the building, however the
        architect scaled it.
        """
        title = self.title.upper()
        if not any(word in title for word in _ENLARGED):
            return False
        return "FLOOR PLAN" not in title

    @property
    def is_floor_plan(self) -> bool:
        """Does this sheet draw the building in plan, with doors in it?

        Matching the words "FLOOR PLAN" was too narrow. Real sets title the
        same drawing "LEVEL 1 PLAN OVERALL", "FLOOR & LIGHTING PLAN",
        "ENLARGED PLAN - EAST" or "UNIT PLANS", and on one 187-page set the
        only titles containing "FLOOR PLAN" belonged to the *mechanical*
        sheets.

        So: any architectural sheet whose title says PLAN, minus the plans that
        are of something other than the floor.

        Two kinds of exclusion, and telling them apart matters. A ceiling plan
        or a foundation plan is a different surface and loses outright. A
        finish, furniture or power plan is *this* floor drawn again for another
        trade -- so it loses too, but only if the title does not also say it is
        the floor plan, because sets that combine the two exist.
        """
        # A trade word before BUILDING names the building, not the trade's
        # plan: TRWD's architect titles every sheet of its ELECTRICAL BUILDING
        # so, AA-101 ELECTRICAL BUILDING FLOOR PLAN among them, and the word
        # ELECTRICAL threw out the one plan its doors are drawn on. The trade's
        # own plans are kept out by their sheet numbers, E, M and P.
        title = _BUILDING_NAMED.sub("", self.title.upper())
        if not _SAYS_PLAN.search(title):
            return False
        # One sheet, two drawings. "FLOOR PLAN AND REFLECTED CEILING PLAN" is a
        # real title: the floor plan is drawn on the left of the sheet and the
        # ceiling plan on the right, and its doors are on the former. Rejecting
        # it for the word CEILING loses four sheets of floor plans on one set.
        #
        # Narrow on purpose -- it lets a ceiling through and nothing else. A
        # demolition or roof plan that also says FLOOR PLAN is still rejected,
        # because those are about a different set of doors or none at all.
        both = _is_the_floor(title)
        for word in _NOT_A_FLOOR_PLAN:
            if _says(title, word) and not (both and word in _SHARES_THE_SHEET):
                return False
        if any(_says(title, word) for word in _ONE_PART_OF_IT):
            return False
        if both:
            return True
        return not any(_says(title, word) for word in _ANOTHER_SUBJECT)


# Where a title block lives, as a fraction of the sheet: the right-hand strip
# on most sets, the bottom band on the rest. Only these are recognised, because
# reading a whole 34x22" sheet to find two lines of text is minutes of work for
# an answer that is always in the same corner.
# The corner the drawing number sits in, then the bottom band for sets that
# run their title block along the foot of the sheet. A corner is a quarter of
# the pixels of a full-height strip: 4.5s a page instead of 13.
_TITLE_STRIPS = ((0.74, 0.55, 1.0, 1.0), (0.0, 0.82, 1.0, 1.0))
# Pages per document we are willing to recognise while indexing. A flattened
# set is normally a dozen architectural sheets; a document that needs more than
# this is not one we should be reading a title block at a time.
_MAX_OCR_PAGES = 40


def _says(title: str, word: str) -> bool:
    """`word` in `title` as a whole word or phrase, not inside another word.

    Matched as a fragment, SITE was found in COMPOSITE, and "COMPOSITE FLOOR
    PLAN - LEVEL 1" was thrown out as a site plan -- one church set lost both
    of its floor plans to it.
    """
    # A plural is the same word: KEYNOTES is a keynote block, PLANS are plans.
    return re.search(rf"(?<![A-Z]){re.escape(word)}S?(?![A-Z])", title) is not None


# The floor plan drawn together with another one: "FLOOR & LIGHTING PLAN",
# "FLOOR AND CEILING PLAN", "FLOOR/FINISH PLAN", "FLOOR + FURNITURE PLAN".
_FLOOR_WITH = re.compile(r"(?<![A-Z])FLOOR\s*(?:&|\+|/|AND)")


def _is_the_floor(title: str) -> bool:
    return (any(_says(title, word) for word in _IS_THE_FLOOR)
            or _FLOOR_WITH.search(title) is not None)


def _ocr_title_block(doc: PdfDoc, page: int) -> list[str]:
    """The title block of a page that carries no text, read as an image.

    A flattened sheet -- every glyph converted to outlines -- looks perfectly
    readable and reports zero text spans, so the sheet number and title are
    simply absent. On one set that is the entire architectural block, and the
    audit could then say nothing better than "no floor plan sheet was
    identified" about eleven sheets of floor plans.
    """
    from app.core import ocr

    if not ocr.available():
        return []
    seen = getattr(doc, "_ocr_pages", None)
    if seen is None:
        seen = doc._ocr_pages = set()
    if page not in seen and len(seen) >= _MAX_OCR_PAGES:
        return []
    seen.add(page)

    import fitz

    rect = doc.doc[page - 1].rect
    spans: list[str] = []
    for left, top, right, bottom in _TITLE_STRIPS:
        strip = fitz.Rect(rect.x0 + rect.width * left,
                          rect.y0 + rect.height * top,
                          rect.x0 + rect.width * right,
                          rect.y0 + rect.height * bottom)
        try:
            words = ocr.read(doc, page, clip=strip)
        except Exception as exc:  # noqa: BLE001 - unreadable is not fatal
            log.info("plan_index: could not read page %s as an image: %s",
                     page, exc)
            return []
        # Both readings, because they answer different questions. The lines
        # keep "A.121" standing alone, which is the only form the sheet-number
        # pattern can match; the stacked captions put "Floor Plan and" /
        # "Reflected" / "Ceiling Plan" back together, which is the only form
        # the title rules can match. Testing the number against the stacked
        # version rejected a perfectly good strip and fell through to a garbled
        # one, which is how "A.121 Floor Plan and Reflected Ceiling Plan"
        # became "CRAVING NUMEER: FN50K".
        # Captions first, so that when a joined caption and one of its own lines
        # are the same height the whole caption wins the tie. Ordered the other
        # way, "Floor Plan and Reflected Ceiling Plan" lost to its own last line
        # and the sheet was titled "Ceiling Plan" -- which reads as a ceiling
        # plan and was then excluded from the floor plans.
        lines = ocr.stitch_lines(words)
        captions = ocr.stack_block(lines)
        found = captions + [i for i in lines
                            if i.text not in {c.text for c in captions}]
        spans = [i.text for i in sorted(found, key=lambda i: -i.size)
                 if i.horizontal]
        if spans:
            log.info("plan_index: page %s read as an image (%d spans)",
                     page, len(spans))
            return spans
    return spans


def _largest_spans(doc: PdfDoc, page: int) -> list[str]:
    """The page's biggest text, largest first.

    Size is what separates the title block from the drawing: the sheet number
    is the largest thing on the sheet after the project name.
    """
    raw = doc.text_items(page - 1)
    if not raw:
        return _ocr_title_block(doc, page)[:_TITLE_SPANS]
    items = sorted(raw, key=lambda i: -i.size)
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        text = item.text.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= _TITLE_SPANS:
            break
    return out


# Below this many text spans, a page that carries a picture is a scan with a
# title block's worth of text on it -- the same line the audit draws for a
# page too bare to read.
_THIN_TEXT = 60


def _thin_scan(doc: PdfDoc, page: int) -> bool:
    try:
        return (doc.span_count(page - 1) < _THIN_TEXT
                and doc.has_raster(page - 1))
    except Exception:  # noqa: BLE001 - a page we cannot judge is read as text
        return False


# A drawing number written after the project's own: Hayden's title blocks
# number their sheets 19-016-A2, 19-016-A3, 19-016-A10.4.
_AFTER_PROJECT = re.compile(r"^\d+-\d+(?:-\d+)*[-_ ]+(\S+)$")


def _sheet_number(span: str) -> str:
    """The sheet number a title-block span gives, or "" if it gives none."""
    if SHEET_NUMBER.match(span):
        return span
    after = _AFTER_PROJECT.match(span)
    if after and SHEET_NUMBER.match(after.group(1)):
        return after.group(1)
    return ""


def sheet_of(doc: PdfDoc, page: int) -> PlanSheet:
    """The sheet number and title of one page.

    Both may come back empty -- a cover sheet or a photo page has neither, and
    that is information, not a failure.
    """
    spans = _largest_spans(doc, page)
    number = next((n for n in map(_sheet_number, spans) if n), "")
    if not number:
        # Not always among the largest: Hayden sets its notes' headings bigger
        # than 19-016-A2. Written after the project number it cannot be a
        # cross-reference, which never carries one, so look further for it.
        number = next(
            (after.group(1) for i in sorted(doc.text_items(page - 1),
                                            key=lambda i: -i.size)
             if (after := _AFTER_PROJECT.match(i.text.strip()))
             and SHEET_NUMBER.match(after.group(1))), "")
    if not number and _thin_scan(doc, page):
        # A scan laid over a title-block template: the template's labels are
        # text -- "Sheet Name", "Sheet No.", "Job No." -- and everything they
        # label is in the picture. Kraus's door schedule sheet is A3.00 FINISH
        # PLAN / SCHEDULES, and was read as a sheet with no number titled
        # "Sheet Name", so nothing pointed at it and the model was shown two
        # detail sheets instead.
        # Word by word: read off an image, the number arrives on one line with
        # whatever stands beside it -- "A3.00 2025-05", the job number.
        read = _ocr_title_block(doc, page)[:_TITLE_SPANS]
        found = next((w for s in read for w in s.split() if SHEET_NUMBER.match(w)), "")
        if found:
            spans, number = read, found
    # A block of notes about the plan is not the plan. On a set with no
    # bookmarks the title is whatever is set largest, and one sheet prints
    # "CONSTRUCTION PLAN KEYNOTES" at 25 pt in the corner while the drawing's
    # own caption, "CONSTRUCTION PLAN", sits under the plan at 19 pt. Taking
    # the bigger one called a floor plan a keynote list, and the sheet holding
    # every door in the project was never looked at.
    # Whole words: Kraus's engineer is in PLANO, Texas, and the block naming
    # them was taken for the title of its door schedule sheet.
    title = next(
        (s for s in spans
         if (any(_says(s.upper(), word) for word in _PLAN_WORDS)
             or "SCHEDULE" in s.upper())
         and not any(word in s.upper() for word in _NOT_A_TITLE)),
        "",
    )
    if not title:
        # Not every sheet is a plan or a schedule. Take the largest span that is
        # not the sheet number itself, so a details sheet still gets a name.
        title = next((s for s in spans if s != number and len(s) > 4
                      and not any(word in s.upper() for word in _NOT_A_TITLE)), "")
    return PlanSheet(page=page, number=number, title=title)


# A bookmark reads "A2.10 - LEVEL 1 PLAN OVERALL", sometimes with a sequence
# number in front: "067 A-610 - DOOR SCHEDULE".
#
# Or with nothing but a space: Safari Kid's outline is "A104 REFERENCE PLAN",
# "A105 DIMENSION PLAN". Requiring a dash rejected every entry, the title
# blocks were read instead, and they name only the project -- all 68 sheets
# came back "SAFARI KID", so the two plans could not be told apart.
_BOOKMARK = re.compile(
    r"^(?:\d+\s+)?"
    r"(?P<number>[A-Z]{1,3}[-.]?\d{1,3}(?:[.\-]\d{1,3})?[A-Za-z]?)"
    r"(?:\s*[-–—:]\s*|\s+)(?P<title>.+)$",
    re.IGNORECASE,
)


def from_bookmarks(doc: PdfDoc) -> list[PlanSheet]:
    """The sheet list read straight out of the PDF's outline.

    Five of six real sets carry one bookmark per sheet with its number, title
    and page. Reading them costs one call; rebuilding the same information by
    scanning the title block of every page costs 31 seconds on a 187-page set,
    and gets the title wrong often enough to lose whole projects -- one set's
    floor plans came back named "SUPPORTIVE HOUSING", which is the project.

    Returns [] when there is no outline, or when the outline is not per-sheet.
    The caller then falls back to reading the pages.
    """
    entries: list[tuple[str, str, int]] = []
    for title, page in doc.bookmarks():
        match = _BOOKMARK.match(title)
        if match:
            # Some outlines arrive URL-encoded: "FLOOR%2FFINISH PLAN".
            entries.append((match.group("number").upper(),
                            unquote(match.group("title")).strip(), page))
    if not entries:
        return []

    # An outline often repeats the whole list against page 1 -- the index page's
    # own group. A page claimed by many different sheets is a table of contents,
    # not a sheet, so drop it rather than believing 125 sheets share page 1.
    claims: dict[int, set[str]] = defaultdict(set)
    for number, _title, page in entries:
        claims[page].add(number)
    crowded = {page for page, numbers in claims.items() if len(numbers) > 1}

    seen: set[str] = set()
    sheets: list[PlanSheet] = []
    for number, title, page in entries:
        if page in crowded or number in seen:
            continue
        seen.add(number)
        sheets.append(PlanSheet(page=page, number=number, title=title))

    log.info("plan_index read %d sheets from the PDF outline", len(sheets))
    return sorted(sheets, key=lambda s: s.page)


def outline_is_usable(doc: PdfDoc, from_toc: list[PlanSheet]) -> bool:
    """Whether the outline lists enough of the set's sheets to be its sheet
    list -- `from_toc` being what from_bookmarks read out of it."""
    return len(from_toc) >= max(_MIN_BOOKMARKS, doc.page_count // 3)


def index_sheets(doc: PdfDoc, *, by_index: bool = True) -> list[PlanSheet]:
    """Every sheet, named -- from the outline if there is one, else by reading.

    The outline is exact and instant. Reading every page's title block is the
    fallback, and it is both slow and fallible; it stays because one real set
    in six has no outline at all.

    `by_index=False` leaves out putting the cover index's numbers and titles
    on the sheets -- for a caller that already knows the index is no help.
    """
    from_toc = from_bookmarks(doc)
    if outline_is_usable(doc, from_toc):
        # The outline names the pages it covers, and only those. A set merged
        # from several files can carry the outline of some and not the others:
        # one had bookmarks for its cover and for every consultant's sheets,
        # and none for the 82 architectural pages between them -- every floor
        # plan in the set -- so no plan was ever found. The pages it leaves out
        # are read from their title blocks.
        covered = {s.page for s in from_toc}
        rest = [sheet_of(doc, page) for page in range(1, doc.page_count + 1)
                if page not in covered]
        # The cover index names only the pages the outline leaves out. The
        # outline is the set's own list; the index is read off a drawing, by
        # OCR where it is a picture, and is wrong where the outline is not.
        # TRWD Volume I's outline names page 67 AA-101 ELECTRICAL BUILDING
        # FLOOR PLAN; its scanned index renamed it AA-501 "ELI", the sheet no
        # longer read as a floor plan, and its six doors were found but never
        # boxed. With nothing left out the index is not read at all.
        if by_index and rest:
            rest = _named_by_index(doc, rest)
        return sorted(from_toc + rest, key=lambda s: s.page)
    log.info("plan_index: no usable outline; reading %d title blocks",
             doc.page_count)
    sheets = [sheet_of(doc, page) for page in range(1, doc.page_count + 1)]
    return _named_by_index(doc, sheets) if by_index else sheets


def _named_by_index(doc: PdfDoc, sheets: list[PlanSheet]) -> list[PlanSheet]:
    """Each sheet's number and title as the cover sheet's drawing index gives
    them, where the page prints its own entry.

    The largest sheet-number-like text on a page is not always its number.
    One set draws grid and detail bubbles -- A5, C1, B3 -- larger than the
    title block's A-203, so its floor plans read as C1 and A5, were taken for
    another discipline's sheets, and never searched. A page's own number is
    the largest text on it that the index lists: references to other sheets
    are printed smaller, and a bubble is not in the index at all.
    """
    from app.core import drawing_index

    try:
        entries = drawing_index.read_entries(doc)
    except Exception:  # noqa: BLE001 - naming falls back to the title blocks
        return sheets
    listed = {drawing_index.normal_number(e.number): e for e in entries}
    if not listed:
        return sheets
    named = []
    for sheet in sheets:
        own = drawing_index.own_number(doc, sheet.page, listed)
        if own is None:
            named.append(sheet)
        else:
            named.append(PlanSheet(page=sheet.page, number=own.number,
                                   title=own.title or sheet.title))
    return named


def door_plans(doc: PdfDoc, sheets: list[PlanSheet], tags: set[str],
               schedule_pages: set[int]) -> list[PlanSheet]:
    """The sheets that draw this set's doors, found by its own door numbers.

    A sheet title is the wrong thing to ask. One set titles its floor plans
    PARTIAL MAIN FLOOR - EAST WING and never says PLAN; another titles its
    millwork elevations MILLWORK PLANS. What a door plan has, and nothing else
    has, is the schedule's door numbers printed across the drawing, one at
    each door. So:

      discipline  the door schedule's own -- its sheet A-806 says the doors
                  are drawn on A sheets. The mechanical and electrical plans
                  print the same numbers as room numbers;
      scattered   the numbers stand across the sheet, not down one column --
                  an area schedule or a room finish schedule lists them as a
                  table;
      new doors   each sheet kept adds doors no larger sheet already shows.
                  Sections, enlargements and elevations repeat doors the
                  plans carry, and drop out.

    Empty where the drawings print no door numbers as text; the caller then
    falls back to titles.

    Titles are still asked one thing: whether the sheet is plainly a drawing
    of something other than a plan. An exterior elevation prints every
    exterior door's number across the sheet, as a plan does, and on one set
    two of them and a building section outranked three of the five partial
    floor plans, took their doors, and pushed them out.
    """
    if not tags:
        return []
    by_page = {s.page: s for s in sheets}
    disciplines = {by_page[p].discipline for p in schedule_pages
                   if p in by_page and by_page[p].discipline}
    found: list[tuple[PlanSheet, set[str]]] = []
    for sheet in sheets:
        if sheet.page in schedule_pages:
            continue
        if disciplines and not _same_discipline(sheet, disciplines):
            continue
        if _not_a_plan(sheet.title):
            continue
        items = [i for i in stacked_tags.join(doc.text_items(sheet.page - 1), tags)
                 if i.text.strip() in tags]
        if len({i.text.strip() for i in items}) < _MIN_NEW_DOORS:
            continue
        if _in_one_column(items):
            continue
        found.append((sheet, {i.text.strip() for i in items}))

    # Most doors first. On a tie a reference plan goes last: Safari Kid draws
    # all 41 doors on both A104 REFERENCE PLAN and A105 DIMENSION PLAN, the
    # lower page used to win, and the doors belong on the dimension plan. Only
    # a tie -- a reference plan carrying doors no other sheet has still leads.
    found.sort(key=lambda f: (-len(f[1]), _says(f[0].title.upper(), "REFERENCE")))
    floor = max(_MIN_NEW_DOORS, int(len(tags) * _NEW_DOOR_SHARE))
    # New within its own phase. A renovation draws the same floor once per
    # phase, so phase III repeats door numbers phases I and II already showed
    # -- and on one set an overall index sheet claimed them first and phase
    # III, with ten doors, was dropped as adding nothing.
    covered: dict[str, set[str]] = defaultdict(set)
    kept = []
    for sheet, shows in found:
        phase = _phase_of(sheet.title)
        if len(shows - covered[phase]) >= floor:
            kept.append(sheet)
            covered[phase] |= shows
    return sorted(kept, key=lambda s: s.page)


def _phase_of(title: str) -> str:
    found = _PHASE.search((title or "").upper())
    return found.group(1) if found else ""


def shown_on(doc: PdfDoc, sheets: list[PlanSheet], tags: set[str]) -> set[str]:
    """Which of these door numbers the sheets print as text, between them."""
    return {i.text.strip() for s in sheets
            for i in stacked_tags.join(doc.text_items(s.page - 1), tags)
            if i.text.strip() in tags}


def _same_discipline(sheet: PlanSheet, disciplines: set[str]) -> bool:
    """Is this sheet drawn by the discipline that scheduled the doors?

    By the first letter, as `is_architectural` reads it: AB, AD and AE are
    architectural sheets like A. Matching the whole prefix threw away a set's
    basement plan, AB-111, because its schedule sat on an A sheet -- and with
    it the one door printed nowhere else. A prefix outside the A/I disciplines
    -- CR, a clean room -- still has to match exactly, or its C would let the
    civil sheets in.

    The first letter alone lets in too much: an interiors package numbered its
    electrical sheets IE1.01 to IE5.01 under an I schedule, and its one-line
    diagram then held the best-scoring door 101. So a sheet admitted on the
    letter alone must also be titled as a floor plan -- the electrical floor
    plan is not one, by the rule that has always said so.
    """
    if sheet.discipline in disciplines:
        return True
    first = {d[:1] for d in disciplines if d[:1] in _DRAWS_DOORS}
    return (sheet.discipline[:1] in first
            and sheet.discipline not in _NOT_ARCHITECTURAL
            and sheet.discipline not in _NOT_DOOR_PLANS
            and sheet.is_floor_plan)


# Architectural sub-disciplines that redraw the floor for another purpose. AG
# is graphics: a sign location plan prints every door number, as the plan
# does, and on one set 26 of 41 -- every one a copy.
_NOT_DOOR_PLANS = frozenset({"AG"})
# Drawings that show doors in another projection. Never a plan unless the
# title also says it is one -- "ENLARGED PLANS & ELEVATIONS" draws its doors in
# plan, "PARTIAL EXTERIOR ELEVATIONS" does not.
_OTHER_PROJECTION = ("ELEVATION", "SECTION", "DETAIL")
# The ceiling, which repeats every door number for its lights and is never
# where a door is drawn -- unless it shares the sheet with the floor plan.
_CEILING = ("REFLECTED CEILING", "CEILING PLAN", "RCP")
# A map of the set, not a drawing to count from. CHI's A-1.20 "FLOOR AND RCP
# INDEX" draws the whole floor with its room names and room numbers -- 112,
# 115 -- and no door tags at all, so every number matched there was a room.
# It outranked the phase plans that carry the real tags and took 112 and 115
# off A-1.22.
_INDEX = ("INDEX", "KEY PLAN")


def _not_a_plan(title: str) -> bool:
    """Does the title plainly name a drawing that is not a floor plan?"""
    title = (title or "").upper()
    if any(_says(title, word) for word in _INDEX):
        return True
    # The floor redrawn for another trade. It prints the same door numbers as
    # the floor plan, so it competes with it for every door and wins some: on
    # CHI, once the index sheet was out, A-1.38 EQUIPMENT PLAN took 101, 108,
    # 112, 115 and 130A off the phase plan the tester placed them on. The
    # title rule has always said this; the door-number pass did not ask it.
    if _SAYS_PLAN.search(title) and not _is_the_floor(title) \
            and any(_says(title, word) for word in _ANOTHER_SUBJECT):
        return True
    if any(_says(title, word) for word in _OTHER_PROJECTION) \
            and not _SAYS_PLAN.search(title):
        return True
    return any(_says(title, word) for word in _CEILING) and not _is_the_floor(title)


def _in_one_column(items) -> bool:
    """Do these door numbers stand down one column, as a table lists them?"""
    if len(items) < _MIN_NEW_DOORS:
        return False
    xs = sorted(i.x0 for i in items)
    best = max(sum(1 for x in xs if abs(x - anchor) <= _COLUMN_TOL) for anchor in xs)
    return best >= len(items) * _TABLE_SHARE


def other_architectural(sheets: list[PlanSheet],
                        exclude: list[PlanSheet]) -> list[PlanSheet]:
    """The rest of the architectural set, for a second look.

    A sheet title is not reliable enough to filter on alone. Real sets label
    the largest text on the sheet with the project name or the issue stamp, so
    `A-103` through `A-106` came back as "SUPPORTIVE HOUSING" and `A-110A` as
    "ISSUE FOR PERMIT" -- all of them floor plans, none of them detectable by
    title, and 22 doors on one set and 13 on another were reported missing
    because of it.

    So: search the plainly-titled plans first, and only widen to these for the
    doors still unaccounted for. That keeps a clean set clean and stops an
    awkwardly-labelled one from failing outright.
    """
    seen = {s.page for s in exclude}
    return [
        s for s in sheets
        if s.is_architectural and s.page not in seen
        and "SCHEDULE" not in s.title.upper()
    ]


def floor_plans(sheets: list[PlanSheet]) -> list[PlanSheet]:
    """The architectural sheets that draw the building in plan.

    Deliberately narrow. Elevations and details show doors too, but in another
    projection and mostly repeating what the plan already says; including them
    multiplies the reconciliation work for very little new information. On the
    reference set this is 5 sheets out of 187.
    """
    found = [s for s in sheets if s.is_architectural and s.is_floor_plan]
    log.info("plan_index floor plans: %s",
             [f"p{s.page} {s.number}" for s in found] or "none")
    return found
