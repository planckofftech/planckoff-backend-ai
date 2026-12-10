"""Phase 3 -- map printed column headers to canonical field names.

Every firm names columns differently: HW / HDW / HDWE SET / HARDWARE GROUP all
mean the same thing. Without this the extractor works on exactly one firm's
drawings.
"""

from __future__ import annotations

import re

from app.schemas import CANONICAL_FIELDS

# Order matters: qualified aliases are tested before bare ones, or "FINISH"
# swallows "FRAME FINISH" and every frame column lands in the door column.
HEADER_ALIASES: list[tuple[str, list[str]]] = [
    ("frame_material", ["FRAME MATERIAL", "FRAME MATL", "FRM MATERIAL", "FRAME MAT"]),
    ("frame_finish", ["FRAME FINISH", "FRM FINISH", "FRAME FIN"]),
    # Before door_type, whose bare TYPE would take "FRAME TYPE" otherwise. The
    # frame's elevation is its type: AT&T heads it FRAME ELEVATION beside a
    # DOOR ELEVATION that holds the door's. "FR TYPE" is here, exactly, because
    # FR alone meant fire rating and once took a frame type for it.
    ("frame_type", ["FRAME TYPE", "FRAME ELEVATION", "FRAME ELEV", "FRM TYPE",
                    "FR TYPE", "FRAME TYP"]),
    # NUMBER is as common as NO. and was missing: two real schedules headed
    # their door column that way, and both fell through to guessing the tag
    # from the data. On one of them the guess failed and every row came back
    # with no door number at all.
    # SYMBOL: MAVANO's A6.0 heads its door numbers -- printed in circles, 1 to 6
    # -- SYMBOL. Missing it, the door column was a description headed only by
    # its DOOR band, which the prefix rule took for DOOR NUMBER, and every
    # door's "number" became "YKK AP INDUSTRIES 35D MEDIUM STILE DOOR".
    ("door_tag", ["#", "NO", "NO.", "NUMBER", "DOOR NUMBER", "MARK", "DOOR NO",
                  "DOOR NO.", "DOOR #", "TAG", "DOOR MARK", "DR NO",
                  "SYMBOL", "DOOR SYMBOL", "SYM"]),
    # A schedule names the room a door serves one of two ways. Some give both
    # sides -- FROM and TO -- and some give one, headed LOCATION or ROOM. The
    # single-column kind was unmapped entirely: six of twelve real sets print
    # it and only the one saying "FROM ROOM" was understood, so CORRIDOR,
    # KITCHEN, WAITING, RECEPTION, WAREHOUSE and SUITE - BATHROOM all sat in
    # `extra` where no column could show them. It is the field an estimator
    # reads after the door number.
    #
    # It maps to `from_space`, the side the door is approached from, because
    # that is what a one-sided column means: where this door is. `to_space`
    # stays empty on those sets rather than being invented.
    # Names only, not numbers: ROOM NO and ROOM NUMBER are a different column,
    # and on a sheet whose door column is poorly headed they would be taken for
    # the door's own number.
    ("from_space", ["FROM", "FROM ROOM", "FROM SPACE",
                    "DOOR LOCATION", "LOCATION", "ROOM NAME", "ROOM",
                    "SPACE", "RM NAME", "RM"]),
    ("to_space", ["TO", "TO ROOM", "TO SPACE"]),
    # "PANEL WIDTH" first: sheets that group columns under DOOR and FRAME print
    # a bare "WIDTH" under FRAME, and matching that would report the frame's
    # width as the door's.
    ("door_width", ["PANEL WIDTH", "LEAF WIDTH", "DOOR WIDTH", "WIDTH", "W", "WD"]),
    ("door_height", ["PANEL HEIGHT", "LEAF HEIGHT", "DOOR HEIGHT", "HEIGHT", "HT", "H"]),
    # A door's elevation is its type: the letter of the elevation drawing it is
    # built to -- F, F2, AL2. AT&T and The Cannon head it ELEVATION.
    ("door_type", ["PANEL TYPE", "LEAF TYPE", "DOOR TYPE", "DR TYPE", "TYPE",
                   "DOOR ELEVATION", "DOOR ELEV", "DR ELEV", "ELEVATION", "ELEV"]),
    ("door_thickness", ["DOOR THICKNESS", "DOOR THK", "PANEL THICKNESS",
                        "LEAF THICKNESS", "THICKNESS", "THK", "DR THK"]),
    # PANEL / LEAF qualify the door leaf, exactly as FRAME qualifies the frame.
    # MAT alone is a material: Victoria prints MAT for the door and again for
    # the frame, and the repeat goes to the frame (see _DOOR_TO_FRAME).
    ("door_material", ["PANEL MATERIAL", "PANEL MATL", "PANEL MAT L",
                       "LEAF MATERIAL", "DOOR MATERIAL", "DR MATERIAL",
                       # The door's face beside its CORE MATL (Austin Road).
                       "DOOR FACE MATL", "DOOR FACE MATERIAL", "FACE MATL",
                       "FACE MATERIAL",
                       "MATERIAL", "MATL", "MAT L", "DOOR MAT", "DR MAT", "MAT"]),
    ("door_finish", ["FINISH", "DOOR FINISH", "FIN", "DOOR FIN", "DR FIN"]),
    ("threshold", ["THRESHOLD", "THRESH"]),
    ("fire_rating", ["F.R", "F_R", "FR", "RATING", "FIRE RATING", "LABEL",
                     "FIRE RTG",
                     # Fire-resistance rating, as Canadian sets head it.
                     "FRR", "FIRE RESISTANCE RATING",
                     # The fire label, by the lab that issues it in Canada
                     # and the US.
                     "ULC LABEL", "UL LABEL",
                     # Fire-protection rating: what Canada's code calls a
                     # door's rating, as FRR is the wall's.
                     "FPR", "FIRE PROTECTION RATING"]),
    ("hw_set", ["HW", "HDW", "HDWE", "HW SET", "HARDWARE", "HARDWARE SET",
                "HARDWARE GROUP", "HDW SET", "HDWE SET", "HW GROUP",
                "HDWR", "HDWR SET", "HDWR GROUP"]),
    # NOTE for "NOTE/REMARKS" (The Cannon), which only the prefix pass sees.
    ("comments", ["COMMENTS", "REMARKS", "NOTES", "COMMENT", "NOTE"]),
]

