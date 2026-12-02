"""Page thumbnails for the viewer's Thumbnails panel.

    GET /documents/{id}/thumbnail?page=N        one page, as WebP
    GET /documents/{id}/thumbnails?pages=1-20   links to many pages at once

Every page of a set is rendered once, about 200 px on its long side, and kept
in R2 beside the PDF. Serving one is a small read from storage; the set itself
is pulled once per document, not once per page.

When they are made:
  - after a set is read (both upload routes), and after new drawings are
    attached to a document -- in the background, after the answer;
  - otherwise on the first request for a document that has none, which is
    how sets uploaded before this existed get theirs. That request, and any
    until the pages exist, is answered 202.

Pages are stored as they are rendered, so the first ones show up before the
last is done.

Where they live, next to `{project}/{sha256}.pdf`:

    {project}/{sha256}.thumbs/{px}/{page}.webp
    {project}/{sha256}.thumbs/{px}/done.json   written last: the set is complete
    {project}/{sha256}.thumbs/{px}/making      someone is rendering it now

The key is the drawings' content hash, so a page's thumbnail never changes
under its key: new drawings are a new key. The size is in the key too, so
changing THUMBNAIL_PX makes a new set rather than serving the old size.

The same pass, after the thumbnails, makes every page at viewing size for the
plan viewer, under `{project}/{sha256}.pages/{px}/` with the same markers plus
`sizes.json`. Served by app/api/full_pages.py; see app/core/full_pages.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import multiprocessing
import os
import re
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from fastapi.responses import JSONResponse

from app.api.deps import require_api_key
from app.config import get_settings
from app.core import full_pages as full
from app.core import thumbnails as render
from app.db import files, store

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["thumbnails"])

# Seconds a browser may reuse a thumbnail before checking its ETag again.
# Not "forever": the URL names the document, and a document can be given new
# drawings. Pass `v` (from the batch answer) to bust it at once when that
# happens.
_BROWSER_CACHE_S = 3600
# On the stored object, read straight from R2 through a signed link. Its key
# is content-addressed, so it really never changes.
_OBJECT_CACHE = "public, max-age=31536000, immutable"
# How long a signed link from the batch answer works.
_LINK_TTL_S = 3600
# What a caller waiting on a 202 should leave between tries.
_RETRY_AFTER_S = 10
# A `making` marker older than this is a render that died (a redeploy, an
# instance stopped), and the set is started again.
_STALE_MAKING = timedelta(minutes=15)
# A batch request may name at most this many pages.
_MAX_BATCH = 2000

_NO_FILE = ("That set was uploaded straight to the API and its file was not "
            "kept, so there is nothing to make thumbnails from.")

# Sets being rendered by this process, so two requests do not start it twice.
_MAKING: set[str] = set()
_TASKS: set[asyncio.Task] = set()
# One set at a time per instance. Rendering is CPU work on the same instance
# that answers requests; a second set at once would only slow both.
_gate: asyncio.Semaphore | None = None


def _lock() -> asyncio.Semaphore:
    global _gate
    if _gate is None:
        _gate = asyncio.Semaphore(1)
    return _gate


# --- keys -----------------------------------------------------------------

def folder(drawings_key: str, px: int | None = None) -> str:
    """Where one set's thumbnails of one size live (ends with '/'). Without
    `px`, the folder holding every size -- what a delete removes."""
    base = drawings_key[:-4] if drawings_key.lower().endswith(".pdf") else drawings_key
    root = f"{base}.thumbs/"
    return root if px is None else f"{root}{px}/"


def page_key(drawings_key: str, px: int, page: int) -> str:
    return f"{folder(drawings_key, px)}{page}.{render.EXTENSION}"


def version(drawings_key: str, px: int) -> str:
    """Short and stable for one set of drawings at one size."""
    return hashlib.sha1(f"{drawings_key}|{px}".encode()).hexdigest()[:12]


def _etag(drawings_key: str, px: int, page: int) -> str:
    return f'"{version(drawings_key, px)}-{page}"'


# --- making them ----------------------------------------------------------

def pages_folder(drawings_key: str, px: int | None = None) -> str:
    """Where one set's full-size pages live (app/core/full_pages.py), beside
    its thumbnails: `{project}/{sha256}.pages/{px}/`. Without `px`, every
    size -- what a delete removes."""
    base = drawings_key[:-4] if drawings_key.lower().endswith(".pdf") else drawings_key
    root = f"{base}.pages/"
    return root if px is None else f"{root}{px}/"


def full_page_key(drawings_key: str, page: int) -> str:
    return f"{pages_folder(drawings_key, full.PX)}{page}.{full.EXTENSION}"


def _state(drawings_key: str, px: int) -> tuple[dict, set[int], bool]:
    """(done.json or {}, pages stored, someone is rendering now)."""
    return _state_at(folder(drawings_key, px))


def _state_at(where: str) -> tuple[dict, set[int], bool]:
    """`_state` for any stored set of page images, by its folder."""
    listed = files.list_keys(where)
    pages: set[int] = set()
    for key in listed:
        name = key[len(where):]
        stem, _, ext = name.partition(".")
        if ext == render.EXTENSION and stem.isdigit():
            pages.add(int(stem))
    done: dict = {}
    if f"{where}done.json" in listed:
        raw = files.get_bytes(f"{where}done.json")
        if raw:
            try:
                done = json.loads(raw)
            except ValueError:
                done = {}
    making = False
    written = listed.get(f"{where}making")
    if written is not None:
        if isinstance(written, datetime):
            when = written if written.tzinfo else written.replace(tzinfo=timezone.utc)
            making = datetime.now(timezone.utc) - when < _STALE_MAKING
        else:
            making = True
    return done, pages, making


@dataclass(frozen=True)
class _Set:
    """One kind of stored page image for one set of drawings."""
    name: str
    where: str
    key: Callable[[int], str]
    pages: Callable[..., Iterator[tuple[int, bytes | None]]]
    media_type: str
    # Run once, before the first page: what every page needs to know first.
    prepare: Callable[..., None] | None = None


def _thumbnail_set(drawings_key: str, px: int) -> _Set:
    return _Set(name="thumbnails", where=folder(drawings_key, px),
                key=lambda page: page_key(drawings_key, px, page),
                pages=lambda doc, skip: render.render_pages(doc, px, skip=skip),
                media_type=render.MEDIA_TYPE)


def _full_page_set(drawings_key: str) -> _Set:
    where = pages_folder(drawings_key, full.PX)

    def prepare(doc) -> None:
        # Every page's size, before any page: the viewer needs it to lay its
        # overlay over a page it loads from a signed link, which carries no
        # headers. Cheap -- no page is drawn to work it out.
        files.put_bytes(f"{where}sizes.json",
                        json.dumps(full.sizes(doc)).encode(), "application/json",
                        cache_control=_OBJECT_CACHE)

    return _Set(name="pages", where=where,
                key=lambda page: full_page_key(drawings_key, page),
                pages=lambda doc, skip: full.render_pages(doc, skip=skip),
                media_type=full.MEDIA_TYPE, prepare=prepare)


def _make(drawings_key: str, px: int) -> None:
    """Make a set's thumbnails only. See `_make_sets`."""
    _make_sets(drawings_key, [_thumbnail_set(drawings_key, px)])


