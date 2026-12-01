"""Whole pages at viewing size, rendered once and kept, for the plan viewer.

Opening a page used to cost a `/preview` call: the whole set pulled from R2
and the page rendered, 2-11 s, every time and for every person. These are the
same picture -- the page `/preview?whole=true&draw=false` draws -- rendered
once per set and served from storage.

Clean pages: nothing is drawn on them. The viewer lays its own overlay over
the page, so a stored page is the whole sheet with nothing burned in, and the
overlay's page fractions map straight onto it (its clip is always 0,0,1,1).

The resolution is `/preview`'s rule, shared through `preview.crop_dpi`: at
least 110 dpi, raised so the page is about 2,600 px across, at most 260 dpi.
A 36-inch sheet comes out 3,960 px wide, a letter page 2,210.
"""

from __future__ import annotations

import io
from typing import Iterator

import fitz
from PIL import Image

from app.core.pdf_doc import PdfDoc
from app.core.preview import WHOLE_PAGE_PX, crop_dpi

MEDIA_TYPE = "image/webp"
EXTENSION = "webp"
# What the stored set is named after (its folder). The preview's own target,
# so changing how sharp `/preview` is makes a new set rather than leaving the
# stored pages at the old size.
PX = WHOLE_PAGE_PX
# Measured on four real sets: q75 and q85 cannot be told from the PNG at 3x
# zoom; WebP is about a third of the PNG's bytes. method=2 encodes 2.4x faster
# than method=4 for 2% more bytes, and the encode is most of the cost here.
_QUALITY = 80
_METHOD = 2
# WebP cannot be larger than this on either side.
_WEBP_MAX = 16383


def _zoom(page: fitz.Page) -> float:
    rect = page.rect
    dpi = crop_dpi(rect.width)
    # A sheet so large the preview's dpi would overflow WebP is drawn smaller
    # rather than not at all.
    dpi = min(dpi, int(_WEBP_MAX * 72 / max(rect.width, rect.height, 1.0)))
    return dpi / 72.0


def page_size(doc: PdfDoc, page_index: int) -> dict:
    """The stored image's size in pixels, and the page's in points.

    Worked out without rendering, by the same arithmetic `get_pixmap` uses, so
    every page's size is known before any of them is drawn. Points are the
    page as displayed, after /Rotate -- the same space the overlay's page
    fractions are in.
    """
    page = doc.doc[page_index]
    zoom = _zoom(page)
    box = (page.rect * fitz.Matrix(zoom, zoom)).irect
    return {"width": box.width, "height": box.height,
            "width_pt": round(page.rect.width, 2),
            "height_pt": round(page.rect.height, 2)}


def sizes(doc: PdfDoc) -> dict[str, dict]:
    """`page_size` for every page, keyed by 1-based page as text (JSON)."""
    out: dict[str, dict] = {}
    for index in range(doc.page_count):
        try:
            out[str(index + 1)] = page_size(doc, index)
        except Exception:  # noqa: BLE001 - a damaged page has no size
            continue
    return out


def render_page(doc: PdfDoc, page_index: int) -> bytes:
    """One whole page as WebP, at the size `page_size` reports."""
    page = doc.doc[page_index]
    zoom = _zoom(page)
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    # A 36-inch sheet is ~45 MB of pixels; do not hold two copies while
    # encoding on an instance that is also reading sets.
    del pix
    out = io.BytesIO()
    image.save(out, format="WEBP", quality=_QUALITY, method=_METHOD)
    return out.getvalue()


def render_pages(doc: PdfDoc,
                 skip: set[int] | None = None) -> Iterator[tuple[int, bytes | None]]:
    """(1-based page, WebP) for every page not in `skip`, in order. A page
    that fails yields None: one damaged sheet must not cost the rest."""
    for index in range(doc.page_count):
        page = index + 1
        if skip and page in skip:
            continue
        try:
            yield page, render_page(doc, index)
        except Exception:  # noqa: BLE001 - one bad page, not the whole set
            yield page, None
