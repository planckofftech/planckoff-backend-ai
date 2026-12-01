"""Whole pages at viewing size, for the plan viewer.

    GET /documents/{id}/page?page=N        one page, as WebP
    GET /documents/{id}/pages?pages=1-20   signed links to many pages at once

The page `/preview?whole=true&draw=false` renders, rendered once per set and
kept in R2 beside the PDF (app/core/full_pages.py), so opening a page is an
image download instead of a pull of the whole set and a render.

Made in the same background pass as the thumbnails, after them: after a set is
read and after new drawings are attached; otherwise on the first request for a
set that has none, answered 202 until the page is there. A caller that gets
anything but 200 can still use `/preview`, which is unchanged.

Every page's size is known before any page is drawn and is in both answers --
pixels and points -- because a signed link carries no headers to read an
X-Clip from. The clip is always the whole page (0,0,1,1): the overlay's page
fractions map straight onto the image.

Storage and markers are app/api/thumbnails.py's, under
`{project}/{sha256}.pages/{px}/`, plus `sizes.json`.
"""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status

from app.api import thumbnails as thumbs
from app.api.deps import require_api_key
from app.config import get_settings
from app.core import full_pages as full
from app.db import files

router = APIRouter(prefix="/api/v1", tags=["pages"])

_NOT_MADE = ("Full-size pages are not being made on this server; use "
             "/door-schedule/preview for this page.")
_WHOLE_CLIP = "0.000000,0.000000,1.000000,1.000000"
_SIZE_HEADERS = "X-Page-Width, X-Page-Height, X-Page-Points, X-Clip"

# sizes.json, by folder. Content-addressed and written before any page, so
# once read it never changes.
_SIZES: dict[str, dict] = {}
_SIZES_KEPT = 256


def _sizes(where: str) -> dict:
    if where in _SIZES:
        return _SIZES[where]
    raw = files.get_bytes(f"{where}sizes.json")
    if not raw:
        return {}
    try:
        found = json.loads(raw)
    except ValueError:
        return {}
    if len(_SIZES) >= _SIZES_KEPT:
        _SIZES.clear()
    _SIZES[where] = found
    return found


def _etag(drawings_key: str, page: int) -> str:
    # `p` keeps it apart from a thumbnail's ETag for the same page.
    return f'"p{thumbs.version(drawings_key, full.PX)}-{page}"'


def _size_headers(size: dict | None) -> dict[str, str]:
    headers = {"X-Clip": _WHOLE_CLIP,
               "Access-Control-Expose-Headers": f"ETag, {_SIZE_HEADERS}"}
    if size:
        headers["X-Page-Width"] = str(size["width"])
        headers["X-Page-Height"] = str(size["height"])
        headers["X-Page-Points"] = f"{size['width_pt']},{size['height_pt']}"
    return headers