# Periods are dropped, not kept: sheets abbreviate with them -- DR. TYPE, NO.,
# MAT'L -- and keeping them stopped every such heading matching its alias.
_PUNCT = re.compile(r"[^A-Z0-9# ]+")

# What a door tag looks like when we have to recognise it from the data alone.
_MIN_PREFIX_ALIAS = 3
# The longest a stacked header's own name may be for the "leaf" pass to trust
# it. W, H, HT and WD are what schedules actually print under a SIZE band;
# anything longer than this has already had its chance at the rules above.
_MAX_LEAF_ALIAS = 2
# Single words allowed to match in the middle of a heading, so that
# "DOOR SIZE WIDTH" is read as a width.
#
# A door schedule states exactly one width, one height and one thickness, so
# those words cannot mean anything else on it. TYPE, RATING, MATERIAL and
# FINISH are the opposite: every one of them appears twice, qualified -- DOOR
# TYPE and FRAME TYPE, FIRE RATING and ACOUSTIC RATING. Matching those loose
# puts the frame's value in the door's column, and an acoustic rating in the
# fire rating.
_SAFE_MID_HEADING = frozenset({
    "WIDTH", "HEIGHT", "THICKNESS", "THK", "UNDERCUT",
    # A door schedule names the room a door serves once. FROM ROOM and TO ROOM
    # are claimed by the exact and prefix passes above and a field is claimed
    # only once, so matching these loose cannot take the far side's column.
    # It is what reads a heading the sheet mangled -- one set's column arrives
    # as "l ROOM", another's as "DOOR LOCATION FIRST FLOOR".
    "LOCATION", "ROOM",
})
# Fields that hold a room's name, never its number -- and how a heading says
# it holds a number: ROOM NO., ROOM NUMBER, ROOM #.
_NAMES_NOT_NUMBERS = frozenset({"from_space", "to_space"})
_NUMBERED = re.compile(r"\b(?:NO|NUMBER|NUM)$|#$")
# Which door field a repeated heading hands over to the frame. TYPE too: CHI
# prints TYPE / MATL for the door and again for the frame, and the frame's type
# sat in extra once the frame had a field for it.
_DOOR_TO_FRAME = {"door_material": "frame_material", "door_finish": "frame_finish",
                  "door_type": "frame_type"}
