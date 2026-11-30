"""Small pictures of whole pages, for the viewer's Thumbnails panel.

`/preview` renders a sheet at full size from the full set, pulled from R2 on
every call: 2-11 s and a large PNG per page. A panel showing every page of a
100-page set cannot be built from that. These are rendered once per set and
kept, so showing them costs a small read from storage instead.

Nothing is drawn on them. A thumbnail shows which sheet is which, and boxes
on a 200-pixel picture of a 36-inch sheet would be red specks.
"""

from __future__ import annotations

import io
from typing import Iterator

import fitz
from PIL import Image

from app.core.pdf_doc import PdfDoc

MEDIA_TYPE = "image/webp"
EXTENSION = "webp"
# Line drawings survive WebP well; past this the files grow and nobody can tell.
_QUALITY = 70


def render_page(doc: PdfDoc, page_index: int, px: int) -> bytes:
    """One page as WebP, `px` on its long side.

    Scaled from the page as displayed, so a sheet with /Rotate comes out the
    way it reads -- the same orientation `/preview` gives.
    """
    page = doc.doc[page_index]
    rect = page.rect
    scale = px / max(rect.width, rect.height, 1.0)
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    out = io.BytesIO()
    image.save(out, format="WEBP", quality=_QUALITY, method=4)
    return out.getvalue()


def render_pages(doc: PdfDoc, px: int,
                 skip: set[int] | None = None) -> Iterator[tuple[int, bytes | None]]:
    """(1-based page, WebP) for every page not in `skip`, in order.

    A page that fails to render yields None rather than ending the set: one
    damaged sheet must not cost the panel the other ninety-nine.
    """
    for index in range(doc.page_count):
        page = index + 1
        if skip and page in skip:
            continue
        try:
            yield page, render_page(doc, index, px)
        except Exception:  # noqa: BLE001 - one bad page, not the whole set
            yield page, None