def _make_sets(drawings_key: str, wanted: list[_Set]) -> None:
    """Render every page not already stored, store each as it is made, then
    mark the set done -- for each kind in `wanted`, in order, from one pull of
    the drawings. Synchronous: runs on a worker thread.

    Thumbnails come first: they are cheap, and the panel wants every page.
    Full pages follow, page by page, so the first are served long before the
    last is drawn.
    """
    from app.core.pdf_doc import PdfDoc

    todo: list[tuple[_Set, set[int]]] = []
    for kind in wanted:
        done, have, making = _state_at(kind.where)
        if not done and not making:
            todo.append((kind, have))
    if not todo:
        return
    for kind, _have in todo:
        files.put_bytes(f"{kind.where}making", b"", "text/plain")
    path = None
    try:
        path = files.fetch(drawings_key)
        with PdfDoc(path) as doc:
            count = doc.page_count
            for kind, have in todo:
                if kind.prepare is not None:
                    kind.prepare(doc)
                failed: list[int] = []
                for page, image in kind.pages(doc, have):
                    if image is None:
                        failed.append(page)
                        continue
                    files.put_bytes(kind.key(page), image, kind.media_type,
                                    cache_control=_OBJECT_CACHE)
                files.put_bytes(f"{kind.where}done.json",
                                json.dumps({"pages": count, "failed": failed}).encode(),
                                "application/json")
                files.remove(f"{kind.where}making")
                log.info("%s: %s done, %d pages (%d failed)",
                         kind.name, drawings_key, count, len(failed))
    finally:
        if path is not None:
            files.discard(path)
        for kind, _have in todo:
            files.remove(f"{kind.where}making")


def _sets_for(drawings_key: str, px: int) -> list[_Set]:
    out = [_thumbnail_set(drawings_key, px)]
    if get_settings().page_images:
        out.append(_full_page_set(drawings_key))
    return out