_MAX_TAG_LEN = 10
_MIN_TAG_ROWS = 3
_MIN_TAG_UNIQUENESS = 0.9
# A heading of two words, one saying "the number of" and the other naming a
# door, in either order: OPENING NUMBER, NO. DOOR, and "# OPENING" -- Wylie
# Tech Park prints # above a sideways OPENING, so the two read top-down.
_NUMBER_WORDS = frozenset({"#", "NO", "NUM", "NUMBER", "MARK", "TAG"})
_DOOR_WORDS = frozenset({"DOOR", "DR", "OPENING", "OPNG", "OPG"})
# One door number among several a cell lists -- "115,124", "116 - 123; 125 -
# 130", "101 THRU 114" -- for telling a door-number column from its values.
_LISTED = re.compile(r"\s*(?:[,;&]|\bAND\b|\bTHRU\b|\bTO\b|\s+[-–—]\s+)\s*")
_ONE_TAG = re.compile(r"^[A-Z0-9][A-Z0-9.\-–—]{0,9}$", re.I)


def _names_the_number(text: str) -> bool:
    words = text.split()
    return (len(words) == 2 and len(set(words) & _NUMBER_WORDS) == 1
            and len(set(words) & _DOOR_WORDS) == 1)


def _tag_length_ok(value: str) -> bool:
    """Short enough for a door number -- or a list of them, each short."""
    if len(value) <= _MAX_TAG_LEN:
        return True
    parts = [p for p in _LISTED.split(value) if p]
    return len(parts) >= 2 and all(_ONE_TAG.match(p) for p in parts)


def normalize(header: str) -> str:
    text = _PUNCT.sub(" ", header.upper())
    return re.sub(r"\s+", " ", text).strip()


# Words a stacked heading puts over a group of columns that say nothing about
# any one of them: ESC's DOOR DESIGN / FRAME DESIGN, DISD's DOOR INFORMATION.
# "DOOR DESIGN MATERIAL" is the door's material; with the band in the way no
# alias matched it, and six of ESC's thirteen columns went to extra.
_GROUP_WORDS = frozenset({"DESIGN", "INFORMATION", "INFO", "DATA"})
# A group named in the plural is still the door's or the frame's: DOORS over
# MATERIAL, FINISH and TYPE. Read as printed, "DOORS MATERIAL" matched no alias
# and both groups' six columns went to extra on one sheet.
_PLURAL_GROUP = {"DOORS": "DOOR", "FRAMES": "FRAME"}
# Words that make a thickness something other than the door's.
_NOT_THE_DOORS = ("FRAME", "WALL", "JAMB", "GLASS", "GLAZING", "LITE")


def without_group(text: str) -> str:
    """A normalized heading without its group words, and without the word
    the group repeated: "DOOR DESIGN DOOR TYPE" -> "DOOR TYPE"."""
    words = [_PLURAL_GROUP.get(w, w) for w in text.split() if w not in _GROUP_WORDS]
    out = [w for i, w in enumerate(words) if i == 0 or w != words[i - 1]]
    return " ".join(out)


def squeezed(text: str) -> str:
    """No spaces at all: a PDF that sets its heading letter by letter arrives
    as "FRAME ELEV ATIO N", which is FRAME ELEVATION with the gaps in it."""
    return text.replace(" ", "")


