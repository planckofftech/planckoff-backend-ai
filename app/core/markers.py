"""One marker size per sheet, so every door on a plan is outlined the same.

A detection's box is what was found, and its size says how: a measured swing
is the arc's extent, a pair of doors twice that, a slider the length of its
panel line, a door known only by its number a square round the number, a
hand-placed box whatever was drawn. True, and used -- matching, moving and the
area checks all read it -- but drawn as-is it puts a thin sliver beside a big
square on the same plan.

So each detection also gets a `marker`: a box of one size for its whole sheet,
centred where its own box is. The stored box is not touched.

The size is the sheet's typical door: the median of its measured swings. A
quarter swing is as tall as it is wide on paper, so its width in page
fractions and its height in page fractions together make a square on paper
whatever the page's proportions -- no page size needed. Where a sheet has no
measured swing, its other read boxes are used, then the set's swings, then
every box in the set.
"""

from __future__ import annotations

from statistics import median

Size = tuple[float, float]  # (width, height) in page fractions


def _box(row: dict) -> tuple[float, float, float, float] | None:
    try:
        x0, y0, x1, y1 = (float(row[k]) for k in ("x0", "y0", "x1", "y1"))
    except (KeyError, TypeError, ValueError):
        return None
    if x1 < x0 or y1 < y0:
        return None
    return x0, y0, x1, y1


def _typical(rows: list[dict]) -> Size | None:
    # A flat box -- a slider's panel is one line -- still has a centre to put
    # a marker on, but no size worth averaging.
    boxes = [b for b in (_box(r) for r in rows)
             if b and b[2] > b[0] and b[3] > b[1]]
    if not boxes:
        return None
    return (round(median(b[2] - b[0] for b in boxes), 6),
            round(median(b[3] - b[1] for b in boxes), 6))


def _swung(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("radius")]


def _read(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("source") != "manual"]


def sheet_of(row: dict):
    """Which sheet a detection belongs to. A hand-placed box on a page that is
    not a listed sheet has no sheet id, so its page stands in."""
    return row.get("sheet_id") or ("page", row.get("page"))


def sizes(detections: list[dict]) -> dict[object, Size]:
    """The marker size of every sheet that has a detection, keyed by
    `sheet_of`."""
    by_sheet: dict[object, list[dict]] = {}
    for row in detections:
        by_sheet.setdefault(sheet_of(row), []).append(row)
    whole = _typical(_swung(detections)) or _typical(detections)
    out: dict[object, Size] = {}
    for sheet, rows in by_sheet.items():
        size = _typical(_swung(rows)) or _typical(_read(rows)) or whole
        if size:
            out[sheet] = size
    return out


def add(detections: list[dict], sheets: list[dict] | None = None) -> list[dict]:
    """Give every detection a `marker` {x0, y0, x1, y1}, and every sheet its
    `marker_size` {width, height}, in place. Returns the detections.

    `marker_size` is there for a box placed or moved after the document was
    loaded: centre that size on it and it matches the rest.
    """
    found = sizes(detections)
    # A sheet with nothing on it yet still gets a size, for its first box.
    whole = _typical(_swung(detections)) or _typical(detections)
    for row in detections:
        box = _box(row)
        size = found.get(sheet_of(row))
        if box is None or size is None:
            row["marker"] = None
            continue
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        w, h = size
        row["marker"] = {"x0": round(cx - w / 2, 6), "y0": round(cy - h / 2, 6),
                         "x1": round(cx + w / 2, 6), "y1": round(cy + h / 2, 6)}
    for sheet in sheets or []:
        size = found.get(sheet.get("id")) or whole
        sheet["marker_size"] = ({"width": size[0], "height": size[1]}
                                if size else None)
    return detections