# --- where the pass runs ----------------------------------------------------
#
# In a child process, at low priority. On a worker thread it took the server
# down with it: PyMuPDF holds the GIL while it draws, so a thread rendering
# pages left the event loop about a fifth of its time, frozen up to 1.6 s at
# once (measured on the Fernie set, whose pages take 72 s as thumbnails and
# five minutes at full size). Every /preview a person clicked queued behind
# it. A process has its own GIL, and `nice` tells the OS that requests come
# first when there is one CPU to share.
#
# Off in the test suite (tests/conftest.py): a child process cannot see the
# storage the tests fake in this one, and .env holds real credentials.
IN_CHILD = True
# How much lower the child runs than the server (POSIX `nice`; ignored on
# Windows, where the process still keeps the GIL off the server).
_CHILD_NICE = 10
_pool: ProcessPoolExecutor | None = None


def _child_start() -> None:
    """Runs once in the child, before its first pass."""
    if hasattr(os, "nice"):
        try:
            os.nice(_CHILD_NICE)
        except OSError:
            pass
    logging.basicConfig(
        level=get_settings().log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s")


def _pass(drawings_key: str, px: int) -> None:
    """One set's whole pass. Top-level and given only text and a number, so
    it can be sent to the child."""
    _make_sets(drawings_key, _sets_for(drawings_key, px))


def _executor() -> ProcessPoolExecutor:
    """One child, kept between passes so its imports are paid once.

    Spawned rather than forked: the server has threads (the event loop's
    pool, boto3's), and a fork copies their locks mid-use.
    """
    global _pool
    if _pool is None:
        _pool = ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("spawn"),
            initializer=_child_start)
    return _pool


async def _run_pass(drawings_key: str, px: int) -> None:
    global _pool
    if not IN_CHILD:
        await asyncio.to_thread(_pass, drawings_key, px)
        return
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(_executor(), _pass, drawings_key, px)
    except BrokenProcessPool:
        # The child died -- most likely out of memory on a huge sheet. A new
        # one is made for the next pass; this set is tried again on the next
        # request, its stale `making` marker aside after _STALE_MAKING.
        _pool = None
        raise


def start(drawings_key: str, px: int | None = None) -> bool:
    """Make a set's thumbnails, and its full-size pages, in the background.
    False if already underway in this process. Never raises: neither is ever
    worth a failed request."""
    px = px or get_settings().thumbnail_px
    token = folder(drawings_key, px)
    if token in _MAKING:
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    _MAKING.add(token)

    async def run() -> None:
        try:
            async with _lock():
                await _run_pass(drawings_key, px)
        except Exception as exc:  # noqa: BLE001 - tried again on next request
            log.warning("thumbnails: %s failed: %s", drawings_key, exc)
        finally:
            _MAKING.discard(token)

    task = loop.create_task(run())
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return True


# Off in the test suite (tests/conftest.py): the routes that start a set are
# exercised there with storage half faked, and .env holds real credentials.
AUTO = True


def after_new_drawings(drawings_key: str) -> None:
    """A document was just given new drawings. Never raises."""
    if AUTO and files.available():
        start(drawings_key)


def after_upload(document_id: str) -> None:
    """A set was just read and stored. Never raises."""
    if not AUTO:
        return
    try:
        if not files.available():
            return
        found = store.stored_pdf(document_id)
        key = store.drawings_uri(found) if found else None
        if key:
            start(key)
    except Exception as exc:  # noqa: BLE001 - the read itself succeeded
        log.warning("thumbnails: could not start for %s: %s", document_id, exc)


def forget(drawings_key: str | None) -> None:
    """Delete every size of a set's thumbnails and full pages. Never raises."""
    if drawings_key:
        files.remove_prefix(folder(drawings_key))
        files.remove_prefix(pages_folder(drawings_key))


# --- serving them -----------------------------------------------------------

def _drawings_key(document_id: str) -> str:
    from app.db.client import NoDatabase

    try:
        found = store.stored_pdf(document_id)
    except NoDatabase as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=f"No database configured: {exc}") from exc
    if not found:
        raise HTTPException(status_code=404, detail="No such document.")
    key = store.drawings_uri(found)
    if not key:
        raise HTTPException(status_code=409, detail=_NO_FILE)
    if not files.available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="No file store configured.")
    return key


def _not_ready(body: dict) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=body,
                        headers={"Retry-After": str(_RETRY_AFTER_S)})


def _begin_if_idle(key: str, px: int, done: dict, making: bool) -> None:
    if not done and not making:
        start(key, px)