# Aliases go through the same normalizer as the headers they are matched
# against, or "F.R" never matches a sheet that prints "F_R".
_NORMALIZED_ALIASES: list[tuple[str, list[str]]] = [
    (field, [normalize(a) for a in aliases]) for field, aliases in HEADER_ALIASES
]


def map_headers(headers: list[str],
                overrides: dict[str, str] | None = None
                ) -> tuple[list[str | None], list[str]]:
    """Returns (canonical field per column, list of unmapped header strings).

    A field is claimed by at most one column -- if a sheet prints "FINISH" twice
    the second becomes an extra rather than overwriting the first.

    `overrides` maps a raw header string to a canonical field and is applied
    first. It carries resolutions the static alias table cannot know about --
    every firm names columns differently, and no fixed list survives that.
    """
    normalized = [normalize(h) for h in headers]
    # Each heading as printed and without its group band -- see without_group.
    plain = [without_group(t) for t in normalized]
    mapped: list[str | None] = [None] * len(headers)
    claimed: set[str] = set()


    # Three passes, most specific first, because a heading can legitimately
    # match several fields and the tightest match is the right one:
    #
    #   exact     "FINISH" is a finish, and must not be stolen by a prefix rule
    #   prefix    "HARDWARE TYPE" starts with HARDWARE, so it is the hardware
    #             set -- decided before anything gets to notice it ends in TYPE
    #   contains  "DOOR SIZE WIDTH" is a width; nothing tighter claimed it
    #
    # Collapsing prefix and contains into one pass makes "HARDWARE TYPE" a door
    # type, because door_type is tried before hw_set and TYPE is inside it.
    # "leaf" runs last and only on what is still unmapped. A stacked header is
    # read as its group plus its own name -- "SIZE W x H" over "W" arrives here
    # as "SIZE W X H W" -- and no rule above can see the "W", because a
    # one-letter alias is too dangerous to match anywhere inside a heading.
    #
    # At the end of a grouped heading it is not dangerous: that last token IS
    # the column's own name and the group in front of it is context. Restricted
    # to short tokens, because anything longer already matches above. Without
    # this, every width and height on two real schedules came back empty while
    # the values sat in `extra` under "size_w_x_h_w_h".
    for mode in ("exact", "prefix", "contains", "leaf"):
        for field, aliases in _NORMALIZED_ALIASES:
            if field in claimed:
                continue
            for idx, text in enumerate(normalized):
                if mapped[idx] is not None or not text:
                    continue
                bare = plain[idx]
                if field == "door_thickness" and any(
                        _says_word(text, w) for w in _NOT_THE_DOORS):
                    # A wall's or a lite's thickness is not the door's.
                    hit = False
                elif field in _NAMES_NOT_NUMBERS and _NUMBERED.search(text):
                    # "DOOR LOCATION INFORMATION ROOM NO." starts like a
                    # location and holds the room's number. DISD prints the
                    # room name beside it, which is the location -- and which
                    # this column, claiming the field first, sent to extra.
                    hit = False
                elif mode == "exact":
                    hit = (text in aliases or bare in aliases
                           or squeezed(text) in {squeezed(a) for a in aliases}
                           or (field == "door_tag" and _names_the_number(text)))
                elif mode == "prefix":
                    # Two-letter aliases match exactly or not at all: FR meant
                    # fire rating, so "FR. TYPE" -- a frame type -- was being
                    # read as the fire rating on every row.
                    hit = any(
                        len(a) >= _MIN_PREFIX_ALIAS
                        and (t.startswith(a + " ") or a.startswith(t + " "))
                        for a in aliases for t in {text, bare}
                    )
                elif mode == "leaf":
                    leaf = text.rsplit(" ", 1)[-1] if " " in text else ""
                    hit = bool(leaf) and len(leaf) <= _MAX_LEAF_ALIAS \
                        and leaf in aliases
                else:
                    # A whole word anywhere in the heading. Multi-word aliases
                    # always -- "OPENING FIRE RATING" is a fire rating. Single
                    # words only where the word can mean nothing else on a door
                    # schedule; see _SAFE_MID_HEADING.
                    hit = any(
                        len(a) >= _MIN_PREFIX_ALIAS
                        and (" " in a or a in _SAFE_MID_HEADING)
                        and f" {a} " in f" {t} "
                        for a in aliases for t in {text, bare}
                    )
                if hit:
                    mapped[idx] = field
                    claimed.add(field)
                    break

    # A repeated heading is the frame's. Schedules group the door's columns
    # first and the frame's second, printing MATERIAL and FINISH twice and
    # relying on the group heading above to tell them apart. Where that group
    # heading cannot be recovered, the second occurrence is still the frame's --
    # and without this it stayed unmapped, leaving frame_material empty on every
    # row while the value sat in extras.
    for idx, text in enumerate(normalized):
        if mapped[idx] is not None or not text:
            continue
        earlier = next((j for j in range(idx)
                        if normalized[j] == text and mapped[j] in _DOOR_TO_FRAME),
                       None)
        if earlier is None:
            continue
        frame_field = _DOOR_TO_FRAME[mapped[earlier]]
        if frame_field not in claimed:
            mapped[idx] = frame_field
            claimed.add(frame_field)

    # Overrides fill the gaps the alias table left -- they never displace it.
    # Applied first, a suggestion like "FRAME TYPE -> frame_material" claims the
    # field and locks out "FRAME MAT'L", which genuinely matches.
    if overrides:
        by_normalized = {normalize(k): v for k, v in overrides.items()}
        for idx, text in enumerate(normalized):
            if mapped[idx] is not None or not text:
                continue
            field = by_normalized.get(text)
            if field in CANONICAL_FIELDS and field not in claimed:
                mapped[idx] = field
                claimed.add(field)

    unmapped = [headers[i] for i, f in enumerate(mapped) if f is None and headers[i]]
    return mapped, unmapped