@router.get(
    "/documents/{document_id}/page",
    response_class=Response,
    responses={200: {"content": {full.MEDIA_TYPE: {}}},
               202: {"description": "Not made yet; try again after Retry-After"},
               304: {"description": "Unchanged since the ETag sent"},
               404: {"description": "No such document or page, or not made here"},
               409: {"description": "The set's file was not kept"}},
)
async def page_image(
    document_id: str,
    page: int = Query(..., ge=1, description="Page, counted from 1 -- the "
                      "numbering /preview and the sheets use."),
    v: str | None = Query(None, description="Ignored. Put the batch answer's "
                          "`version` here so a browser cache can tell new "
                          "drawings from old."),
    if_none_match: str | None = Header(None),
    _key: str = Depends(require_api_key),
) -> Response:
    """One whole page, clean, at `/preview?whole=true` resolution.

    Its size is in `X-Page-Width` / `X-Page-Height` (pixels) and
    `X-Page-Points` (width,height in points); `X-Clip` is always the whole
    page. 202 while it is still being made: use `/preview` meanwhile.
    """
    key = await asyncio.to_thread(thumbs._drawings_key, document_id)
    where = thumbs.pages_folder(key, full.PX)
    sizes = await asyncio.to_thread(_sizes, where)
    etag = _etag(key, page)
    headers = {"ETag": etag,
               "Cache-Control": f"private, max-age={thumbs._BROWSER_CACHE_S}",
               **_size_headers(sizes.get(str(page)))}
    # The key is the content hash, so a matching ETag is still right.
    if if_none_match and etag in [t.strip() for t in if_none_match.split(",")]:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)

    image = await asyncio.to_thread(files.get_bytes, thumbs.full_page_key(key, page))
    if image is not None:
        return Response(content=image, media_type=full.MEDIA_TYPE, headers=headers)

    done, _pages, making = await asyncio.to_thread(thumbs._state_at, where)
    if done:
        count = done.get("pages") or 0
        if page > count:
            raise HTTPException(status_code=404, detail=f"The set has {count} "
                                f"pages; there is no page {page}.")
        raise HTTPException(status_code=404,
                            detail=f"Page {page} could not be made into an image.")
    if sizes and page > len(sizes):
        raise HTTPException(status_code=404, detail=f"The set has {len(sizes)} "
                            f"pages; there is no page {page}.")
    if not get_settings().page_images:
        raise HTTPException(status_code=404, detail=_NOT_MADE)
    if not making:
        thumbs.start(key)
    return thumbs._not_ready({"document_id": document_id, "page": page,
                              "status": "making"})


@router.get("/documents/{document_id}/pages")
async def page_images(
    document_id: str,
    pages: str | None = Query(None, description="Which pages: 1-20, 7, or "
                              "1-5,9. Every page when left out."),
    _key: str = Depends(require_api_key),
):
    """Signed links to many whole pages in one call, each with its size.

    The links go straight to storage: no request to this service and no API
    key per image. They expire after `expires_in` seconds; ask again for
    fresh ones. Each entry has `width`/`height` in pixels and
    `width_pt`/`height_pt` in points; the clip is always the whole page.

    200 when every page asked for is listed. 202 while the set is still being
    made: `pages` has those done so far, `pending` the rest when the page
    count is known. Ask again after `Retry-After` seconds, and use `/preview`
    for a pending page meanwhile.
    """
    wanted = thumbs._parse_pages(pages)
    key = await asyncio.to_thread(thumbs._drawings_key, document_id)
    where = thumbs.pages_folder(key, full.PX)
    done, have, making = await asyncio.to_thread(thumbs._state_at, where)
    sizes = await asyncio.to_thread(_sizes, where)

    count = done.get("pages") if done else (len(sizes) or None)
    if wanted is None:
        wanted = list(range(1, count + 1)) if count else sorted(have)
    ready = [p for p in wanted if p in have]

    def entry(p: int) -> dict:
        out = {"page": p,
               "url": files.read_url(thumbs.full_page_key(key, p),
                                     thumbs._LINK_TTL_S)}
        size = sizes.get(str(p))
        if size:
            out.update(size)
        return out

    body = {
        "document_id": document_id,
        "status": "ready" if done else "making",
        "page_count": count,
        "px": full.PX,
        "format": full.EXTENSION,
        "version": thumbs.version(key, full.PX),
        "expires_in": thumbs._LINK_TTL_S,
        "clip": [0.0, 0.0, 1.0, 1.0],
        "pages": [entry(p) for p in ready],
    }
    if done:
        body["missing"] = [p for p in wanted if p not in have]
        return body
    missing = [p for p in wanted if p not in have]
    if not get_settings().page_images:
        # Nothing will make the rest; say so rather than have the viewer
        # poll forever.
        body["status"] = "off"
        body["missing"] = missing
        return body
    if count is None and pages is None:
        body["pending"] = None
    elif count is None:
        body["pending"] = missing
    else:
        # The page count is known from sizes.json: a page past it will never
        # come, so it is not worth waiting for.
        body["pending"] = [p for p in missing if p <= count]
        body["missing"] = [p for p in missing if p > count]
    if not making:
        thumbs.start(key)
    return thumbs._not_ready(body)
