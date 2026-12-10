"""Thin PyMuPDF wrapper: positioned text, vector rulings, rendering.

All three layers come from one library, which is the whole reason this service
is Python and not an extension of the TypeScript app (PLAN.md section 3).
"""

from __future__ import annotations

import logging
import re
import string
from dataclasses import dataclass
from pathlib import Path

import fitz

log = logging.getLogger(__name__)


class NotAPdfError(ValueError):
    pass


# Producers sometimes emit junk before the header, so look in a window rather
# than demanding it at byte zero.
_SIGNATURE_WINDOW = 2048


def _require_pdf_signature(path: Path) -> None:
    with path.open("rb") as handle:
        head = handle.read(_SIGNATURE_WINDOW)
    if b"%PDF" not in head:
        raise NotAPdfError("file does not start with a PDF signature")


@dataclass(slots=True)
class TextItem:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    size: float
    horizontal: bool
    # How the text is set, as the PDF records it. A set prints its door
    # numbers in one style and its room numbers in another, and these are two
    # of the things that differ. Empty / -1 where the source has no such fact
    # -- text read off an image, or an item built by hand.
    font: str = ""
    color: int = -1

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2


@dataclass(slots=True)
class Segment:
    """An axis-aligned ruling line. `pos` is x for vertical, y for horizontal."""

    pos: float
    start: float
    end: float

    @property
    def length(self) -> float:
        return self.end - self.start


@dataclass(slots=True)
class Rulings:
    vertical: list[Segment]
    horizontal: list[Segment]


# A line is treated as axis-aligned within this tolerance (pt).
_STRAIGHT_TOL = 0.8
# How far outside a piece of text a frame drawn round it may stand (pt), and
# how far its side may cut into the text's own box.
_FRAME_OUT = 3.0
_FRAME_IN = 1.0
# Lines at one position within this are the same line, and touch within this.
_FRAME_SAME = 1.0
_FRAME_TOUCH = 2.0


def _without_text_frames(rulings: Rulings, items: list) -> Rulings:
    """The page's lines less the frames drawn tightly round single words.

    Some drawings box their text: Wylie Tech Park's door table draws a frame
    round every heading -- "#", "OPENING", "DOOR", each sideways "TYPE" and
    "MATERIAL". Each frame's sides are short vertical lines, and they were
    taken as column rules: the ten-column table read as thirty, every heading
    stood in a column of its own one place right of its values, and no door
    got its number.

    A frame is a closed box hugging one piece of text -- a side each left and
    right, a top and a bottom -- whose sides nothing continues. A table's
    rules run on past any one word, through the rows above or below it; a
    table drawn one rectangle per cell continues each side in the next cell.
    Neither is touched.

    Only the frame's two sides go. They are what posed as columns; its top and
    bottom are as short as the word is wide, and a horizontal line counts as a
    row of the table only where it crosses most of it.
    """
    if not items:
        return rulings

    def index(segments: list[Segment]) -> dict[int, list[Segment]]:
        out: dict[int, list[Segment]] = {}
        for s in segments:
            out.setdefault(int(s.pos), []).append(s)
        return out

    def near(by_pos: dict[int, list[Segment]], lo: float, hi: float) -> list[Segment]:
        return [s for k in range(int(lo) - 1, int(hi) + 2) for s in by_pos.get(k, ())
                if lo <= s.pos <= hi]

    def continued(by_pos: dict[int, list[Segment]], side: Segment) -> bool:
        return any(o is not side and abs(o.pos - side.pos) <= _FRAME_SAME
                   and o.start <= side.end + _FRAME_TOUCH
                   and o.end >= side.start - _FRAME_TOUCH
                   and (o.start < side.start - _FRAME_TOUCH
                        or o.end > side.end + _FRAME_TOUCH)
                   for o in near(by_pos, side.pos - 1.5, side.pos + 1.5))

    def sides(by_pos, lo, hi, a, b, free: bool) -> tuple[list[Segment], list[Segment]]:
        """The lines at about lo and about hi running about a to b -- the near
        and far side of a box round a word. `free`: only ones nothing goes on
        from."""
        def at(edge: float, window: tuple[float, float]) -> list[Segment]:
            return [s for s in near(by_pos, *window)
                    if s.start >= a - _FRAME_OUT and s.end <= b + _FRAME_OUT
                    and s.end - s.start >= (b - a) * 0.6
                    and not (free and continued(by_pos, s))]
        return (at(lo, (lo - _FRAME_OUT, lo + _FRAME_IN)),
                at(hi, (hi - _FRAME_IN, hi + _FRAME_OUT)))

    v_by, h_by = index(rulings.vertical), index(rulings.horizontal)
    framed: set[int] = set()
    for item in items:
        left, right = sides(v_by, item.x0, item.x1, item.y0, item.y1, True)
        if not left or not right:
            continue
        top, bottom = sides(h_by, item.y0, item.y1, item.x0, item.x1, False)
        if top and bottom:
            framed.update(id(s) for s in left + right)
    if not framed:
        return rulings
    return Rulings([s for s in rulings.vertical if id(s) not in framed],
                   rulings.horizontal)