# A heading that names several columns at once, as dimensions do: "W x H x T"
# printed once across the three columns that hold them.
_DIMENSION_LIST = re.compile(r"^(.*?)\s*\b([A-Z]{1,6}(?:\s+[X×]\s+[A-Z]{1,6})+)\s*$",
                             re.I)
_DIMENSION_WORDS = {"W": "WIDTH", "H": "HEIGHT", "T": "THICKNESS",
                    "THK": "THICKNESS", "WD": "WIDTH", "HT": "HEIGHT"}


def split_shared_headings(headers: list[str]) -> list[str]:
    """Give each column its own part of a heading printed across several.

    One sheet heads its size columns NOMINAL DOOR SIZE with "W x H x T" set
    once beneath, spanning all three. Every one of the three columns was then
    called "NOMINAL DOOR SIZE W x H x T", none mapped to a width or a height,
    and since the three were named alike they shared one key in `extra` --
    only the thickness survived, and every door in the set had no size.

    The heading says how it divides: as many parts joined by "x" as there are
    neighbouring columns carrying it. Where those counts agree, column k takes
    part k. Where they do not, the heading is left alone -- it is not ours to
    guess which part went missing.
    """
    out = list(headers)
    i = 0
    while i < len(out):
        j = i
        while j + 1 < len(out) and out[j + 1] == out[i]:
            j += 1
        count = j - i + 1
        match = _DIMENSION_LIST.match(re.sub(r"\s+", " ", out[i].strip())) \
            if count > 1 and out[i].strip() else None
        if match:
            parts = re.split(r"\s+[X×]\s+", match.group(2), flags=re.I)
            if len(parts) == count:
                prefix = match.group(1).strip()
                for k, part in enumerate(parts):
                    word = _DIMENSION_WORDS.get(part.upper(), part.upper())
                    out[i + k] = f"{prefix} {word}".strip()
        i = j + 1
    return out


def _says_word(text: str, word: str) -> bool:
    return f" {word} " in f" {text} "


def extra_key(header: str, index: int) -> str:
    """Stable snake_case key for a column that did not map. Never dropped."""
    key = re.sub(r"[^a-z0-9]+", "_", header.lower()).strip("_")
    return key or f"column_{index + 1}"