@router.get(
    "/documents/{document_id}/thumbnail",
    response_class=Response,
    responses={200: {"content": {render.MEDIA_TYPE: {}}},
               202: {"description": "Not made yet; try again after Retry-After"},
               304: {"description": "Unchanged since the ETag sent"},
               404: {"description": "No such document, or no such page"},
               409: {"description": "The set's file was not kept"}},
)
async def thumbnail(
    document_id: str,
    page: int = Query(..., ge=1, description="Page, counted from 1 -- the "
                      "numbering /preview and the sheets use."),
    v: str | None = Query(None, description="Ignored. Put the batch answer's "
                          "`version` here so a browser cache can tell new "
                          "drawings from old."),
    if_none_match: str | None = Header(None),
    _key: str = Depends(require_api_key),
) -> Response:
    """A small picture of one whole page, about 200 px on its long side.

    202 while the set's thumbnails are still being made: show the sheet's
    number and title instead and ask again after `Retry-After` seconds.
    """
    key = await asyncio.to_thread(_drawings_key, document_id)
    px = get_settings().thumbnail_px
    etag = _etag(key, px, page)
    headers = {"ETag": etag,
               "Cache-Control": f"private, max-age={_BROWSER_CACHE_S}"}
    # The key is the content hash, so an ETag that matches is still right
    # without asking storage.
    if if_none_match and etag in [t.strip() for t in if_none_match.split(",")]:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)

    image = await asyncio.to_thread(files.get_bytes, page_key(key, px, page))
    if image is not None:
        return Response(content=image, media_type=render.MEDIA_TYPE,
                        headers=headers)

    done, _pages, making = await asyncio.to_thread(_state, key, px)
    if done:
        count = done.get("pages") or 0
        if page > count:
            raise HTTPException(status_code=404, detail=f"The set has {count} "
                                f"pages; there is no page {page}.")
        raise HTTPException(status_code=404,
                            detail=f"Page {page} could not be made into a "
                                   "thumbnail.")
    _begin_if_idle(key, px, done, making)
    return _not_ready({"document_id": document_id, "page": page,
                       "status": "making"})


_RANGE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+)\s*)?$")


def _parse_pages(raw: str | None) -> list[int] | None:
    """`"1-20"`, `"3"`, `"1-5,9,12-14"`; None when not given."""
    if raw is None or not raw.strip():
        return None
    pages: set[int] = set()
    for part in raw.split(","):
        if not part.strip():
            continue
        found = _RANGE.match(part)
        if not found:
            raise HTTPException(
                status_code=422,
                detail="pages must look like 1-20, 7, or 1-5,9.")
        low = int(found.group(1))
        high = int(found.group(2) or low)
        if low < 1 or high < low:
            raise HTTPException(
                status_code=422,
                detail="pages are counted from 1, low to high.")
        if high - low + 1 + len(pages) > _MAX_BATCH:
            raise HTTPException(
                status_code=422,
                detail=f"At most {_MAX_BATCH} pages in one request.")
        pages.update(range(low, high + 1))
    return sorted(pages) or None


@router.get("/documents/{document_id}/thumbnails")
async def thumbnails(
    document_id: str,
    pages: str | None = Query(None, description="Which pages: 1-20, 7, or "
                              "1-5,9. Every page when left out."),
    _key: str = Depends(require_api_key),
):
    """Signed links to many thumbnails in one call, for `<img src>`.

    The links go straight to storage, so loading 100 pictures sends no
    request to this service and needs no API key. They expire after
    `expires_in` seconds; ask again for fresh ones.

    200 when every page asked for is listed. 202 while the set is still being
    made: `thumbnails` has the pages done so far, `pending` the rest when the
    page count is known. Ask again after `Retry-After` seconds.
    """
    wanted = _parse_pages(pages)
    key = await asyncio.to_thread(_drawings_key, document_id)
    px = get_settings().thumbnail_px
    done, have, making = await asyncio.to_thread(_state, key, px)

    count = done.get("pages") if done else None
    if wanted is None:
        wanted = list(range(1, count + 1)) if count else sorted(have)
    ready = [p for p in wanted if p in have]

    def link(p: int) -> str:
        return files.read_url(page_key(key, px, p), _LINK_TTL_S)

    body = {
        "document_id": document_id,
        "status": "ready" if done else "making",
        "page_count": count,
        "px": px,
        "format": render.EXTENSION,
        "version": version(key, px),
        "expires_in": _LINK_TTL_S,
        "thumbnails": [{"page": p, "url": link(p)} for p in ready],
    }
    if done:
        body["missing"] = [p for p in wanted if p not in have]
        return body
    if count is None and pages is None:
        body["pending"] = None
    else:
        body["pending"] = [p for p in wanted if p not in have]
    _begin_if_idle(key, px, done, making)
    return _not_ready(body)