# How far a stroke may stand outside the text it draws (pt).
_GLYPH_IN = 0.5
# Width of the buckets the text is indexed by, for the containment test (pt).
_GLYPH_BUCKET = 50


def _without_glyph_strokes(rulings: Rulings, items: list) -> Rulings:
    """The page's lines less the letters drawn as lines.

    A CAD export can write its text twice: once as text, and once as the
    strokes of the plotter font, every letter a handful of short lines. One
    door schedule's sheet carried 15,464 vertical lines, 14,971 of them inside
    a word. Each upright stroke of a letter stood where a column rule might,
    the heading row was crossed by hundreds of them, and the fifteen-column
    table read as 82 columns: "DOOR NO." four times, "FROM ROOM" nine, and
    every door's values in columns no heading named.

    A rule of the table is never wholly inside one piece of text -- it runs
    past the word, through the cell or the table -- while a letter's stroke
    never leaves it. That is the whole test, so a table's own lines, however
    short, are kept wherever they stand clear of the text.
    """
    if not items:
        return rulings
    by_x: dict[int, list] = {}
    by_y: dict[int, list] = {}
    for item in items:
        if not item.text.strip():
            continue
        for k in range(int(item.x0) // _GLYPH_BUCKET, int(item.x1) // _GLYPH_BUCKET + 1):
            by_x.setdefault(k, []).append(item)
        for k in range(int(item.y0) // _GLYPH_BUCKET, int(item.y1) // _GLYPH_BUCKET + 1):
            by_y.setdefault(k, []).append(item)

    def in_text(across: float, lo: float, hi: float, vertical: bool) -> bool:
        for item in (by_x if vertical else by_y).get(int(across) // _GLYPH_BUCKET, ()):
            a0, a1, b0, b1 = ((item.x0, item.x1, item.y0, item.y1) if vertical
                              else (item.y0, item.y1, item.x0, item.x1))
            if (a0 - _GLYPH_IN <= across <= a1 + _GLYPH_IN
                    and b0 - _GLYPH_IN <= lo and hi <= b1 + _GLYPH_IN):
                return True
        return False

    return Rulings(
        [s for s in rulings.vertical if not in_text(s.pos, s.start, s.end, True)],
        [s for s in rulings.horizontal if not in_text(s.pos, s.start, s.end, False)])


# Segments shorter than this are noise (hatching, arrowheads, glyph strokes).
_MIN_SEG_LEN = 2.0


# get_text("dict") decodes embedded images into the result by default. On a
# 46 MB bid set full of rasters that dominates the scan; we only want spans.
_TEXT_FLAGS = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES

# Enough to cover the finder handing its candidates to the extractor.
_TEXT_CACHE_PAGES = 4

# How many straight pieces to cut a bezier into. One set draws every door swing
# as a single curve, and taking its chord -- one straight line where an arc was
# -- left the circle fitter nothing to fit: that project measured 0 swings.
#
# Four, measured rather than reasoned. More is not better, because each piece
# gets shorter and the pieces of an ordinary small curve fall through the
# `_MIN_SEG_LEN` noise floor, taking real arcs with them. Swings found:
#
#     steps       1     2     4     8
#     OBGYN      38    --    41    25
#     AT&T       37    37    38    38
#     BMK         0     2     2     2
_BEZIER_STEPS = 4

# Side of one cell in the per-page path index, in display points.
#
# Smaller cells reject more paths per query and cost more to hold, since a path
# is listed in every cell it crosses. Measured on a 65,415-path floor plan, over
# thirty 216 pt windows spread across the sheet:
#
#     cell        32     64    128    256    512
#     build      0.39   0.44   0.38   0.43   0.48   seconds, once per page
#     candidates  953   1096   1573   2204   4039   paths examined per query
#     query       7.0    7.9   10.3   13.1   23.1   ms
#
# 64 rather than 32: they are within a millisecond of each other at this window
# size, and 64 keeps the cell count down for the much wider windows the wall
# tagger asks for. Before the index the same query took 298 ms.
_GRID = 64.0


def upright(items: list[TextItem]) -> list[TextItem]:
    """Every item as part of a printed row, sideways ones included.

    A schedule with narrow columns turns its headings on their side: WIDTH,
    HEIGHT, THICKNESS and MATERIAL run bottom-to-top so they fit a column an
    inch wide, while DOOR NAME, LOCATION and COMMENT stay upright. One real set
    prints eight of its fourteen headings that way.

    Everything that finds a table starts by discarding text that is not
    horizontal, so on that set the header row was eight cells short: it scored
    four header words against a threshold of five and the page was refused,
    twice, on a sheet with 3,095 spans and seven "DOOR SCHEDULE" captions.

    Rotated text reports a bounding box whose *width* is the glyph height and
    whose *height* is the length of the words. So a sideways heading standing
    in the header row is an upright heading on the same baseline, one line tall,
    in the column it occupies -- and this is that, exactly:

        LOCATION    upright   x  260.0.. 321.8   y 182.2..196.4
        WIDTH       sideways  x  411.8.. 426.1   y 156.2..197.9
                              -> y 183.6..197.9, within a point of the row

    Nothing is dropped and nothing moves sideways, so a caller that only wanted
    the horizontal text gets what it had plus the headings it was missing.
    """
    out = [i for i in items if i.horizontal]
    for item in items:
        if item.horizontal:
            continue
        out.append(TextItem(item.x0, item.y1 - (item.x1 - item.x0),
                            item.x1, item.y1, item.text, item.size, True,
                            item.font, item.color))
    return out


def _is_horizontal(direction: tuple[float, float], matrix: "fitz.Matrix") -> bool:
    """Is this text line horizontal *as displayed*?

    `get_text()` reports direction in unrotated PDF space, so on a /Rotate 90
    sheet the visually horizontal text reads as (0, -1). Rotating the direction
    by the page matrix is what makes "horizontal" mean what a human sees.
    """
    dx, dy = direction
    tdx = matrix.a * dx + matrix.c * dy
    tdy = matrix.b * dx + matrix.d * dy
    return abs(tdx) >= abs(tdy)


# Text drawn in a font embedded without its character map arrives as the
# font's own glyph numbers. Real text never holds control characters, so a font
# whose text does is one of these -- see `_glyph_code_shifts`.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_READABLE = set(string.ascii_letters + string.digits + " .,-/'\"#&():;%+*=")
_MIN_READABLE = 0.9

# AutoCAD's SHX fonts are drawn as pen strokes, so a drawing exported with them
# has no text layer where that lettering is: SynergenX's floor plan prints 225
# pieces of lettering that way and 48 as text, its door numbers among the 225.
# Acrobat keeps each piece as a Square annotation it labels "AutoCAD SHX Text",
# the words in its contents and its box over the strokes.
_SHX = "SHX"
# AutoCAD's control codes inside that lettering: %%U and %%O switch an
# underline or overline on, the rest are symbols.
_CAD_CODES = {"%%U": "", "%%O": "", "%%D": "°", "%%P": "±", "%%C": "⌀"}
_CAD_CODE = re.compile(r"%%[UODPC]", re.IGNORECASE)
# How wide one character of SHX lettering is against its height, at the
# narrowest. A box much wider than its words allow was drawn round more than
# the line -- Acrobat boxes SynergenX's "FLOOR PLAN" title 310 by 303 points --
# and its height says nothing about the size the words are set in.
_SHX_CHAR_WIDTH = 0.6
# Lines of wrapped lettering stand this many sizes apart.
_SHX_LINE = 1.5
# The narrowest a character of it is drawn against its height: a 1, measured
# off a 111 boxed 12 wide and 13 tall, with a margin.
_SHX_NARROWEST = 0.25
# Up to this many characters a box's shape may fit the words read across or
# on end, since a few characters may be as narrow as 1s or as wide as Ws.
_SHX_SHORT = 3


def _shx_on_end(width: float, height: float, length: int) -> bool | None:
    """Whether a note's words read on end, by its box; None where the box
    could hold them either way.

    Upright, n characters of width w against height h box h by n*w; on end,
    n*w by h. With w anywhere from `_SHX_NARROWEST` of h to h, the two shapes
    overlap for a few characters -- two narrow 1s upright box like two wide Ws
    on end -- and only a box outside that overlap says which. A single
    character is never wider than tall upright, so its box always says.

    A longer note is on end only where its box is taller than its characters
    would stand side by side: a narrow 111 boxed 12 wide and 13 tall reads
    across.
    """
    if length > _SHX_SHORT:
        return height > width * max(1.0, _SHX_CHAR_WIDTH * length)
    ratio = height / width if width else float("inf")
    if length == 1:
        return ratio < 1.0
    upright = ratio <= 1.0 / (_SHX_NARROWEST * length)
    on_end = ratio >= _SHX_NARROWEST * length
    if upright != on_end:
        return on_end
    return None


def _shx_items(page, matrix, have: list[TextItem]) -> list[TextItem]:
    """The SHX lettering on a page as text items, where the text layer does not
    already carry it. See `_SHX`.

    Read off the annotations' own keys rather than through PyMuPDF's
    annotation objects, which build every property of each one: on Hayden's 28
    sheets, 10,769 notes took 28 s that way and 1.8 s this way.
    """
    doc = page.parent
    try:
        squares = [x[0] for x in page.annot_xrefs()
                   if x[1] == fitz.PDF_ANNOT_SQUARE]
    except Exception:  # noqa: BLE001 - a page whose annotations cannot be read has none
        return []
    notes = []
    for xref in squares:
        try:
            label = doc.xref_get_key(xref, "T")[1] + doc.xref_get_key(xref, "Subj")[1]
            if _SHX not in label:
                continue
            kind, content = doc.xref_get_key(xref, "Contents")
            box = doc.xref_get_key(xref, "Rect")[1]
            corners = [float(v) for v in box.strip("[]").split()]
        except Exception:  # noqa: BLE001 - one unreadable note is skipped
            continue
        if kind != "string" or len(corners) != 4:
            continue
        text = " ".join(_CAD_CODE.sub(lambda m: _CAD_CODES[m.group(0).upper()],
                                      content).split())
        if not text:
            continue
        # The key is in PDF space, corners in any order; into the page's
        # space, then turned as the page is shown.
        rect = (fitz.Rect(corners) * page.transformation_matrix).normalize() * matrix
        x0, x1 = sorted((rect.x0, rect.x1))
        y0, y1 = sorted((rect.y0, rect.y1))
        notes.append((x0, y0, x1, y1, text,
                      _shx_on_end(x1 - x0, y1 - y0, len(text))))

    # A note whose box could read either way reads as most of the sheet's
    # lettering does.
    decided = [on_end for *_, on_end in notes if on_end is not None]
    usual = sum(decided) * 2 > len(decided)

    out: list[TextItem] = []
    for x0, y0, x1, y1, text, on_end in notes:
        horizontal = not (usual if on_end is None else on_end)
        across, along = (y1 - y0, x1 - x0) if horizontal else (x1 - x0, y1 - y0)
        # The box's height is the size, unless the box is far taller than one
        # line of its words could be: a narrow number such as 111 is not set
        # smaller than 115 for being narrow. A box that tall holds wrapped
        # lines -- Hayden's door list boxes a 200-character description 303
        # by 52 points -- and the size is what fills that area with that many
        # characters, a line apart.
        most = along / (_SHX_CHAR_WIDTH * len(text))
        size = across
        if across > 2 * most:
            size = min(across, (across * along
                                / (_SHX_LINE * _SHX_CHAR_WIDTH * len(text))) ** 0.5)
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        # Where the export also wrote the words as text, the text stands.
        if any(i.text == text and i.x0 <= cx <= i.x1 and i.y0 <= cy <= i.y1
               for i in have):
            continue
        out.append(TextItem(x0, y0, x1, y1, text, round(size, 2), horizontal,
                            _SHX))
    return out


def _glyph_code_shifts(raw: dict) -> dict[str, int]:
    """For each font whose text is glyph numbers, the shift that reads it.

    A CAD export can embed a font without the map from its glyphs to letters;
    the text layer then holds glyph numbers, which sit a fixed distance below
    the letters they draw. One set's title blocks read "$-806" with control
    characters for A-806, and "62&,$/" for SOCIAL. The sheet numbers matched
    nothing in the drawing index and no sheet title named a floor plan, so the
    schedule sheets were never led to and the plans were never found.

    The distance is measured, not assumed: it is the shift that turns all of
    the font's text on the page into ordinary characters. A font for which no
    shift does is left as it came.
    """
    by_font: dict[str, list[str]] = {}
    for block in raw.get("blocks", ()):
        for line in block.get("lines", ()):
            for span in line.get("spans", ()):
                by_font.setdefault(span.get("font", ""), []).append(span["text"])

    shifts: dict[str, int] = {}
    for font, texts in by_font.items():
        joined = "".join(texts)
        if not _CONTROL.search(joined):
            continue
        chars = [ord(ch) for ch in joined if not ch.isspace() or _CONTROL.match(ch)]
        # Only a font whose text as it stands cannot be read. A readable font
        # with one stray symbol in it -- a bullet stored as a control code --
        # was shifted wholesale on one set, and every word in it turned to
        # nonsense.
        if sum(chr(code) in _READABLE for code in chars) >= len(chars) * _MIN_READABLE:
            continue
        best, best_share = 0, 0.0
        # Most of it, not all: a symbol drawn in the same font -- a trademark
        # sign in a title block -- has no ordinary character to land on.
        for shift in range(1, 96):
            share = sum(chr(code + shift) in _READABLE for code in chars) / len(chars)
            if share > best_share:
                best, best_share = shift, share
        if best and best_share >= _MIN_READABLE:
            shifts[font] = best
    return shifts


# Memory taken per byte of a page's drawing instructions once parsed into
# paths; the upper end of what was measured -- see PdfDoc.geometry_mb.
_PARSED_BYTES_PER_BYTE = 35


def _geometry_budget_mb() -> int:
    from app.config import get_settings

    return get_settings().geometry_budget_mb


class PdfDoc:
    """Owns a fitz.Document. Use as a context manager."""

    def __init__(self, source: bytes | str | Path):
        """Open from bytes, or from a path.

        A path is the cheap route for a large set: PyMuPDF reads pages from
        disk as they are needed, so memory stays roughly flat. Handing it bytes
        means the whole file sits in memory twice -- ours and its copy -- which
        is around a gigabyte for a 500 MB drawing set before a page is read.
        """
        doc = None
        try:
            if isinstance(source, (str, Path)):
                # Check the signature ourselves first. On a file it cannot
                # parse, PyMuPDF raises *after* taking a handle and does not
                # release it, and Windows will not delete an open file -- so a
                # rejected upload could not be cleaned up.
                _require_pdf_signature(Path(source))
                doc = fitz.open(str(source))
                self.size_bytes = Path(source).stat().st_size
            else:
                doc = fitz.open(stream=source, filetype="pdf")
                self.size_bytes = len(source)
            if doc.page_count == 0:
                raise NotAPdfError("PDF contains no pages")
        except Exception as exc:  # noqa: BLE001 - any failure means unreadable
            # Release the handle before propagating. Windows will not delete a
            # file that is still open, so a half-opened temp upload would leave
            # the caller unable to clean it up.
            if doc is not None:
                try:
                    doc.close()
                except Exception:  # noqa: BLE001 - close must never mask this
                    pass
            raise exc if isinstance(exc, NotAPdfError) else NotAPdfError(str(exc))
        self.doc = doc
        self._text_cache: dict[int, list[TextItem]] = {}
        # How many spans each page read carried. Kept for every page, unlike
        # the spans themselves, so a page read once is never read again to be
        # counted.
        self._span_counts: dict[int, int] = {}
        self._drawing_page: int = -1
        self._drawing_cache: list | None = None
        self._drawing_index: dict | None = None

    def __enter__(self) -> PdfDoc:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        try:
            self.doc.close()
        except Exception:  # noqa: BLE001 - close must never raise
            pass

    @property
    def page_count(self) -> int:
        return self.doc.page_count

    @property
    def size_mb(self) -> float:
        return round(self.size_bytes / (1024 * 1024), 2)

    def text_items(self, page_index: int) -> list[TextItem]:
        """Non-empty spans with exact bboxes, in display space.

        Only the most recent pages are cached. The finder touches every page but
        the extractor revisits only the handful it picked, so keeping all of them
        costs a lot of memory on a 100-page set to serve one or two hits.
        """
        cached = self._text_cache.get(page_index)
        if cached is not None:
            return cached
        page = self.doc[page_index]
        matrix = page.rotation_matrix
        raw = page.get_text("dict", flags=_TEXT_FLAGS)
        items: list[TextItem] = []
        # CAD exports routinely draw the same run twice at the same spot. Left
        # in, every such cell reads "VALUE VALUE" once the cell text is joined.
        seen: set[tuple[int, int, str]] = set()
        shifts = _glyph_code_shifts(raw)
        for block in raw["blocks"]:
            if block.get("type") != 0:  # 0 = text, 1 = image
                continue
            for line in block["lines"]:
                horizontal = _is_horizontal(line.get("dir", (1.0, 0.0)), matrix)
                for span in line["spans"]:
                    text = span["text"]
                    shift = shifts.get(span.get("font", ""))
                    # Only a span that is itself unreadable. A font can carry
                    # both: one set's notes font reads DOOR GENERAL NOTES
                    # correctly beside runs of glyph numbers, and shifting the
                    # whole font turned the readable words to nonsense.
                    if shift and _CONTROL.search(text):
                        text = "".join(chr(ord(ch) + shift) for ch in text)
                    text = text.strip()
                    if not text:
                        continue
                    rect = fitz.Rect(span["bbox"]) * matrix
                    fingerprint = (round(rect.x0 * 2), round(rect.y0 * 2), text)
                    if fingerprint in seen:
                        continue
                    seen.add(fingerprint)
                    items.append(
                        TextItem(rect.x0, rect.y0, rect.x1, rect.y1, text,
                                 span.get("size", 0.0), horizontal,
                                 span.get("font", ""), span.get("color", -1))
                    )
        items.extend(_shx_items(page, matrix, items))
        if len(self._text_cache) >= _TEXT_CACHE_PAGES:
            self._text_cache.pop(next(iter(self._text_cache)))
        self._text_cache[page_index] = items
        self._span_counts[page_index] = len(items)
        return items

    def span_count(self, page_index: int) -> int:
        """How many pieces of text the page carries, read only if it has not
        been already."""
        if page_index not in self._span_counts:
            self.text_items(page_index)
        return self._span_counts[page_index]

    def _drawings(self, page_index: int) -> list | None:
        """The page's vector paths, parsed once.

        Finding a door's swing asks for the segments in a small window, and a
        sheet has forty doors on it -- so the same page was being parsed forty
        times over. On one 36-door plan that was 84 seconds of work to answer a
        question worth about two. Only the most recent page is kept, because
        the callers work through a sheet at a time and the parsed form of a
        busy drawing is large.
        """
        if self._drawing_page == page_index:
            return self._drawing_cache
        # Let the last sheet go before parsing the next. Held across the parse,
        # two busy sheets sat in memory at once.
        self._drawing_page, self._drawing_cache, self._drawing_index = None, None, None
        estimate = self.geometry_mb(page_index)
        budget = _geometry_budget_mb()
        if estimate > budget:
            log.warning("page %d: about %.0f MB of drawing geometry, over the %d MB "
                        "budget; door swings on this sheet are not measured",
                        page_index + 1, estimate, budget)
            paths = None
        else:
            try:
                paths = self.doc[page_index].get_drawings()
            except Exception:  # noqa: BLE001 - malformed content streams happen
                paths = None
        self._drawing_page, self._drawing_cache = page_index, paths
        self._drawing_index = None
        return paths

    def geometry_mb(self, page_index: int) -> float:
        """Roughly how much memory this page's parsed vector paths would take.

        Read off the size of the page's drawing instructions, which costs a
        fraction of a second: parsed, each byte of them takes 24-35 bytes of
        memory (measured on sheets from 2.5 to 138 MB of instructions).
        """
        try:
            size = sum(len(self.doc.xref_stream(x) or b"")
                       for x in self.doc[page_index].get_contents())
        except Exception:  # noqa: BLE001 - an unreadable stream is parsed as before
            return 0.0
        return size * _PARSED_BYTES_PER_BYTE / 1048576

    def _path_index(self, page_index: int, paths: list) -> dict:
        """Which paths lie in which part of the sheet, built once per page.

        Caching the parsed paths stopped the page being re-parsed forty times.
        It did not stop each of those forty questions *walking* all of them: a
        door swing is looked for in a window about 0.7% of the sheet, and
        answering it meant building a rotated rectangle for every one of 65,415
        paths to reject 65,198 of them. One such query costs 0.29 s and returns
        217 segments, so 99.3% of the work was thrown away -- and the arc pass
        asks roughly 1,500 of them across a set's floor plans.

        So: bucket the paths into a coarse grid of display-space cells, once.
        A window then visits the handful of cells it covers instead of the
        whole sheet. Nothing about the answer changes -- the same paths are
        tested by the same rectangle test, in the same order -- only the ones
        that could never have matched are skipped.

        Paths whose rectangle cannot be read go in `loose` and are always
        visited, because a path we cannot place is not a path we may drop.
        """
        if self._drawing_index is not None:
            return self._drawing_index

        matrix = self.doc[page_index].rotation_matrix
        cells: dict[tuple[int, int], list[int]] = {}
        loose: list[int] = []
        boxes: list[tuple[float, float, float, float] | None] = []

        for i, path in enumerate(paths):
            try:
                r = fitz.Rect(path["rect"]) * matrix
                box = (min(r.x0, r.x1), min(r.y0, r.y1),
                       max(r.x0, r.x1), max(r.y0, r.y1))
            except (KeyError, ValueError, TypeError):
                boxes.append(None)
                loose.append(i)
                continue
            boxes.append(box)
            # A path spanning many cells is listed in each of them. Sheet
            # borders and long walls do that; they are few, and the
            # alternative -- a quadtree -- is more code for the same answer.
            for cx in range(int(box[0] // _GRID), int(box[2] // _GRID) + 1):
                for cy in range(int(box[1] // _GRID), int(box[3] // _GRID) + 1):
                    cells.setdefault((cx, cy), []).append(i)

        self._drawing_index = {"cells": cells, "loose": loose, "boxes": boxes}
        return self._drawing_index

    def _paths_near(self, page_index: int, paths: list,
                    within: tuple[float, float, float, float]) -> list[int]:
        """Indices of the paths that could touch `within`, in path order.

        Order is preserved deliberately: the arc finder builds chains out of
        segments that touch each other, and a chain built in a different order
        is a different chain.
        """
        index = self._path_index(page_index, paths)
        lo_x, lo_y, hi_x, hi_y = within
        found: set[int] = set(index["loose"])
        cells = index["cells"]
        for cx in range(int(lo_x // _GRID), int(hi_x // _GRID) + 1):
            for cy in range(int(lo_y // _GRID), int(hi_y // _GRID) + 1):
                hit = cells.get((cx, cy))
                if hit:
                    found.update(hit)
        return sorted(found)

    def bookmarks(self) -> list[tuple[str, int]]:
        """The PDF's own outline as (title, 1-indexed page).

        Drawing sets are usually bookmarked one entry per sheet, carrying the
        sheet number, its title and its page in one place. That is the whole
        table of contents the pipeline otherwise reconstructs by reading the
        title block of all 187 pages.

        Empty when the file has no outline, which happens and is not an error.
        """
        try:
            return [(str(title).strip(), int(page))
                    for _level, title, page in self.doc.get_toc()
                    if page and page > 0]
        except Exception:  # noqa: BLE001 - a malformed outline is not fatal
            return []

    def segments(self, page_index: int,
                 within: tuple[float, float, float, float] | None = None
                 ) -> list[tuple[float, float, float, float]]:
        """Every vector segment on the page, at any angle, in display space.

        `rulings()` keeps only the horizontal and vertical lines, because tables
        are made of those. A door swing is made of neither: it is an arc, drawn
        as a chain of short segments at every angle in between, and finding one
        needs all of them.

        `within` bounds the search to a rectangle in display points. That matters
        for more than speed: a sheet carries tens of thousands of segments, and
        the only reason arcs can be found at all is that something else has
        already said roughly where to look.
        """
        page = self.doc[page_index]
        matrix = page.rotation_matrix
        out: list[tuple[float, float, float, float]] = []

        def add(x0: float, y0: float, x1: float, y1: float) -> None:
            a = fitz.Point(x0, y0) * matrix
            b = fitz.Point(x1, y1) * matrix
            if a.x == b.x and a.y == b.y:
                return
            if within is not None:
                lo_x, lo_y, hi_x, hi_y = within
                if (max(a.x, b.x) < lo_x or min(a.x, b.x) > hi_x
                        or max(a.y, b.y) < lo_y or min(a.y, b.y) > hi_y):
                    return
            out.append((a.x, a.y, b.x, b.y))

        drawings = self._drawings(page_index)
        if drawings is None:
            return []

        clip = fitz.Rect(*within) if within else None
        # Only the paths whose cell the window touches. Everything else could
        # not have passed the rectangle test below, so skipping it changes
        # nothing but the time taken -- see _path_index.
        if within is not None and drawings:
            candidates = (drawings[i] for i in
                          self._paths_near(page_index, drawings, within))
        else:
            candidates = drawings
        for path in candidates:
            # Whole paths can be skipped on their bounding box; most of a sheet
            # is nowhere near any given door.
            #
            # The rect has to be rotated first. `within` is in display space --
            # it comes from a door tag's position, and text is reported rotated
            # -- while `path["rect"]` is raw PDF space. On a /Rotate 270 sheet
            # the two do not overlap at all, so this test rejected every path on
            # the page and the arc finder saw an empty drawing. One 85-door set
            # is rotated on every sheet and reported 0 swings because of it.
            if clip is not None:
                try:
                    if not (fitz.Rect(path["rect"]) * matrix).intersects(clip):
                        continue
                except (KeyError, ValueError):
                    pass
            for item in path["items"]:
                kind = item[0]
                if kind == "l":
                    a, b = item[1], item[2]
                    add(a.x, a.y, b.x, b.y)
                elif kind == "c":
                    # Walk the curve, do not take its chord.
                    #
                    # The chord was "good enough" on the assumption that CAD
                    # exports arcs as chains of short straight lines. Plenty do
                    # not: one set draws every door swing as a single bezier,
                    # and a single bezier reduced to a chord is one straight
                    # line -- so the arc finder, which needs a chain of at
                    # least four touching pieces to fit a circle to, saw
                    # nothing at all. That set reported 2 swings across 144
                    # doors while its drawings show an arc at almost every one.
                    #
                    # Flattening costs a handful of points per curve and makes
                    # those arcs measurable exactly like any other.
                    p0, p1, p2, p3 = item[1], item[2], item[3], item[4]
                    previous = (p0.x, p0.y)
                    for step in range(1, _BEZIER_STEPS + 1):
                        t = step / _BEZIER_STEPS
                        s = 1.0 - t
                        px = (s * s * s * p0.x + 3 * s * s * t * p1.x
                              + 3 * s * t * t * p2.x + t * t * t * p3.x)
                        py = (s * s * s * p0.y + 3 * s * s * t * p1.y
                              + 3 * s * t * t * p2.y + t * t * t * p3.y)
                        add(previous[0], previous[1], px, py)
                        previous = (px, py)
                elif kind == "re":
                    r = item[1]
                    add(r.x0, r.y0, r.x1, r.y0)
                    add(r.x0, r.y1, r.x1, r.y1)
                    add(r.x0, r.y0, r.x0, r.y1)
                    add(r.x1, r.y0, r.x1, r.y1)
        return out

    def rulings(self, page_index: int) -> Rulings:
        """Every vector line on the page, split into vertical and horizontal.

        Table rulings become a query rather than a heuristic. `pdfjs-dist` cannot
        do this -- it is why the TypeScript pipeline samples pixels instead.
        """
        page = self.doc[page_index]
        matrix = page.rotation_matrix
        vertical: list[Segment] = []
        horizontal: list[Segment] = []

        def add(x0: float, y0: float, x1: float, y1: float) -> None:
            # Same display-space transform as the text, or on a rotated page the
            # rulings and the text they bound would disagree about which way is up.
            a = fitz.Point(x0, y0) * matrix
            b = fitz.Point(x1, y1) * matrix
            x0, y0, x1, y1 = a.x, a.y, b.x, b.y
            dx, dy = abs(x1 - x0), abs(y1 - y0)
            if dx < _STRAIGHT_TOL and dy >= _MIN_SEG_LEN:
                vertical.append(Segment((x0 + x1) / 2, min(y0, y1), max(y0, y1)))
            elif dy < _STRAIGHT_TOL and dx >= _MIN_SEG_LEN:
                horizontal.append(Segment((y0 + y1) / 2, min(x0, x1), max(x0, x1)))

        drawings = self._drawings(page_index)
        if drawings is None:
            return Rulings([], [])

        for path in drawings:
            for item in path["items"]:
                kind = item[0]
                if kind == "l":
                    a, b = item[1], item[2]
                    add(a.x, a.y, b.x, b.y)
                elif kind == "re":
                    r = item[1]
                    # A rect draws four rulings; thin rects are lines themselves.
                    add(r.x0, r.y0, r.x1, r.y0)
                    add(r.x0, r.y1, r.x1, r.y1)
                    add(r.x0, r.y0, r.x0, r.y1)
                    add(r.x1, r.y0, r.x1, r.y1)
                elif kind == "qu":
                    q = item[1]
                    add(q.ul.x, q.ul.y, q.ur.x, q.ur.y)
                    add(q.ll.x, q.ll.y, q.lr.x, q.lr.y)
                    add(q.ul.x, q.ul.y, q.ll.x, q.ll.y)
                    add(q.ur.x, q.ur.y, q.lr.x, q.lr.y)

        try:
            items = self.text_items(page_index)
        except Exception:  # noqa: BLE001 - without the text, keep every line
            items = []
        # Frames first: a frame hugging its word can stand inside the glyph
        # test's margin, and the frame test needs its top and bottom to see it.
        return _without_glyph_strokes(
            _without_text_frames(Rulings(vertical, horizontal), items), items)

    def render_png(
        self, page_index: int, dpi: int = 200, clip: tuple[float, float, float, float] | None = None
    ) -> bytes:
        page = self.doc[page_index]
        rect = fitz.Rect(*clip) if clip else None
        return page.get_pixmap(dpi=dpi, clip=rect).tobytes("png")

    def has_raster(self, page_index: int) -> bool:
        """Does this page carry a bitmap? A page with no text and an image on it
        is a scan; one with neither is simply blank and not worth rendering."""
        try:
            return bool(self.doc[page_index].get_images(full=False))
        except Exception:  # noqa: BLE001 - a broken xref must not be fatal
            return False

    def page_size(self, page_index: int) -> tuple[float, float]:
        r = self.doc[page_index].rect
        return r.width, r.height