def infer_tag_column(mapped: list[str | None], columns: list[list[str]],
                     headers: list[str] | None = None) -> list[str | None]:
    """Claim a door_tag column from the data when no heading gave us one.

    The tag is the row's identity and the key every other source joins on, so
    losing it costs more than any other field. Headings alone are not enough: a
    model transcribing "DR. NO." as "DR. TYP" mapped a column of 1, 2, 3 to
    door_type and left the schedule with no tags at all.

    A tag column is short, near enough unique, and populated on most rows.
    """
    if "door_tag" in mapped:
        return mapped

    # A door *type* schedule genuinely uses its TYPE column as the row's
    # identity, so door_type is only reclaimed when a second, still-unplaced
    # column is plainly the type -- the DR. TYP. / DR. TYPE pair that a
    # misread heading creates.
    names = headers or []
    spare_type = any(
        "TYPE" in normalize(names[i])
        for i in range(min(len(names), len(mapped)))
        if mapped[i] is None
    )

    best: tuple[float, int] | None = None
    for index, values in enumerate(columns):
        if index >= len(mapped):
            continue
        if mapped[index] is not None and not (
            mapped[index] == "door_type" and spare_type
        ):
            continue
        filled = [v.strip() for v in values if v and v.strip()]
        if len(filled) < _MIN_TAG_ROWS or len(filled) < len(values) * 0.6:
            continue
        if not all(_tag_length_ok(v) for v in filled):
            continue
        uniqueness = len(set(filled)) / len(filled)
        if uniqueness < _MIN_TAG_UNIQUENESS:
            continue
        # Leftmost wins on a tie: schedules put the tag first.
        score = (uniqueness, -index)
        if best is None or score > best:
            best = score
            chosen = index

    if best is None:
        return mapped
    updated = list(mapped)
    updated[chosen] = "door_tag"
    return updated


# Fields every door has: a door schedule states each door's width and height.
# The word that names each, wherever it stands in a stacked heading.
_EVERY_DOOR = {"door_width": "WIDTH", "door_height": "HEIGHT"}
# Fields that name something -- a hardware set, a door type, a room. A
# checkmark names nothing: one sheet's ROOM SIGN column, ticked where a door
# gets a sign, was taken for the room by its first word and gave eleven doors
# the room "✔".
_IDENTIFIERS = ("hw_set", "door_type", "from_space", "to_space")
# A heading that speaks of a room or space, and one that gives its number.
_ROOM_WORD = re.compile(r"\b(?:ROOM|SPACE)\b")
# A cell that names something: a word of at least this many letters.
_A_NAME = re.compile(r"[A-Z]{3}", re.I)


def _names_rooms(header: str, values: list[str], rows: int) -> bool:
    """Does this column hold the names of rooms?

    Headed with ROOM or SPACE -- not the room's number, see _NUMBERED -- and
    filled, for most doors, with a name.
    """
    text = normalize(header)
    if not _ROOM_WORD.search(text) or _NUMBERED.search(text):
        return False
    if not values or len(values) * 2 < rows:
        return False
    return sum(1 for v in values if _A_NAME.search(v)) * 2 > len(values)
# Two sizes in one cell, width first: 965W x 2135H, 3'-0" x 7'-0".
_SIZE_PAIR = re.compile(r"^\s*(\d[^xX×]*?)\s*[xX×]\s*(\d.*?)\s*$")


def _filled(values: list[str]) -> list[str]:
    return [v.strip() for v in values if v and v.strip()]


def settle_with_values(mapped: list[str | None], headers: list[str],
                       columns: list[list[str]]) -> tuple[list[str | None], int | None]:
    """Check what the headings decided against what the columns hold.

    Returns the corrected fields and the column, if any, holding each door's
    width and height together.

    Headings alone mislead on a schedule whose headings are stacked three
    deep. One set prints FRAME DATA / LITES / SIDELITE / WIDTH and FRAME DATA /
    LITES / TRANSOM / HEIGHT before the door panel's own WIDTH, and the first
    heading carrying the word took the field: every door's width came back as
    the one sidelite's 495, and its height as a transom's. The values settle
    it, by what a door schedule is:

    - every door has a width and a height, so a column filled for one door in
      seventy-nine belongs to a part of some doors -- the sidelite, the
      transom -- and the door's own is the one filled for most of them;
    - a hardware set or a door type names something, and a column of the same
      checkmark on every filled row names nothing;
    - a cell holding two sizes joined by an x -- 965W x 2135H -- states the
      door's width and height together, and is read for whichever of them no
      column of its own supplied.
    """
    rows = max((len(c) for c in columns), default=0)
    out = list(mapped)

    def filled(i: int) -> list[str]:
        return _filled(columns[i]) if i < len(columns) else []

    for i, field in enumerate(out):
        if field in _IDENTIFIERS:
            values = filled(i)
            if values and all(len(v) <= 1 and not v.isalnum() for v in values):
                out[i] = None

    # The rooms a door joins, where no heading rule gave them to a column.
    # ASSOCIATED ROOM and CONNECTED ROOM name the two sides of each door, but
    # only end in ROOM, and a word that far into a heading is not trusted on
    # its own -- so the rooms sat in extra while the ticks of ROOM SIGN stood
    # in for them. A column headed for rooms and filled with names is the
    # door's room; the next one beside it, the room on its other side.
    if "from_space" not in out:
        width = min(len(headers), len(out))
        rooms = [i for i in range(width)
                 if out[i] is None and _names_rooms(headers[i], filled(i), rows)]
        for i, field in zip(rooms, ("from_space", "to_space")):
            if field not in out:
                out[i] = field

    for field, word in _EVERY_DOOR.items():
        current = out.index(field) if field in out else None
        if current is not None and len(filled(current)) * 2 >= rows:
            continue
        candidates = [
            i for i in range(min(len(headers), len(out)))
            if (out[i] is None or i == current)
            and f" {word} " in f" {normalize(headers[i])} "
            and len(filled(i)) * 2 >= rows
        ]
        if current is not None:
            out[current] = None
        if candidates:
            out[max(candidates, key=lambda i: len(filled(i)))] = field

    size_col = None
    if "door_width" not in out or "door_height" not in out:
        for i in range(min(len(columns), len(out))):
            if out[i] is not None:
                continue
            values = filled(i)
            pairs = sum(1 for v in values if _SIZE_PAIR.match(v))
            if values and len(values) * 2 >= rows and pairs * 2 > len(values):
                size_col = i
                break
    return out, size_col


def size_pair(text: str) -> tuple[str, str] | None:
    """The width and height in a cell holding both, as written."""
    found = _SIZE_PAIR.match(text or "")
    return (found.group(1), _size_third(found.group(2))[0]) if found else None


def size_thickness(text: str) -> str:
    """The thickness a size cell writes after its width and height, or "".

    One cell can carry all three -- 3'-6"X7'-0"X1 3/4", 3'-2" x 7'-0" x
    1 3/4" -- and reading it as a pair took everything after the first "x" as
    the height, so every door on one sheet was 7'-0"X1 3/4" high and had no
    thickness at all.
    """
    found = _SIZE_PAIR.match(text or "")
    return _size_third(found.group(2))[1] if found else ""


# What follows the width: the height, then perhaps "x" and the thickness.
_SIZE_REST = re.compile(r"^(.*?\S)\s*[xX×]\s*(\d.*?)\s*$")


def _size_third(rest: str) -> tuple[str, str]:
    found = _SIZE_REST.match(rest)
    return (found.group(1), found.group(2)) if found else (rest, "")


def unmapped_headers(headers: list[str], mapped: list[str | None]) -> list[str]:
    return [headers[i] for i, field in enumerate(mapped)
            if field is None and i < len(headers) and headers[i]]


def tag_column_index(mapped: list[str | None]) -> int:
    """Which column holds the door tag. Falls back to the first column."""
    for idx, field in enumerate(mapped):
        if field == "door_tag":
            return idx
    return 0
