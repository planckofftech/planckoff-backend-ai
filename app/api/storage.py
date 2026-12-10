"""Projects, stored documents and corrections.

Everything here writes, or reads what was written. The takeoff itself is done by
`routes.py`; this is the memory of it.

Writes are backend-only by design. `doors` and `detections` are a record of what
was read off a drawing, and a record a browser can edit is not worth keeping --
so nothing here accepts a door from a caller. The one thing a person *may*
change goes to `corrections`, alongside the original rather than over it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.api.deps import Caller, parse_pages, require_api_key, require_caller
from app.config import get_settings
from app.api import thumbnails as thumbs
from app.api.offload import in_worker
from app.api import job_queue
from app.core import building_label, markers, review, schedule_link
from app.core.pdf_doc import NotAPdfError, PdfDoc
from app.db import files, removed_pages, store
from app.db.store import _insert as _insert_rows
from app.db.client import NoDatabase, client
from app.ai.client import AiUnavailableError, AiUpstreamError
from app.pipeline import NoRowsError, NoScheduleFoundError, extract
from app.plan_pipeline import audit
from app.schemas import DoorRow, UnreadRegion

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["storage"])


def _db():
    try:
        return client()
    except NoDatabase as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"No database configured: {exc}",
        ) from exc


class NewProject(BaseModel):
    org: str = Field(description="Organisation name; created if new")
    name: str = Field(description="Job name, e.g. 'BMK Pharma'")
    code: str | None = Field(None, description="The firm's own job number")


# What a person may change, as a closed list.
#
# A literal rather than a free string for two reasons. It becomes an enum in
# the OpenAPI schema, so a caller can read the allowed fields instead of
# guessing them. And it is checked before the value reaches PostgREST, which
# used to be the only thing validating it -- `select(field)` accepted any real
# column, so `org_id` and `row_index` were correctable, and a genuine typo came
# back as a 500 from the database rather than a 422 from us.
#
# `door_tag` is deliberately absent. Corrections are keyed on the door number,
# so changing it would orphan every correction already made against that door,
# including this one.
CorrectableField = Literal[
    "from_space", "to_space",
    "door_width", "door_height", "door_type", "door_material", "door_finish",
    "frame_material", "frame_finish",
    # Columns a schedule may leave out: ESC prints no thickness, and a person
    # pricing the door needs one.
    "door_thickness", "frame_type",
    "threshold", "fire_rating", "hw_set", "comments",
    # Read off the plan's wall tags rather than the schedule, and wrong often
    # enough that correcting it is part of the workflow, not an exception.
    "wall_type",
]


class Correction(BaseModel):
    """One field of one door, changed by a person.

    Keyed on the door number rather than a row, so it survives the document
    being read again -- which happens every time the extractor improves. A
    correction tied to a row would be destroyed by the very improvement it was
    compensating for.
    """

    door_tag: str
    field: CorrectableField = Field(
        description="Which field to change. Every door-side field of the "
        "schedule is correctable, including ones the drawing never carried -- "
        "across six real sets `fire_rating` was absent from three, and a rated "
        "opening is a different product to buy.")
    value: str = Field(description="What it should be")
    note: str | None = None


@router.post("/projects", status_code=status.HTTP_201_CREATED)
async def create_project(body: NewProject,
                         caller: Caller = Depends(require_caller)):
    """Create a job, or return the one already there under that name."""
    _db()
    org_id = store.ensure_org(body.org)
    project_id = store.ensure_project(org_id, body.name, body.code,
                                      created_by=caller.user_id)
    return {"id": project_id, "org_id": org_id, "name": body.name}


@router.get("/projects")
async def list_projects(
    archived: bool = Query(False, description="Show archived jobs instead of "
                                              "active ones"),
    _key: str = Depends(require_api_key),
):
    """Every job, with what is in it -- read from `project_summary`.

    The view, not the tables. It is the shape the frontend is promised, so the
    tables underneath stay free to change.

    Archived jobs are hidden rather than gone: pass `archived=true` to see them,
    which is also how anything archived by mistake is found again.
    """
    wanted = "archived" if archived else "active"
    return (_db().table("project_summary").select("*")
            .eq("status", wanted).execute().data)


class UploadRequest(BaseModel):
    filename: str
    sha256: str = Field(description="SHA-256 of the file, computed by the "
                                    "caller. It names the object, so the same "
                                    "set re-uploaded lands on the same key "
                                    "instead of filling the bucket.")


@router.post("/projects/{project_id}/uploads")
async def signed_upload(project_id: str, body: UploadRequest,
                        _key: str = Depends(require_api_key)):
    """A link the browser may PUT one file to, and the key it will live under.

    The file never passes through this service. That is what removes every
    request-size limit between the browser and storage -- a 115 MB drawing set
    goes straight to R2 -- and it is why this can run on a host that caps
    request bodies at 32 MB.

    The link is signed for one key and expires shortly, so the caller holds no
    credential and can reach nothing else. It also means the client never names
    a path, which is what would otherwise have to be defended against.
    """
    if not files.available():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No file store configured; upload the PDF directly instead.")
    db = _db()
    # The job has to exist before we hand out a link into it. Without this a
    # stale or mistyped id was signed for happily -- the browser then pushed a
    # 120 MB set into a prefix no row will ever point at, `from-storage`
    # refused it, and the bytes stayed in the bucket costing money with nothing
    # in the product able to name them, let alone delete them.
    # An id the database cannot even read as an id is not a project either.
    # Postgres refuses to compare a malformed uuid rather than returning no
    # rows, and that refusal arrives here as an exception -- which, unhandled,
    # is a plain-text 500 telling the caller nothing about what it sent.
    try:
        found = (db.table("projects").select("id")
                 .eq("id", project_id).execute())
    except Exception as exc:  # noqa: BLE001 - any read failure means "no"
        log.info("uploads: rejected project id %r (%s)", project_id, exc)
        raise HTTPException(status_code=404, detail="No such project.") from exc
    if not found.data:
        raise HTTPException(status_code=404, detail="No such project.")

    key = files.key_for(project_id, body.sha256)
    if files.exists(key):
        # Already here. Say so rather than issuing a link to overwrite it with
        # bytes that, by definition, are identical.
        return {"key": key, "upload_url": None, "already_stored": True}
    return {"key": key, "upload_url": files.upload_url(key),
            "already_stored": False,
            "expires_in": get_settings().upload_url_ttl}


class StoredUpload(BaseModel):
    key: str = Field(description="The key returned by /uploads, now uploaded")
    filename: str
    revision: str | None = None


@router.post("/projects/{project_id}/documents/from-storage",
             status_code=status.HTTP_201_CREATED)
async def add_uploaded_document(
    project_id: str,
    body: StoredUpload,
    plans: bool = Query(True, description="Also locate the doors on the plans"),
    allow_ai: bool = Query(True, description="Permit the vision fallback tier"),
    reuse: bool = Query(True, description="Return a stored reading if this "
                                          "exact file is already in this job"),
    background: bool = Query(False, description="Answer at once with a job id "
                             "and read the set after; poll GET /jobs/{job_id}"),
    _key: str = Depends(require_api_key),
):
    """Read a set the browser has already put in storage.

    The counterpart to `/uploads`: the bytes are in R2, this fetches them and
    does the work. The file stays there afterwards, because the plan viewer
    needs the original PDF to draw doors on a sheet long after this request has
    finished.
    """
    if not files.available():
        raise HTTPException(status_code=503,
                            detail="No file store configured.")
    _db()
    if not body.key.startswith(f"{project_id}/"):
        # The key was issued by `/uploads` for this project. One that is not
        # cannot have been, so it is either a mistake or an attempt to read
        # another job's drawings.
        raise HTTPException(status_code=400,
                            detail="That key does not belong to this project.")
    if not files.exists(body.key):
        raise HTTPException(status_code=404,
                            detail="Nothing has been uploaded under that key.")

    sha256 = Path(body.key).stem
    if reuse:
        found = store.find_document(project_id, sha256)
        # Reused only if today's reader made it; an older reading is read again.
        if found and store.is_current(found):
            if background:
                job_id = store.create_job(project_id, kind="read", source_key=body.key,
                                          filename=body.filename)
                store.finish_job(job_id, "ready", document_id=found["id"])
                return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content={
                    "job_id": job_id, "status": "ready", "document_id": found["id"],
                    "reused": True})
            return {"document_id": found["id"], "reused": True,
                    "filename": found["filename"]}

    if background:
        job_id = store.create_job(project_id, kind="read", source_key=body.key,
                                  filename=body.filename)
        _read_later(job_id, project_id, body.key, filename=body.filename,
                    sha256=sha256, revision=body.revision, plans=plans,
                    allow_ai=allow_ai)
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED,
                            content={"job_id": job_id, "status": "reading"})

    path = files.fetch(body.key)
    try:
        return await _read_and_store(
            project_id, path, filename=body.filename, sha256=sha256,
            size_bytes=files.size_of(body.key), revision=body.revision,
            source_uri=body.key, plans=plans, allow_ai=allow_ai)
    finally:
        files.discard(path)


# Readings running after their request answered (and plan passes, below).
# Held here so a task is not collected while it runs.
_READINGS: set[asyncio.Task] = set()


def _hold(held: set, work) -> None:
    """Run `work` after the answer, in this server's memory, held in `held`
    so it is not collected while it runs."""
    task = asyncio.get_running_loop().create_task(work)
    held.add(task)
    task.add_done_callback(held.discard)

# What a person waiting is told. What happened, never why.
_NO_SCHEDULE = "No door schedule was found in this drawing set."
_NOT_A_PDF = "This file could not be read as a PDF."
_TRY_AGAIN = "Reading this drawing set failed. Please try again."


def _read_later(job_id: str, project_id: str, key: str, *, filename: str,
                sha256: str, revision: str | None, plans: bool, allow_ai: bool,
                ai_read: bool = False, pages: list[int] | None = None) -> None:
    """Read a stored set after its request has been answered, and record how
    it ended on the job.

    The serverless functions in front of this service stop at 300 seconds. A
    scanned set read as images can take longer, and a request cut off mid-read
    stored nothing and told the person nothing. Here the request is already
    answered; the reading takes as long as it takes, and the job says when it
    is done.
    """
    params = {"project_id": project_id, "key": key, "filename": filename,
              "sha256": sha256, "revision": revision, "plans": plans,
              "allow_ai": allow_ai, "ai_read": ai_read, "pages": pages}
    if job_queue.enqueue(job_id, "read", params):
        return
    _hold(_READINGS, _read_job(job_id, **params))


async def _read_job(job_id: str, project_id: str, key: str, *, filename: str,
                    sha256: str, revision: str | None, plans: bool,
                    allow_ai: bool, ai_read: bool = False,
                    pages: list[int] | None = None) -> None:
    """The reading itself -- see _read_later."""
    started = time.perf_counter()
    path = None
    try:
        path = await asyncio.to_thread(files.fetch, key)
        done = await _read_and_store(
            project_id, path, filename=filename, sha256=sha256,
            size_bytes=files.size_of(key), revision=revision,
            source_uri=key, plans=plans, allow_ai=allow_ai,
            ai_read=ai_read, pages=pages)
        store.finish_job(job_id, "ready", document_id=done["document_id"],
                         doors=done.get("doors"), message=done.get("review"),
                         needs_review=bool(done.get("review")))
        log.info("job %s ready in %.0f s", job_id, time.perf_counter() - started)
    except HTTPException as exc:
        detail = str(exc.detail)
        if exc.status_code == 422 and "door schedule" in detail.lower():
            store.finish_job(job_id, "no_schedule", message=_NO_SCHEDULE)
        elif exc.status_code == 422:
            store.finish_job(job_id, "failed", message=_NOT_A_PDF)
        else:
            store.finish_job(job_id, "failed", message=_TRY_AGAIN)
        log.info("job %s ended %s after %.0f s: %s", job_id, exc.status_code,
                 time.perf_counter() - started, detail)
    except Exception as exc:  # noqa: BLE001 - recorded on the job
        log.warning("job %s failed after %.0f s: %s", job_id,
                    time.perf_counter() - started, exc)
        try:
            store.finish_job(job_id, "failed", message=_TRY_AGAIN)
        except Exception:  # noqa: BLE001 - the stale check covers it
            pass
    finally:
        if path is not None:
            files.discard(path)


@router.get("/jobs/{job_id}")
async def reading_job(job_id: str, _key: str = Depends(require_api_key)):
    """How a background reading is going.

    `status` is `reading` while the set is being read, then `ready` (with
    `document_id` and `doors`), `no_schedule` or `failed`, each with a plain
    `message` to show. Poll every few seconds until it is not `reading`.

    A `ready` job with `needs_review` true is stored and can be shown, but its
    `message` says what to check before pricing from it.
    """
    _db()
    job = store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No such job.")
    found = {key: job.get(key) for key in (
        "id", "status", "message", "document_id", "doors", "filename", "kind",
        "created_at", "updated_at")}
    found["needs_review"] = bool(job.get("needs_review"))
    if job.get("kind") == "plan" and job.get("status") == "ready" and job.get("document_id"):
        # Counted across the sets sharing the schedule, as the document's
        # plan_status is -- see _plan_status.
        db = _db()
        own = (db.table("doors_current").select("door_tag, source")
               .eq("document_id", job["document_id"]).execute().data or [])
        found["message"], found["needs_review"] = _counted_across(
            job, _shared_schedule(db, job["document_id"], own))
    # A read waiting its turn in the queue (db/042) is reported as reading, as
    # it always was; `waiting` says it has not started.
    found["waiting"] = found["status"] == "queued"
    if found["waiting"] and job.get("kind") in ("read", "reread"):
        found["status"] = "reading"
    return found


# Plan passes running after their upload answered. Held here so a task is not
# collected while it runs.
_PLAN_PASSES: set[asyncio.Task] = set()


# What a person waiting on the plans is told. What happened, never why.
_PLAN_FAILED = "Locating doors on the plans failed. Please try again."
_PAGES_REMOVED = ("The pages asked for were removed from this set. Put them "
                  "back to read them.")


def _plan_job(project_id: str, document_id: str, source_key: str | None) -> str | None:
    """Open a plan job for a document, or None where jobs cannot be recorded."""
    try:
        return store.create_job(project_id, kind="plan", source_key=source_key,
                                filename=None, document_id=document_id)
    except Exception as exc:  # noqa: BLE001 - the pass still runs without one
        log.warning("plan job not recorded for %s: %s", document_id, exc)
        return None


def _plan_pass_later(document_id: str, path, rows, schedule_page: int | None,
                     job_id: str | None = None, *, key: str | None = None,
                     detect: bool = False, budget_usd: float | None = None,
                     pages: list[int] | None = None,
                     doors: set[str] | None = None,
                     regions: list[dict] | None = None) -> None:
    """Locate the doors on the plans after the request has been answered, and
    record how it went on the plan job.

    Locating doors on a large set runs for many minutes, and it used to leave
    no trace: a pass that failed, or a server that stopped mid-way, looked
    exactly like a pass still running, and the plan screen waited for ever.
    The job says running, ready with the doors located, or failed.

    Reads its own copy of the PDF -- `path`, copied, or the stored file under
    `key` -- since the request that started it deletes its file on answering.
    It waits its turn for a worker like every other extraction, and a failure
    costs the plan results only; the schedule is already stored.

    With `pages` or `doors` it is a reprocess: only those are looked at, and
    only what they cover is replaced -- see store.save_reprocess.
    """
    if job_id and job_queue.enqueue(job_id, "plan", {
            "document_id": document_id,
            "rows": [r.model_dump(mode="json") for r in rows],
            "schedule_page": schedule_page,
            "key": key,
            "detect": detect, "budget_usd": budget_usd, "pages": pages,
            "doors": sorted(doors) if doors else None, "regions": regions},
            needs_key=True):
        return
    owned: Path | None = None
    if path is not None:
        handle, name = tempfile.mkstemp(suffix=".pdf")
        os.close(handle)
        owned = Path(name)
        shutil.copyfile(path, owned)
    _hold(_PLAN_PASSES, _plan_pass(
        document_id, owned, rows, schedule_page, job_id, key=key, detect=detect,
        budget_usd=budget_usd, pages=pages, doors=doors, regions=regions))


async def _plan_pass(document_id: str, owned: Path | None, rows,
                     schedule_page: int | None, job_id: str | None, *,
                     key: str | None, detect: bool = False,
                     budget_usd: float | None = None,
                     pages: list[int] | None = None,
                     doors: set[str] | None = None,
                     regions: list[dict] | None = None) -> None:
    """The plan pass itself -- see _plan_pass_later. `owned` is this pass's own
    copy of the file, deleted after; without one it fetches `key`."""
    copied = owned is not None
    started = time.perf_counter()
    try:
        # Plan reads on one document replace each other's boxes: one at
        # a time, in the order asked.
        await store.wait_turn(job_id, document_id)
        started = time.perf_counter()
        # Read now, not when asked: a page removed while this waited its
        # turn is skipped too.
        skip = await asyncio.to_thread(removed_pages.pages, document_id)
        asked = pages
        if skip and pages:
            pages = [p for p in pages if p not in skip]
            regions = [r for r in regions or [] if r["page"] not in skip] or None
        if asked and not pages:
            if job_id:
                store.finish_job(job_id, "ready", document_id=document_id,
                                 doors=0, message=_PAGES_REMOVED,
                                 needs_review=True)
            return
        if owned is None:
            owned = await asyncio.to_thread(files.fetch, key)
        by_page: dict[int, list[tuple[float, float, float, float]]] = {}
        for r in regions or []:
            by_page.setdefault(r["page"], []).append(
                (r["x0"], r["y0"], r["x1"], r["y1"]))
        found = await in_worker(audit(owned, rows=rows, detect=detect,
                                      budget_usd=budget_usd,
                                      schedule_page=schedule_page,
                                      pages=pages, doors=doors,
                                      regions=by_page or None,
                                      skip_pages=skip or None))
        if pages or doors:
            store.save_reprocess(document_id, found, pages=pages, doors=doors,
                                 regions=regions)
        else:
            store.save_audit(document_id, found)
        if job_id:
            # The whole set's count is a whole-set question. A pass over
            # chosen sheets or doors counts only those, and set against
            # the full schedule read as a failure: Victoria's Read again of
            # one sheet reported "3 of 40 doors were placed".
            note = (None if (pages or doors)
                    else review.plans(len(found.located), found.door_count))
            if (pages or doors) and not found.detected:
                # A reprocess that found nothing finished as "ready" with
                # no word, and the screen said the sheet was updated.
                # Caliber's Read again of A0.2 -- a code sheet -- ran for
                # 24 minutes and came back empty without saying so.
                if pages:
                    where = ", ".join(s.number or f"page {s.page}"
                                      for s in found.floor_plans
                                      if s.page in pages) or "these sheets"
                    note = (f"No doors were found on {where}. Choose the "
                            "floor plan sheets to read.")
                else:
                    note = "The doors asked about were not found on the plans."
            if found.unread:
                # Said on the job, so the person waiting is told before
                # they open a sheet: part of it was not read, and the
                # sheet lists which part, to be read on its own.
                sheets = sorted({u.sheet or f"page {u.page}" for u in found.unread})
                left = (f"Part of {', '.join(sheets)} was not read; doors "
                        "there may be missing. Read the rest of the sheet "
                        "to finish it.")
                note = f"{note} {left}".strip() if note else left
            store.finish_job(job_id, "ready", document_id=document_id,
                             doors=len(found.located), message=note,
                             needs_review=bool(note))
        log.info("plan pass stored for %s: %d of %d doors located in %.0f s",
                 document_id, len(found.located), found.door_count,
                 time.perf_counter() - started)
    except Exception as exc:  # noqa: BLE001 - the schedule still stands
        log.warning("plan pass failed for %s after %.0f s: %s", document_id,
                    time.perf_counter() - started, exc)
        if job_id:
            try:
                store.finish_job(job_id, "failed", message=_PLAN_FAILED,
                                 document_id=document_id)
            except Exception:  # noqa: BLE001 - the stale check covers it
                pass
    finally:
        if owned is not None:
            if copied:
                owned.unlink(missing_ok=True)
            else:
                files.discard(owned)



def _label_building_later(document_id: str, path, filename: str) -> None:
    """Read which building the set is for and record it, after the answer.

    The caller deletes its file once it has answered, so this works on a copy
    of its own. Never raises: a set without a building is still a takeoff.
    """
    from app.core import building_label

    try:
        handle, name = tempfile.mkstemp(suffix=".pdf")
        os.close(handle)
        owned = Path(name)
        shutil.copyfile(path, owned)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        log.warning("building: could not start for %s: %s", document_id, exc)
        return

    async def run() -> None:
        try:
            label = await asyncio.to_thread(building_label.read, owned, filename)
            await asyncio.to_thread(store.label_building, document_id, label)
        except Exception as exc:  # noqa: BLE001 - see the docstring
            log.warning("building: not read for %s: %s", document_id, exc)
        finally:
            owned.unlink(missing_ok=True)

    task = asyncio.get_running_loop().create_task(run())
    _READINGS.add(task)
    task.add_done_callback(_READINGS.discard)


# What a person is told about a file with no door schedule of its own. What
# happened and what to do, never why.
_DRAWINGS_LINKED = ("This file has no door schedule. Its drawings are stored, "
                    "and the doors in {schedule}'s schedule are being located "
                    "on them.")
_DRAWINGS_ALONE = ("This file has no door schedule. Its drawings are stored. "
                   "Choose the set whose schedule lists its doors to locate "
                   "them.")


def _schedule_for(project_id: str, document_id: str, path) -> str:
    """The set in the job whose doors these drawings print, or ''."""
    schedules = store.schedule_doors_by_set(project_id, leave_out=document_id)
    if not schedules:
        return ""
    return schedule_link.best_schedule(schedule_link.printed_words(path), schedules)


def _filename_of(document_id: str) -> str:
    got = (_db().table("documents").select("filename").eq("id", document_id)
           .execute().data)
    return (got[0].get("filename") or "another set") if got else "another set"


async def _store_drawings(project_id: str, path, *, filename: str, sha256: str,
                          size_bytes: int, revision: str | None,
                          source_uri: str | None, plans: bool) -> dict | None:
    """Keep a set of drawings that has no schedule of its own, and locate on
    it the doors of the set in the job whose schedule lists them.

    None where it is not kept -- see store.save_drawings_only -- and the
    caller says no door schedule was found, as it always has.
    """
    def pages() -> int | None:
        try:
            with PdfDoc(path) as doc:
                return doc.page_count
        except Exception:  # noqa: BLE001 - a count is not worth refusing over
            return None

    page_count = await asyncio.to_thread(pages)
    document_id = await asyncio.to_thread(
        store.save_drawings_only, project_id=project_id, filename=filename,
        sha256=sha256, size_bytes=size_bytes, page_count=page_count,
        revision=revision, source_uri=source_uri)
    if not document_id:
        return None
    thumbs.after_upload(document_id)
    _label_building_later(document_id, path, filename)

    found = await asyncio.to_thread(_schedule_for, project_id, document_id, path)
    if found:
        await asyncio.to_thread(store.link_schedule, document_id, found)
    # What stands now: what was just found, or what a person said before.
    linked = await asyncio.to_thread(store.schedule_link, document_id)
    if linked and plans:
        rows = await asyncio.to_thread(_stored_rows, _db(), document_id)
        if rows:
            _plan_pass_later(document_id, path, rows, None,
                             _plan_job(project_id, document_id, source_uri))
    review_note = (_DRAWINGS_LINKED.format(schedule=_filename_of(linked))
                   if linked else _DRAWINGS_ALONE)
    return {"document_id": document_id, "reused": False, "doors": 0,
            "rows_read": 0, "method": "drawings", "located_on_plans": None,
            "drawings_only": True, "schedule_document_id": linked,
            "review": review_note}


def _link_drawings_later(project_id: str, schedule_document_id: str) -> None:
    """After a schedule is stored: drawings in the job waiting for one, whose
    doors it lists, are linked to it and their doors located.

    TRWD's Volume II uploaded before Volume I was stored with no schedule to
    use. When Volume I is read, its A-601 is the one -- and nothing else would
    ever have gone back to Volume II to say so.
    """
    if not files.available():
        return

    async def run() -> None:
        try:
            waiting = await asyncio.to_thread(store.unlinked_drawings, project_id)
        except Exception as exc:  # noqa: BLE001 - the schedule is stored either way
            log.info("drawings not checked against %s: %s", schedule_document_id, exc)
            return
        for drawings in waiting:
            if drawings["id"] == schedule_document_id:
                continue
            path = None
            try:
                path = await asyncio.to_thread(files.fetch, drawings["source_uri"])
                found = await asyncio.to_thread(_schedule_for, project_id,
                                                 drawings["id"], path)
                if found != schedule_document_id:
                    continue
                if not await asyncio.to_thread(store.link_schedule,
                                               drawings["id"], found):
                    continue
                rows = await asyncio.to_thread(_stored_rows, _db(), drawings["id"])
                if rows:
                    _plan_pass_later(drawings["id"], path, rows, None,
                                     _plan_job(project_id, drawings["id"],
                                               drawings["source_uri"]))
                log.info("drawings %s linked to %s", drawings["id"], found)
            except Exception as exc:  # noqa: BLE001 - one set of drawings at a time
                log.info("drawings %s not checked: %s", drawings["id"], exc)
            finally:
                if path is not None:
                    files.discard(path)

    task = asyncio.get_running_loop().create_task(run())
    _READINGS.add(task)
    task.add_done_callback(_READINGS.discard)


async def _read_and_store(project_id: str, path, *, filename: str,
                          sha256: str, size_bytes: int, revision: str | None,
                          source_uri: str | None, plans: bool, allow_ai: bool,
                          ai_read: bool = False, pages: list[int] | None = None):
    """Extract, store, then audit -- shared by both ways a file arrives."""
    try:
        result = await in_worker(extract(path, allow_ai=allow_ai,
                                         ai_read=ai_read, pages=pages))
    except NoScheduleFoundError as exc:
        # Drawings with no schedule of their own may be the plans for another
        # set's doors. Not where a person asked for chosen pages to be read as
        # the schedule: that is a question about the schedule, answered.
        drawings = None
        if not ai_read:
            drawings = await _store_drawings(
                project_id, path, filename=filename, sha256=sha256,
                size_bytes=size_bytes, revision=revision,
                source_uri=source_uri, plans=plans)
        if drawings is None:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return drawings
    except (NotAPdfError, NoRowsError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AiUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=str(exc)) from exc
    except AiUpstreamError as exc:
        # The same answer the multipart route has always given. This one did
        # not, and a revoked OpenRouter key therefore reached the browser as a
        # bare "Internal Server Error" with no body worth reading: the set
        # looked broken when the account was. Every large set arrives through
        # here, so this was the path where it mattered most.
        log.error("ai upstream failed: %s", exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"AI provider error: {exc}") from exc

    stored = store.save_extraction(
        project_id=project_id, filename=filename, result=result,
        sha256=sha256, size_bytes=size_bytes, revision=revision,
        source_uri=source_uri)
    if not stored:
        raise HTTPException(status_code=503,
                            detail="Read the schedule but could not store it. "
                                   "The result was not saved.")
    document_id, door_count = stored
    # The viewer's Thumbnails panel. Made after this answer, from storage.
    thumbs.after_upload(document_id)
    # Which building the set is for, when the job has several. A few seconds
    # of reading sheets, so after this answer too.
    _label_building_later(document_id, path, filename)
    # Drawings already in the job that had no schedule to go with: this may be
    # it. TRWD's Volume II, uploaded before Volume I.
    if plans:
        _link_drawings_later(project_id, document_id)

    # Locating the doors on the drawings is a second, slower pass, and it runs
    # after this answer, not inside it. On a 199-sheet theatre set it took ten
    # minutes; the request was cut off at five, the plan results were never
    # stored, and the set showed no plan sheets at all. The schedule is saved
    # and returned now; the sheets arrive when the pass finishes, which is what
    # the viewer's "Check again" is for.
    located = None
    if plans:
        _plan_pass_later(document_id, path, result.rows,
                         result.source_pages[0] if result.source_pages else None,
                         _plan_job(project_id, document_id, source_uri))

    # `doors` is what was stored, not what was read. They differ whenever a
    # number repeats within a level -- one set prints a partial schedule on an
    # earlier sheet and the full one later, 61 rows for 43 doors -- and
    # reporting the rows read put a number on screen a third higher than the
    # takeoff behind it, with nothing to account for the gap. Both are given,
    # so the difference can be shown rather than guessed at.
    return {"document_id": document_id, "reused": False,
            "doors": door_count, "rows_read": result.row_count,
            "method": result.method.value,
            "located_on_plans": located,
            "review": review.schedule(result)}


@router.post("/projects/{project_id}/documents",
             status_code=status.HTTP_201_CREATED)
async def add_document(
    project_id: str,
    file: UploadFile = File(..., description="Construction PDF (multipart)"),
    revision: str | None = Query(None, description="'IFC', 'Addendum 1', ..."),
    plans: bool = Query(True, description="Also locate the doors on the plans"),
    allow_ai: bool = Query(True, description="Permit the vision fallback tier"),
    reuse: bool = Query(True, description="Return a stored reading if this "
                                          "exact file is already in this job"),
    _key: str = Depends(require_api_key),
):
    """Upload a drawing set, read it, and remember the result.

    The one call the frontend needs to add work to a job. `reuse` is why it is
    worth having: the same set is re-uploaded constantly under new names, and
    recognising it by its bytes turns eighty seconds and a possible AI bill into
    a lookup. Pass `reuse=false` to force a re-read after the extractor changes.
    """
    from app.api.routes import _spooled_upload

    _db()
    async with _spooled_upload(file) as path:
        sha256, size_bytes = store.digest_path(path)

        if reuse:
            found = store.find_document(project_id, sha256)
            # Reused only if today's reader made it; an older reading is read
            # again, keeping everything a person put there.
            if found and store.is_current(found):
                log.info("db: %s is already in this project; not re-reading",
                         file.filename)
                return {"document_id": found["id"], "reused": True,
                        "filename": found["filename"]}

        # Keep the bytes if there is somewhere to keep them. The viewer needs
        # the original PDF later, and this route is the one where we hold it.
        source_uri = None
        if files.available():
            source_uri = files.key_for(project_id, sha256)
            try:
                files.put(source_uri, path)
            except Exception as exc:  # noqa: BLE001 - reading still works
                log.warning("r2: could not store %s: %s", file.filename, exc)
                source_uri = None

        return await _read_and_store(
            project_id, path, filename=file.filename or "upload.pdf",
            sha256=sha256, size_bytes=size_bytes, revision=revision,
            source_uri=source_uri, plans=plans, allow_ai=allow_ai)


@router.get("/projects/{project_id}/documents")
async def list_documents(
    project_id: str,
    archived: bool = Query(False, description="Show archived sets instead of "
                                              "active ones"),
    _key: str = Depends(require_api_key),
):
    """The drawing sets in a job, newest first.

    `source_uri` is null for a set whose file was never kept -- it cannot be
    re-rendered, so a viewer needs to know before it offers the option.
    """
    wanted = "archived" if archived else "active"
    columns = ("id, filename, revision, page_count, size_bytes, created_at, "
               "status, source_uri")
    db = _db()

    def listed(cols: str):
        return (db.table("documents").select(cols)
                .eq("project_id", project_id).eq("status", wanted)
                .order("created_at", desc=True).execute().data)

    # `building` says which building of the job each set is for (db/040), and
    # `schedule_document_id` whose schedule a set of drawings uses (db/041).
    # Before those have run the job still lists, without them.
    for extra in (", building, building_by_person, schedule_document_id, "
                  "schedule_link_by_person",
                  ", building, building_by_person"):
        try:
            return listed(columns + extra)
        except Exception as exc:  # noqa: BLE001 - only a missing column is expected
            if "building" not in str(exc) and "schedule" not in str(exc):
                raise
    return listed(columns)


class DocumentChange(BaseModel):
    building: str | None = Field(
        None, max_length=60,
        description="The building this set is for, as the job calls it -- "
        "'Building 1', 'Building A', 'East Wing'. An empty string says the set "
        "is for no one building. Either way it stands: reading the set again "
        "does not change it.")
    schedule_document_id: str | None = Field(
        None,
        description="For a set of drawings with no door schedule of its own: "
        "the set in the same job whose schedule lists its doors. null says "
        "none does. Either way it stands: reading either set again does not "
        "change it. Its doors are located on it once it is linked.")


def _check_schedule_set(document_id: str, schedule_id: str) -> None:
    """Refuse a link that cannot be right, saying what to do instead."""
    db = _db()
    pair = {d["id"]: d for d in (db.table("documents").select("id, project_id, status")
                                 .in_("id", [document_id, schedule_id])
                                 .execute().data or [])}
    if document_id not in pair:
        raise HTTPException(status_code=404, detail="No such document.")
    if schedule_id == document_id:
        raise HTTPException(status_code=422,
                            detail="A set cannot use its own schedule this way.")
    target = pair.get(schedule_id)
    if (target is None or target.get("status") != "active"
            or target["project_id"] != pair[document_id]["project_id"]):
        raise HTTPException(status_code=422,
                            detail="Choose a set in the same job.")
    if not store.has_schedule_doors(schedule_id):
        raise HTTPException(status_code=422,
                            detail="That set has no door schedule to use.")
    if store.has_schedule_doors(document_id):
        raise HTTPException(status_code=409,
                            detail="This set has a door schedule of its own.")


@router.patch("/documents/{document_id}")
async def change_document(document_id: str, body: DocumentChange,
                          _key: str = Depends(require_api_key)):
    """Name the building a set is for, or say whose schedule its doors are in.

    Every set is read for the building it names when it is uploaded, and most
    jobs are one building, so most sets carry none. `building` is for a set
    that was read wrong, or not at all -- a set whose sheets carry no text and
    whose file name says nothing.

    A file with no door schedule of its own is kept as a set of drawings, and
    linked to the set in the job whose schedule lists its doors when its
    sheets show which one. `schedule_document_id` is for one it could not
    tell, or told wrong.
    """
    _db()
    given = body.model_fields_set
    if not given & {"building", "schedule_document_id"}:
        raise HTTPException(status_code=422,
                            detail="Say what to change: building or "
                                   "schedule_document_id.")
    out: dict[str, Any] = {"document_id": document_id}

    if "schedule_document_id" in given:
        linked = body.schedule_document_id or None
        if linked:
            _check_schedule_set(document_id, linked)
        try:
            row = store.name_schedule_link(document_id, linked)
        except Exception as exc:  # noqa: BLE001 - only the missing column is expected
            if "schedule" not in str(exc):
                raise
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Sets cannot be linked yet: db/041 has not been run."
            ) from exc
        if row is None:
            raise HTTPException(status_code=404, detail="No such document.")
        out["schedule_document_id"] = row.get("schedule_document_id")
        out["schedule_link_by_person"] = bool(row.get("schedule_link_by_person"))
        out["locating"] = False
        if linked:
            found = store.stored_pdf(document_id)
            key = (found or {}).get("plans_uri") or (found or {}).get("source_uri")
            rows = _stored_rows(_db(), document_id)
            if key and rows and files.available():
                job_id = _plan_job(found["project_id"], document_id, key)
                _plan_pass_later(document_id, None, rows, None, job_id, key=key)
                out["locating"] = True
                out["job_id"] = job_id

    if "building" in given:
        try:
            row = store.name_building(document_id,
                                      " ".join((body.building or "").split()))
        except Exception as exc:  # noqa: BLE001 - only the missing column is expected
            if "building" not in str(exc):
                raise
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Buildings cannot be named yet: db/040 has not been run."
            ) from exc
        if row is None:
            raise HTTPException(status_code=404, detail="No such document.")
        out["building"] = row.get("building", "")
        out["building_by_person"] = bool(row.get("building_by_person"))
    return out


@router.get("/documents/{document_id}")
async def stored_document(
    document_id: str,
    detections: bool = Query(True, description="Include the measured doors"),
    primary_only: bool = Query(
        False,
        description="Return one box per door -- the sheet it is counted on -- "
        "instead of every sheet it is drawn on. A door appears on the overall "
        "plan, its area plan and an enlargement, so the full set is two to "
        "four times the doors and a viewer showing only the counted sheets "
        "throws most of it away. Hand-placed boxes are always included: a "
        "person put them there."),
    _key: str = Depends(require_api_key),
):
    """A takeoff as stored -- no PDF, no re-processing.

    This is the whole point of the database. Re-reading BMK costs eighty
    seconds and, with the detector on, real money; reading it back costs a
    query. The schedule comes from `doors_current`, so any correction a person
    has made is already applied and flagged.
    """
    db = _db()
    found = db.table("documents").select("*").eq("id", document_id).execute()
    if not found.data:
        raise HTTPException(status_code=404, detail="No such document.")

    doors = (db.table("doors_current").select("*")
             .eq("document_id", document_id)
             .order("row_index").execute().data)
    sheets = (db.table("sheets").select("*")
              .eq("document_id", document_id).order("page").execute().data)
    # One row per schedule table found, carrying `headers` -- the column names
    # exactly as the drawing printed them, in the order it printed them -- and
    # `field_map`, what each became. Together they turn a door's `extra` keys
    # back into the architect's own names, and they list the columns that are
    # blank on every door, which no row can show.
    schedules = (db.table("schedules").select("*")
                 .eq("document_id", document_id).order("page").execute().data)
    # Every page of the set, for choosing pages to read again. `sheets` is only
    # the door plans; this is all of them, with the ones no text could be read
    # from marked `unreadable`. Empty until the set's next plan pass.
    shared = _shared_schedule(db, document_id, doors)
    out = {"document": found.data[0], "doors": doors, "sheets": sheets,
           "schedules": schedules, "pages": store.document_pages(document_id),
           "shared_schedule": shared and shared["sets"]}
    if detections:
        measured = (db.table("detections").select("*")
                    .eq("document_id", document_id).execute().data)
        # Hand-placed boxes key on the page, because sheet ids are rebuilt by
        # every audit. Resolve them back so a caller sees one kind of row.
        page_id = {s["page"]: s["id"] for s in sheets}
        placed = [
            {**row, "source": "manual", "is_primary": True,
             "sheet_id": page_id.get(row["page"]),
             "radius": None, "hinge_x": None, "hinge_y": None,
             "start_deg": None, "end_deg": None, "also_on": [],
             # A box drawn by hand has no printed number to highlight. Named
             # anyway, so every row of this array has the same keys.
             "tag_x0": None, "tag_y0": None, "tag_x1": None, "tag_y1": None,
             "tag_shape": None}
            for row in store.manual_detections(document_id)
        ]
        if primary_only:
            measured = [d for d in measured if d.get("is_primary")]
        out["detections"] = markers.add(
            _name_the_counted_sheet(measured + placed, sheets), sheets)
        out["suppressed"] = len(store.tombstones(document_id))
    out["plan_status"] = _plan_status(document_id, shared)
    # Pages a person removed: left out of the plan view, offered for undo.
    # Their boxes are already gone from `detections`.
    out["removed_pages"] = removed_pages.listed(document_id)
    return out


def _removed_detail(gone: list[int]) -> str:
    """What a person is told when they ask for a page they removed."""
    named = ", ".join(map(str, gone))
    return (f"Page {named} was removed from this set. Put it back to read it."
            if len(gone) == 1 else
            f"Pages {named} were removed from this set. Put them back to read them.")


def _shared_schedule(db, document_id: str, doors: list[dict]) -> dict | None:
    """Where this set shares its door schedule with other sets, make its doors
    say so, in place, and return what the plan status needs; else None.

    TRWD's A-601, in Volume I, schedules both buildings' doors. Volume I's
    plans draw RC1's six, Volume II's -- linked to it -- CC1's six. Read one
    set at a time, Volume I listed CC1's doors as on no plan, and Volume II,
    with no schedule rows of its own, listed no doors at all. So:

    - a set of drawings is given the doors of the schedule it is linked to,
      each still carrying its own `document_id` -- the schedule's set, where
      a correction to it goes;
    - every door gets `placed_on`, the sets sharing the schedule whose plans
      box it, by id and file name.

    A set sharing its schedule with no other is left exactly as it was.
    """
    try:
        shared = store.schedule_sharing(document_id)
        if not shared:
            return None
        schedule = shared["schedule_document_id"]
        if schedule != document_id and not any(
                d.get("source", "schedule") == "schedule" for d in doors):
            own = {d.get("door_tag") for d in doors}
            doors[:0] = [d for d in (db.table("doors_current").select("*")
                                     .eq("document_id", schedule)
                                     .order("row_index").execute().data or [])
                         if d.get("door_tag") not in own]
        names = {s["id"]: s.get("filename") for s in shared["sets"]}
        placed = store.placed_tags(list(names))
    except Exception as exc:  # noqa: BLE001 - the set reads as it always did
        log.info("shared schedule not read for %s: %s", document_id, exc)
        return None
    for door in doors:
        on = placed.get(door.get("door_tag") or "", set())
        door["placed_on"] = [{"document_id": i, "filename": names[i]}
                             for i in names if i in on]
    scheduled = {d["door_tag"] for d in doors
                 if d.get("door_tag") and d.get("source", "schedule") == "schedule"}
    return {**shared, "scheduled": len(scheduled),
            "placed": len({t for t in scheduled if t in placed})}


def _counted_across(job: dict, shared: dict | None) -> tuple[str | None, bool]:
    """A finished plan job's message and needs_review, with its count of doors
    placed taken across the sets sharing the schedule -- see _plan_status.

    Only that count is replaced; anything else the pass said -- part of a
    sheet not read -- stands."""
    message = job.get("message")
    needs_review = bool(job.get("needs_review"))
    if not shared or job.get("status") != "ready" or not shared["scheduled"]:
        return message, needs_review
    said = review.plans(int(job.get("doors") or 0), shared["scheduled"])
    if not said or not (message or "").startswith(said):
        return message, needs_review
    now = review.plans(shared["placed"], shared["scheduled"])
    rest = (message or "")[len(said):].strip()
    message = " ".join(m for m in (now, rest) if m) or None
    return message, bool(message)


def _plan_status(document_id: str, shared: dict | None = None) -> dict[str, Any] | None:
    """How the document's latest plan pass is going, or None if none was
    recorded: reading while it runs, then ready (doors located) or failed.

    `shared`, from _shared_schedule: the doors placed are counted across every
    set sharing the schedule, as they stand now. Each pass counted only its
    own set, so both TRWD volumes said "6 of 12 doors were placed" with all
    twelve placed -- and a count kept on one set's job goes stale the moment
    another set's pass finishes."""
    try:
        job = store.latest_job(document_id, "plan")
    except Exception:  # noqa: BLE001 - a status is not worth failing the read
        return None
    if job is None:
        return None
    message, needs_review = _counted_across(job, shared)
    return {"job_id": job["id"], "status": job["status"], "message": message,
            "needs_review": needs_review,
            "located": job.get("doors"), "started_at": job.get("created_at"),
            "updated_at": job.get("updated_at")}


def _name_the_counted_sheet(detections: list[dict],
                            sheets: list[dict]) -> list[dict]:
    """Say which sheet each door was counted on, by name, on every box.

    A door drawn on three sheets comes back three times, one of them
    `is_primary`. `also_on` lists the sheets but does not say which of them
    won, so naming the sheet a repeat is counted on meant holding every
    detection of that door and searching them -- work every caller would
    otherwise repeat, to answer a question we already know the answer to.

    Left empty where nothing about that door is primary, which happens when the
    only sheet it was found on was not one the audit listed as a floor plan.
    """
    number = {s["id"]: (s.get("number") or "") for s in sheets}
    counted: dict[str, str] = {}
    for row in detections:
        if row.get("is_primary"):
            counted[row.get("door_tag") or ""] = number.get(row.get("sheet_id"), "")
    for row in detections:
        # A primary is counted where it is drawn. In a type set several boxes
        # of one mark are primary, on different sheets, and each is its own
        # door rather than a repeat of whichever was read last.
        row["counted_on"] = (number.get(row.get("sheet_id"), "")
                             if row.get("is_primary")
                             else counted.get(row.get("door_tag") or "", ""))
    return detections


@router.delete("/documents/{document_id}")
async def remove_document(
    document_id: str,
    hard: bool = Query(False, description="Destroy it instead of archiving. "
                                          "The doors, sheets, detections and "
                                          "corrections go too, and so does the "
                                          "stored PDF. There is no undo."),
    _key: str = Depends(require_api_key),
):
    """Archive a drawing set, or destroy it outright.

    Archiving by default is not timidity. Reading a set costs eighty seconds
    and, with the detector on, real money -- and a person who has since
    corrected forty doors by hand has put work into this row that no re-run
    brings back. Hiding it is reversible; deleting it is not.
    """
    db = _db()
    found = (db.table("documents").select("id, filename, source_uri, plans_uri")
             .eq("id", document_id).execute())
    if not found.data:
        raise HTTPException(status_code=404, detail="No such document.")
    doc = found.data[0]

    if not hard:
        store.set_document_status(document_id, "archived")
        return {"document_id": document_id, "archived": True,
                "filename": doc["filename"]}

    # Rows first. A file left behind is recoverable waste; a row pointing at a
    # file that is already gone is a document nobody can open and nobody can
    # explain.
    store.delete_document(document_id)
    file_removed = False
    if doc.get("source_uri") and files.available():
        file_removed = await asyncio.to_thread(files.remove, doc["source_uri"])
    if files.available():
        for key in {doc.get("source_uri"), doc.get("plans_uri")}:
            await asyncio.to_thread(thumbs.forget, key)
    log.info("db: deleted document %s (%s)", document_id, doc["filename"])
    return {"document_id": document_id, "deleted": True,
            "filename": doc["filename"], "file_removed": file_removed}


def _doors_by_order(schedules: list[dict], doors: list[dict],
                    schedule_id: str) -> list[dict] | None:
    """A schedule's doors in a document saved before each door carried its own
    schedule -- every door then points at the first table.

    The doors were written in the tables' order, page first and the longer
    table first on a page, each table's rows in a run of `row_count` row
    numbers. That is only trusted where it adds up exactly and no two tables
    could be taken for each other; otherwise None, and nothing is guessed."""
    ordered = sorted(schedules, key=lambda s: (s["page"], -(s.get("row_count") or 0)))
    keys = [(s["page"], s.get("row_count")) for s in ordered]
    if len(set(keys)) != len(keys):
        return None
    total = sum(s.get("row_count") or 0 for s in ordered)
    if not doors or total != max(d["row_index"] for d in doors) + 1:
        return None
    start = 0
    for s in ordered:
        end = start + (s.get("row_count") or 0)
        if s["id"] == schedule_id:
            return [d for d in doors if start <= d["row_index"] < end]
        start = end
    return None


@router.delete("/documents/{document_id}/schedules/{schedule_id}")
async def remove_schedule(document_id: str, schedule_id: str,
                          _key: str = Depends(require_api_key)):
    """Remove a table that was read as a door schedule and is not one.

    Its doors go, and their boxes on the plans. Boxes a person placed are
    theirs and stay; the response names their doors. The removal is
    remembered, so reading the set again does not bring the table back --
    DELETE .../removed-schedules forgets it.

    Safari Kid's window schedule came back as twelve doors, SF 1 to SF 12.
    Without this they could only be removed one by one, and a re-read put them
    all back.
    """
    db = _db()
    found = (db.table("schedules").select("*").eq("id", schedule_id)
             .eq("document_id", document_id).execute().data)
    if not found:
        raise HTTPException(status_code=404, detail="No such schedule on this document.")
    schedule = found[0]
    schedules = (db.table("schedules").select("*")
                 .eq("document_id", document_id).execute().data)
    doors = (db.table("doors").select("id, door_tag, row_index, schedule_id, source")
             .eq("document_id", document_id).execute().data)
    from_schedules = [d for d in doors if d.get("source", "schedule") == "schedule"]

    mine = [d for d in from_schedules if d.get("schedule_id") == schedule_id]
    if len(schedules) > 1 and len({d.get("schedule_id") for d in from_schedules}) <= 1:
        mine = _doors_by_order(schedules, from_schedules, schedule_id)
        if mine is None:
            raise HTTPException(
                status_code=409,
                detail="This set was read before its doors were tied to their own "
                       "schedule, and they cannot be told apart. Read the schedule "
                       "again, then remove the table.")

    gone_ids = {d["id"] for d in mine}
    still = {d["door_tag"] for d in doors if d["id"] not in gone_ids and d.get("door_tag")}
    gone_tags = sorted({d["door_tag"] for d in mine if d.get("door_tag")} - still)

    boxes = 0
    hand_placed: list[str] = []
    if gone_tags:
        for start in range(0, len(gone_tags), 200):
            chunk = gone_tags[start:start + 200]
            done = (db.table("detections").delete().eq("document_id", document_id)
                    .in_("door_tag", chunk).execute())
            boxes += len(done.data or [])
        hand_placed = sorted({m["door_tag"] for m in store.manual_detections(document_id)
                              if m.get("door_tag") in set(gone_tags)})
    ids = sorted(gone_ids)
    for start in range(0, len(ids), 200):
        db.table("doors").delete().in_("id", ids[start:start + 200]).execute()
    db.table("schedules").delete().eq("id", schedule_id).execute()

    remembered = True
    try:
        listed = store.removed_schedules(db, document_id)
        # The outline too, so drawing a box on this table later knows it for
        # the one removed even where the box reads its caption differently.
        listed.append({"page": schedule["page"], "title": schedule.get("title") or "",
                       **{k: schedule.get(k) for k in
                          ("box_x0", "box_y0", "box_x1", "box_y1")}})
        db.table("documents").update({"removed_schedules": listed}).eq(
            "id", document_id).execute()
    except Exception as exc:  # noqa: BLE001 - before db/034 has been run
        remembered = False
        log.warning("db: schedule removal not remembered (has db/034 been run?): %s", exc)

    log.info("db: schedule %s removed from %s: %d doors, %d boxes",
             schedule_id, document_id, len(mine), boxes)
    return {"document_id": document_id, "schedule_id": schedule_id,
            "page": schedule["page"], "title": schedule.get("title") or "",
            "doors_removed": len(mine), "boxes_removed": boxes,
            "hand_placed_kept": hand_placed,
            "remembered": remembered}


@router.delete("/documents/{document_id}/removed-schedules")
async def forget_removed_schedules(document_id: str,
                                   _key: str = Depends(require_api_key)):
    """Forget every schedule removed from this set, so the next reading of it
    keeps them all. Nothing comes back until the set is read again."""
    db = _db()
    listed = store.removed_schedules(db, document_id)
    try:
        db.table("documents").update({"removed_schedules": []}).eq(
            "id", document_id).execute()
    except Exception as exc:  # noqa: BLE001 - before db/034 has been run
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Removed schedules are not kept on this server yet.") from exc
    return {"document_id": document_id, "cleared": len(listed)}


@router.delete("/projects/{project_id}")
async def remove_project(
    project_id: str,
    hard: bool = Query(False, description="Destroy the job and everything "
                                          "under it, including its stored "
                                          "files and its spend history."),
    _key: str = Depends(require_api_key),
):
    """Archive a job, or destroy it and everything under it.

    A hard delete also takes the `run_log` rows -- what each read cost and how
    long it took. That is the only record of money actually spent on this job,
    it cannot be reconstructed, and it is usually wanted long after the drawings
    are not. Archive unless you specifically mean to lose it.
    """
    db = _db()
    found = (db.table("projects").select("id, name")
             .eq("id", project_id).execute())
    if not found.data:
        raise HTTPException(status_code=404, detail="No such project.")
    name = found.data[0]["name"]

    if not hard:
        store.set_project_status(project_id, "archived")
        return {"project_id": project_id, "archived": True, "name": name}

    keys = store.stored_keys(project_id)
    store.delete_project(project_id)
    removed = 0
    if keys and files.available():
        for key in keys:
            if await asyncio.to_thread(files.remove, key):
                removed += 1
            await asyncio.to_thread(thumbs.forget, key)
    log.info("db: deleted project %s (%s) and %d file(s)",
             project_id, name, removed)
    return {"project_id": project_id, "deleted": True, "name": name,
            "files_removed": removed, "files_found": len(keys)}


def _stored_rows(db, document_id: str) -> list[DoorRow]:
    """The schedule as it stands now, back in the shape the audit expects.

    `doors_current` keeps the extracted value and publishes every correction
    beside it in `corrected`. The audit reconciles against what a person has
    since fixed, not against what the extractor first read -- so a width
    corrected this morning is the width it goes looking for.
    """
    stored = (db.table("doors_current").select("*")
              .eq("document_id", document_id)
              .order("row_index").execute().data)
    # A set of drawings with no schedule of its own looks for the doors of the
    # set whose schedule lists them -- TRWD Volume II for Volume I's A-601 --
    # and for any it was given by hand besides.
    if not any(r.get("source", "schedule") == "schedule" for r in stored):
        linked = store.schedule_link(document_id)
        if linked:
            own = {r.get("door_tag") for r in stored}
            stored = [r for r in (db.table("doors_current").select("*")
                                  .eq("document_id", linked)
                                  .order("row_index").execute().data)
                      if r.get("door_tag") not in own] + stored
    rows = []
    for row in stored:
        data = {k: v for k, v in row.items()
                if k in DoorRow.model_fields and v is not None}
        for field, value in (row.get("corrected") or {}).items():
            if field in DoorRow.model_fields and value is not None:
                data[field] = value
        rows.append(DoorRow(**data))
    return rows


@router.get("/documents/{document_id}/download-url")
async def document_download_url(
    document_id: str,
    part: str = Query(
        "drawings",
        pattern="^(drawings|source)$",
        description="Which file. 'drawings' is the one a viewer wants and the "
        "default: for a set that arrived as one PDF it is that PDF, and for a "
        "set whose schedule and drawings came separately it is the drawings. "
        "'source' is always the file the document was first read from.",
    ),
    seconds: int = Query(
        0, ge=0, le=3600,
        description="How long the link should last. Defaults to the same "
        "window an upload link gets.",
    ),
    _key: str = Depends(require_api_key),
):
    """A link to the stored PDF itself, for a caller that needs the file back.

    The bytes never pass through this service in either direction. The browser
    PUTs a set straight to storage with a write-only link from `/uploads`, and
    this is the same arrangement pointing the other way -- so a 400 MB set is
    not pulled through the API to be pushed out again, and no credential
    leaves here.

    Worth being clear about what this recovers and what it does not. A re-read
    never costs you the file: the object is named by content hash, so the same
    bytes land on the same key and a revised set lands on a new one, leaving
    the old object where it was. What does cost you the file is deleting the
    document or its project, which removes the object -- and after that there
    is nothing here to sign, which this reports as a 410 rather than handing
    back a link to nothing.

    The link grants whoever holds it read access to that one object until it
    expires, so the window is deliberately short and the caller is expected to
    fetch with it rather than store it.
    """
    if not files.available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="No file store configured.")
    db = _db()
    found = db.table("documents").select("*").eq("id", document_id).execute()
    if not found.data:
        raise HTTPException(status_code=404, detail="No such document.")
    document = found.data[0]

    key = (store.drawings_uri(document) if part == "drawings"
           else document.get("source_uri"))
    if not key:
        raise HTTPException(
            status_code=409,
            detail="That set's file was not kept, so it cannot be handed back. "
                   "Only sets uploaded through /uploads can be.")
    if not files.exists(key):
        raise HTTPException(
            status_code=410,
            detail="That set's file is no longer in storage. It was removed "
                   "when the document or its project was deleted.")

    ttl = seconds or get_settings().upload_url_ttl
    url = await asyncio.to_thread(files.read_url, key, ttl)
    log.info("db: signed a read link for document %s (%s, %ds)",
             document_id, part, ttl)
    return {
        "document_id": document_id,
        "part": part,
        "filename": document.get("filename") or "set.pdf",
        "size_bytes": document.get("size_bytes"),
        "download_url": url,
        "expires_in": ttl,
    }


@router.post("/documents/{document_id}/reread",
             status_code=status.HTTP_201_CREATED)
async def reread_document(
    document_id: str,
    plans: bool = Query(True, description="Also locate the doors on the plans"),
    allow_ai: bool = Query(True, description="Permit the vision fallback tier"),
    ai_read: bool = Query(False, description="Read the door schedule with the "
                          "image reader, as asked -- not only as a fallback"),
    pages: str | None = Query(None, description="Pages to read with ai_read, e.g. 29 or 136,137. Leave out to read the door schedule sheets found in the set."),
    background: bool = Query(False, description="Answer at once with a job id "
                             "and read the set after; poll GET /jobs/{job_id}"),
    _key: str = Depends(require_api_key),
):
    """Read a stored set again, from the file we already hold.

    `from-storage` needs the key the browser uploaded under, which a caller has
    to keep or reconstruct; a document knows its own key, so asking by document
    is the shorter road and the only one available once the upload is weeks in
    the past.

    Everything a person put there survives: corrections keyed on the door
    number, hand-placed boxes, removals, and doors found on the drawing rather
    than in the schedule. What is rebuilt is what was read off the drawing.
    """
    found = store.stored_pdf(document_id)
    if not found:
        raise HTTPException(status_code=404, detail="No such document.")
    key = found.get("source_uri")
    if not key:
        raise HTTPException(
            status_code=409,
            detail="That set's file was not kept, so it cannot be read again. "
                   "Only sets uploaded through /uploads can be.")
    if not files.available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="No file store configured.")
    if not files.exists(key):
        raise HTTPException(
            status_code=410,
            detail="That set's file is no longer in storage, so it cannot be "
                   "read again. Upload it once more.")

    if background:
        job_id = store.create_job(found["project_id"], kind="reread", source_key=key,
                                  filename=found.get("filename"))
        _read_later(job_id, found["project_id"], key,
                    filename=found.get("filename") or "set.pdf",
                    sha256=found.get("sha256") or Path(key).stem, revision=None,
                    plans=plans, allow_ai=allow_ai, ai_read=ai_read,
                    pages=parse_pages(pages))
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED,
                            content={"job_id": job_id, "status": "reading"})

    path = await asyncio.to_thread(files.fetch, key)
    try:
        return await _read_and_store(
            found["project_id"], path,
            filename=found.get("filename") or "set.pdf",
            sha256=found.get("sha256") or Path(key).stem,
            size_bytes=found.get("size_bytes") or files.size_of(key),
            revision=None, source_uri=key, plans=plans, allow_ai=allow_ai,
            ai_read=ai_read, pages=parse_pages(pages))
    finally:
        files.discard(path)


@router.get("/projects/{project_id}/export")
async def export_project(project_id: str,
                         _key: str = Depends(require_api_key)):
    """Every door and detection in a job, in one call.

    A nightly sweep otherwise pages projects, then documents, then each
    document -- about a hundred requests for forty-odd projects, against a
    service that serves one request per instance at a time.
    """
    db = _db()
    docs = (db.table("documents").select("*")
            .eq("project_id", project_id).eq("status", "active")
            .order("created_at", desc=True).execute().data)
    out = []
    for doc in docs:
        doors = (db.table("doors_current").select("*")
                 .eq("document_id", doc["id"]).order("row_index")
                 .execute().data)
        sheets = (db.table("sheets").select("*")
                  .eq("document_id", doc["id"]).order("page").execute().data)
        dets = (db.table("detections").select("*")
                .eq("document_id", doc["id"]).execute().data)
        page_id = {s["page"]: s["id"] for s in sheets}
        placed = [
            {**row, "source": "manual", "is_primary": True,
             "sheet_id": page_id.get(row["page"]), "also_on": [],
             "tag_x0": None, "tag_y0": None, "tag_x1": None, "tag_y1": None,
             "tag_shape": None}
            for row in store.manual_detections(doc["id"])
        ]
        # Every door says which building it is in. A job of several buildings
        # numbers each the same way -- door 01 in all of them -- and this is
        # the one list where they meet.
        #
        # A set for one building says so once, for all its doors. A set
        # holding several says it per door, in the sub-headings of its
        # schedule -- TRWD's one schedule lists "RC1 - ELECTRICAL BUILDING"
        # and "CC1 ELECTRICAL BUILDING" -- which are each door's level. A
        # building a person gave the set, even an empty one, stands.
        named = doc.get("building") or ""
        by_person = bool(doc.get("building_by_person"))
        for door in doors:
            door["building"] = (named if named or by_person
                                else building_label.from_level(door.get("level") or ""))
        out.append({
            "document": doc, "doors": doors, "sheets": sheets,
            "detections": markers.add(
                _name_the_counted_sheet(dets + placed, sheets), sheets)})
    return {"project_id": project_id, "documents": out}


class PlansFile(BaseModel):
    """The drawings, when they came as a file of their own."""

    key: str = Field(description="The key returned by /uploads, now uploaded")


@router.post("/documents/{document_id}/plans", status_code=status.HTTP_201_CREATED)
async def attach_plans(
    document_id: str,
    body: PlansFile,
    detect: bool = Query(False, description="Also find doors as shapes with "
                                            "the vision model. This is the "
                                            "only part that costs money."),
    budget_usd: float | None = Query(None, gt=0,
                                     description="Ceiling for this request"),
    _key: str = Depends(require_api_key),
):
    """Give a document its drawings, when they arrived as a second file.

    Plenty of jobs do not ship one PDF: the schedule comes as `Door
    Schedule.pdf` and the drawings as `Architectural.pdf`, or the schedule is
    one sheet pulled out of a set too big to send. Read the schedule first with
    `from-storage?plans=false`, upload the drawings through `/uploads`, then
    call this with that key.

    The doors located are the ones already stored against this document, so
    this cannot disagree with the table on screen -- and a correction made in
    between is the number it goes looking for.

    One document, two files, rather than two documents. `save_audit` hangs
    sheets and detections on a single document, so storing the drawings as
    their own document would leave the schedule on one row and the door
    locations on another, and every screen would have to join them. A takeoff
    is one thing; it may simply have arrived in two envelopes.

    Repeatable: sending a new key replaces the drawings and re-locates every
    door on them, which is what an addendum to the plans needs.
    """
    if not files.available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="No file store configured.")
    db = _db()
    found = store.stored_pdf(document_id)
    if not found:
        raise HTTPException(status_code=404, detail="No such document.")
    if not body.key.startswith(f"{found['project_id']}/"):
        raise HTTPException(
            status_code=400,
            detail="That key does not belong to this document's project.")
    if not files.exists(body.key):
        raise HTTPException(status_code=404,
                            detail="Nothing has been uploaded under that key.")

    rows = _stored_rows(db, document_id)
    if not rows:
        raise HTTPException(
            status_code=422,
            detail="That document has no doors stored, so there is nothing to "
                   "locate. Read the schedule first.")

    skip = removed_pages.pages(document_id)
    path = await asyncio.to_thread(files.fetch, body.key)
    try:
        result = await in_worker(audit(path, rows=rows, detect=detect,
                                       budget_usd=budget_usd,
                                       skip_pages=skip or None))
    except NotAPdfError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AiUpstreamError as exc:
        log.error("ai upstream failed: %s", exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"AI provider error: {exc}") from exc
    finally:
        files.discard(path)

    # Remembered only once the drawings have been read, so a file that turns
    # out not to be a PDF does not leave the document pointing at it.
    store.set_plans_uri(document_id, body.key)
    # New drawings are a new key, so their thumbnails are a new set.
    thumbs.after_new_drawings(body.key)
    saved = store.save_audit(document_id, result)
    return {"document_id": document_id, "plans_key": body.key,
            "doors": len(rows),
            "located_on_plans": len(result.located),
            "not_on_plans": len(result.not_on_plans),
            "sheets_scanned": len(result.floor_plans),
            "duration_ms": result.duration_ms,
            "stored": saved, "warnings": result.warnings,
            "unread": [u.model_dump() for u in result.unread],
            "coverage_note": result.coverage_note}


@router.post("/documents/{document_id}/audit")
async def audit_document(
    document_id: str,
    detect: bool = Query(False, description="Also find doors as shapes with "
                                            "the vision model. This is the "
                                            "only part that costs money."),
    budget_usd: float | None = Query(None, gt=0,
                                     description="Ceiling for this request"),
    background: bool = Query(False, description="Answer at once with a plan "
                             "job id and locate the doors after; poll GET "
                             "/jobs/{job_id} or read plan_status on the "
                             "document"),
    _key: str = Depends(require_api_key),
):
    """Locate a stored schedule's doors on the plans, as a separate call.

    With `background=true` the call answers at once with a plan job, and the
    pass runs for as long as the set needs. A pass already running for this
    document is returned rather than started twice.

    Reading the table is steady at about ten seconds whatever the set; locating
    the doors runs from thirty seconds to over two minutes and is what the wait
    is actually made of. Uploading with `plans=false` and calling this after
    puts the schedule on screen as soon as it exists, instead of holding it back
    for the slower half.

    The schedule is not read again. The stored rows are what get located, so
    this cannot disagree with the table already on screen -- and a correction
    made in between is the number it goes looking for.
    """
    db = _db()
    found = store.stored_pdf(document_id)
    if not found:
        raise HTTPException(status_code=404, detail="No such document.")
    # The drawings, which are a second file on a set whose schedule arrived
    # separately -- see POST /documents/{id}/plans.
    key = store.drawings_uri(found)
    if not key:
        raise HTTPException(
            status_code=409,
            detail="That set's file was not kept, so its plans cannot be read. "
                   "Only sets uploaded through /uploads can be audited later.")
    if not files.available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="No file store configured.")

    rows = _stored_rows(db, document_id)
    if not rows:
        raise HTTPException(
            status_code=422,
            detail="That document has no doors stored, so there is nothing to "
                   "locate. Read the schedule first.")

    pages = (db.table("schedules").select("page")
             .eq("document_id", document_id).order("page").execute().data)
    schedule_page = pages[0]["page"] if pages else None

    if background:
        running = store.latest_job(document_id, "plan")
        # Waiting in the queue (db/042) counts as running: asking again while
        # the set waits its turn must not queue a second pass behind it.
        if running and running["status"] in ("reading", "queued"):
            return JSONResponse(status_code=status.HTTP_202_ACCEPTED,
                                content={"job_id": running["id"],
                                         "status": running["status"]})
        job_id = _plan_job(found["project_id"], document_id, key)
        _plan_pass_later(document_id, None, rows, schedule_page, job_id, key=key,
                         detect=detect, budget_usd=budget_usd)
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED,
                            content={"job_id": job_id, "status": "reading"})

    skip = removed_pages.pages(document_id)
    path = await asyncio.to_thread(files.fetch, key)
    try:
        result = await in_worker(audit(
            path, rows=rows, detect=detect, budget_usd=budget_usd,
            schedule_page=pages[0]["page"] if pages else None,
            skip_pages=skip or None))
    except NotAPdfError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        files.discard(path)

    # The audit is worth returning even when it could not be written down --
    # the caller asked where the doors are, and a storage failure is not an
    # answer to that question.
    saved = store.save_audit(document_id, result)
    return {"document_id": document_id, "doors": len(rows),
            "located_on_plans": len(result.located),
            "not_on_plans": len(result.not_on_plans),
            "sheets_scanned": len(result.floor_plans),
            "duration_ms": result.duration_ms,
            "stored": saved, "warnings": result.warnings,
            "unread": [u.model_dump() for u in result.unread],
            "coverage_note": result.coverage_note}


# Per request, so one click cannot run up the bill.
_MAX_REPROCESS_PAGES = 10
_MAX_REPROCESS_DOORS = 50


class Reprocess(BaseModel):
    """What a person wants read again on the plans: where to look, what to look
    for, or both. At least one."""

    pages: list[int] = Field(
        default_factory=list,
        description="Sheets to look on, as page numbers in the drawing set. "
        "Each is read whole, in place of the sheets the pass chose itself.")
    doors: list[str] = Field(
        default_factory=list,
        description="Door numbers to look for. Only these are replaced; every "
        "other door stays as it is. With `pages`, they are looked for on "
        "those sheets only.")
    regions: list[UnreadRegion] = Field(
        default_factory=list,
        description="Parts of sheets to read, as a plan pass listed them under "
        "`unread` -- the rest of a sheet it could not finish. Only these parts "
        "are read, and only the doors inside them are replaced. Their sheets "
        "are read even if `pages` does not name them.")


@router.post("/documents/{document_id}/reprocess",
             status_code=status.HTTP_202_ACCEPTED)
async def reprocess_document(
    document_id: str,
    body: Reprocess,
    budget_usd: float | None = Query(None, gt=0,
                                     description="Ceiling for this request"),
    _key: str = Depends(require_api_key),
):
    """Read chosen sheets, chosen doors, or chosen doors on chosen sheets again
    with the vision model, and replace only what was asked about.

    Sheets only: every door on them is redone. Doors only: those doors are
    redone wherever the set's own pass finds them. Both: those doors, on those
    sheets. A door a person placed by hand keeps its box, and one they removed
    stays removed.

    Always a job: answers at once with a plan job id; poll GET /jobs/{job_id}.
    Asked while another plan read on the set is running, it waits its turn.
    """
    regions = [r for r in body.regions
               if 0 <= r.x0 < r.x1 <= 1 and 0 <= r.y0 < r.y1 <= 1]
    if len(regions) != len(body.regions):
        raise HTTPException(
            status_code=422,
            detail="A region is a rectangle inside its page, as fractions from 0 to 1.")
    pages = sorted(set(body.pages) | {r.page for r in regions})
    doors = list(dict.fromkeys(t.strip() for t in body.doors if t and t.strip()))
    if not pages and not doors:
        raise HTTPException(status_code=422,
                            detail="Name at least one sheet or one door to reprocess.")
    if any(p < 1 for p in pages):
        raise HTTPException(status_code=422, detail="Page numbers start at 1.")
    if len(pages) > _MAX_REPROCESS_PAGES:
        raise HTTPException(
            status_code=422,
            detail=f"Reprocess up to {_MAX_REPROCESS_PAGES} sheets at a time.")
    if len(doors) > _MAX_REPROCESS_DOORS:
        raise HTTPException(
            status_code=422,
            detail=f"Reprocess up to {_MAX_REPROCESS_DOORS} doors at a time.")
    if not get_settings().ai_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Image reading is not set up on this server.")

    db = _db()
    found = store.stored_pdf(document_id)
    if not found:
        raise HTTPException(status_code=404, detail="No such document.")
    key = store.drawings_uri(found)
    if not key:
        raise HTTPException(
            status_code=409,
            detail="That set's file was not kept, so its plans cannot be read. "
                   "Only sets uploaded through /uploads can be reprocessed.")
    if not files.available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="No file store configured.")
    # The page count is the schedule file's. Where the drawings came as a
    # second file it says nothing about them, and the pass drops a page the
    # drawings do not have.
    if pages and not found.get("plans_uri"):
        counted = (db.table("documents").select("page_count")
                   .eq("id", document_id).execute().data)
        page_count = counted[0].get("page_count") if counted else None
        beyond = [p for p in pages if page_count and p > page_count]
        if beyond:
            raise HTTPException(
                status_code=422,
                detail=f"This set has {page_count} pages; there is no page "
                       f"{', '.join(map(str, beyond))}.")

    gone = sorted(set(pages) & removed_pages.pages(document_id))
    if gone:
        raise HTTPException(status_code=409, detail=_removed_detail(gone))

    rows = _stored_rows(db, document_id)
    if not rows:
        raise HTTPException(
            status_code=422,
            detail="That document has no doors stored, so there is nothing to "
                   "locate. Read the schedule first.")
    known = {r.door_tag for r in rows if r.door_tag}
    unknown = [t for t in doors if t not in known]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"Not in this schedule: {', '.join(unknown)}.")

    stored_pages = (db.table("schedules").select("page")
                    .eq("document_id", document_id).order("page").execute().data)
    schedule_page = stored_pages[0]["page"] if stored_pages else None

    job_id = _plan_job(found["project_id"], document_id, key)
    _plan_pass_later(document_id, None, rows, schedule_page, job_id, key=key,
                     detect=True, budget_usd=budget_usd,
                     pages=pages or None, doors=set(doors) or None,
                     regions=[r.model_dump() for r in regions] or None)
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED,
                        content={"job_id": job_id, "status": "reading",
                                 "pages": pages, "doors": doors})


class NewDetection(BaseModel):
    """A door an estimator boxed on the drawing."""

    sheet_id: str = Field(description="Which sheet, from GET /documents/{id}")
    door_tag: str | None = Field(
        None,
        description="The schedule number, if this opening has one. Leave it "
        "out for a door the schedule never carried -- that is the valuable "
        "case, and a door row is created for it so the takeoff can price it.")
    x0: float = Field(ge=0, le=1)
    y0: float = Field(ge=0, le=1)
    x1: float = Field(ge=0, le=1)
    y1: float = Field(ge=0, le=1)
    kind: str | None = Field(None, description="single_swing, sliding, ...")
    swing: str | None = None
    note: str | None = None


# What a person may call a door, as a closed list.
#
# `opening_no_door` is deliberately absent. A cased opening with nothing hung
# in it is not a door somebody reclassifies -- it is a box they delete, and
# deleting already records the removal so the next audit does not restore it.
# Our own detector still reports it; this governs only what a person may set.
DoorKind = Literal["single_swing", "double_swing", "sliding", "pocket"]
DoorSwing = Literal["left", "right"]


class MoveDetection(BaseModel):
    """A change to one box. Every field optional, and at least one required.

    The position and the classification are corrected for different reasons and
    usually not together: a box on a door's printed number is in the wrong
    place but rightly called a swing, while a slider the reader read as
    "unknown" is in exactly the right place and wrongly named. Requiring the
    coordinates in order to fix the type made the second correction impossible
    without restating the first."""

    x0: float | None = Field(None, ge=0, le=1)
    y0: float | None = Field(None, ge=0, le=1)
    x1: float | None = Field(None, ge=0, le=1)
    y1: float | None = Field(None, ge=0, le=1)
    door_tag: str | None = Field(
        None,
        description="Name a box after drawing it. The natural order for "
        "marking up a plan is to draw the opening and then read its number "
        "off the drawing, so this has to be settable afterwards and not only "
        "at creation. A number the schedule does not carry creates its door "
        "row, exactly as placing a tagged box does.")
    kind: DoorKind | None = None
    swing: DoorSwing | None = None
    note: str | None = None


def _page_of(db, document_id: str, sheet_id: str) -> int:
    """A sheet's page number, which is what manual rows key on.

    Callers hold sheet ids because that is what the read endpoint gives them,
    but `save_audit` rebuilds `sheets` with new ids on every run. Storing the
    page instead is what lets a hand-placed box outlive the next audit.
    """
    found = (db.table("sheets").select("page")
             .eq("id", sheet_id).eq("document_id", document_id).execute())
    if not found.data:
        raise HTTPException(status_code=404,
                            detail="That sheet is not in this document.")
    return found.data[0]["page"]


def _as_detection(db, row: dict, *, converted: bool) -> dict:
    """A hand-placed box in the shape a read returns.

    `manual_detections` keys on the page, because sheet ids are rebuilt by
    every audit. A caller holds sheet ids, so the page is resolved back here --
    and the full record is returned rather than the stored row, so a client
    that replaces its copy rather than merging cannot lose the detection off
    its sheet.
    """
    sheet = (db.table("sheets").select("id")
             .eq("document_id", row["document_id"])
             .eq("page", row["page"]).execute())
    return {
        **row,
        "sheet_id": sheet.data[0]["id"] if sheet.data else None,
        "source": "manual",
        "is_primary": True,
        "also_on": [],
        "converted": converted,
        "arc_kept": bool(row.get("radius")),
    }


def _as_derived(db, row: dict) -> dict:
    """A detected box in the shape a read returns, for a PATCH that left it a
    detected box -- page included, as `_as_detection` gives a placed one."""
    sheet = (db.table("sheets").select("page").eq("id", row["sheet_id"]).execute())
    return {
        **row,
        "page": sheet.data[0]["page"] if sheet.data else None,
        "converted": False,
        "arc_kept": bool(row.get("radius")),
    }


def _drop_orphan_plan_door(db, document_id: str, tag: str | None) -> bool:
    """Remove a door that exists only because somebody drew a box, once the
    last box for it is gone. True if it was removed.

    A door read from a schedule stays whatever happens on the plan -- the
    schedule is the record and it still says the door exists. A door with
    `source: 'plan'` has no such backing: it exists because a person marked an
    opening, so when every mark for it is gone the door is too.

    Without this a deleted box left a door in the schedule that appears on no
    drawing, and nothing could clear it -- worse since plan doors began
    surviving re-reads, which made the stranded row permanent.
    """
    if not tag:
        return False
    door = (db.table("doors").select("id,source")
            .eq("document_id", document_id).eq("door_tag", tag).execute())
    if not door.data or door.data[0].get("source") != "plan":
        return False
    for table in ("detections", "manual_detections"):
        left = (db.table(table).select("id")
                .eq("document_id", document_id).eq("door_tag", tag).execute())
        if left.data:
            return False
    db.table("doors").delete().eq("id", door.data[0]["id"]).execute()
    log.info("db: door %s removed -- its last box on the plan is gone", tag)
    return True


def _ensure_door(db, org_id: str, document_id: str, tag: str | None) -> bool:
    """A door row for this number, if the schedule has none. True if created.

    An opening drawn but never scheduled is the most useful thing a takeoff
    surfaces, so naming a box after the fact has to create its door just as
    placing a named one does -- otherwise the same action gives a different
    result depending on the order the user did it in.
    """
    if not tag:
        return False
    known = (db.table("doors").select("id")
             .eq("document_id", document_id).eq("door_tag", tag).execute())
    if known.data:
        return False
    last = (db.table("doors").select("row_index")
            .eq("document_id", document_id)
            .order("row_index", desc=True).limit(1).execute())
    db.table("doors").insert({
        "org_id": org_id, "document_id": document_id, "door_tag": tag,
        "source": "plan", "extra": {},
        "row_index": (last.data[0]["row_index"] + 1) if last.data else 0,
    }).execute()
    log.info("db: door %s created from a box named by hand", tag)
    return True


@router.post("/documents/{document_id}/detections",
             status_code=status.HTTP_201_CREATED)
async def place_detection(document_id: str, body: NewDetection,
                          caller: Caller = Depends(require_caller)):
    """Record a door the plan pass missed.

    If the number is not in the schedule -- or no number is given at all -- a
    door row is created for it, marked `source: 'plan'`. An opening drawn but
    never scheduled is the most useful thing a takeoff can surface, and
    refusing it would discard exactly what the estimator just found.
    """
    db = _db()
    found = db.table("documents").select("org_id").eq(
        "id", document_id).execute()
    if not found.data:
        raise HTTPException(status_code=404, detail="No such document.")
    org_id = found.data[0]["org_id"]
    page = _page_of(db, document_id, body.sheet_id)
    if page in removed_pages.pages(document_id, db):
        raise HTTPException(status_code=409, detail=_removed_detail([page]))

    created_door = False
    if body.door_tag:
        known = (db.table("doors").select("id")
                 .eq("document_id", document_id)
                 .eq("door_tag", body.door_tag).execute())
        if not known.data:
            last = (db.table("doors").select("row_index")
                    .eq("document_id", document_id)
                    .order("row_index", desc=True).limit(1).execute())
            db.table("doors").insert({
                "org_id": org_id, "document_id": document_id,
                "door_tag": body.door_tag, "source": "plan",
                "row_index": (last.data[0]["row_index"] + 1
                              if last.data else 0),
                "extra": {},
            }).execute()
            created_door = True

    made = db.table("manual_detections").insert({
        "org_id": org_id, "document_id": document_id, "page": page,
        "door_tag": body.door_tag, "x0": body.x0, "y0": body.y0,
        "x1": body.x1, "y1": body.y1, "kind": body.kind,
        "swing": body.swing, "note": body.note,
        "created_by": caller.user_id,
    }).execute()
    log.info("db: door boxed by hand on page %d of %s%s",
             page, document_id, " (new door row)" if created_door else "")
    return {**made.data[0], "source": "manual",
            "sheet_id": body.sheet_id, "door_created": created_door}


# Two page-fraction coordinates closer than this are the same place: about a
# third of a point on a 36-inch sheet, far under anything a hand can drag.
_SAME_SPOT = 1e-4
# Where a door's number is printed, as stored beside the box.
_TAG_FIELDS = ("tag_x0", "tag_y0", "tag_x1", "tag_y1", "tag_shape")


@router.patch("/detections/{detection_id}")
async def move_detection(detection_id: str, body: MoveDetection,
                         caller: Caller = Depends(require_caller)):
    """Move or resize a box, whoever put it there.

    A box the reader placed from a door's number is a guess: the number is
    printed beside an opening, not on it, so the box lands near the door rather
    than over it. Correcting that is ordinary work, and it used to take two
    calls -- delete the wrong one, place a right one -- with the user expected
    to know that a derived box cannot be moved.

    So moving a derived box converts it: a hand-placed box is recorded at the
    new position, the original is remembered as removed so the next audit does
    not put it back, and the derived row goes. One call, and the correction
    survives every re-read. Its tag position goes with it -- the box says where
    the door is, not where its number is printed -- and the new id is stable.

    Only a move, a renumbering or a note converts. A type change (`kind`,
    `swing`) updates the detected box in place: same id, source, tag position
    and swing arc, and the type carried onto the same door by the next re-read.
    Coordinates equal to the box's own, within `_SAME_SPOT`, are no move; a
    patch that changes nothing returns the box as it is. Converting on every
    patch is what turned 196 detected boxes into hand-placed ones that had not
    moved, each losing its tag position.

    A measured box can be moved too. The arc it came from stays on the drawing
    and is not edited -- what moves is our claim about where the door is, which
    is the thing a person is entitled to overrule.
    """
    db = _db()
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    if not patch:
        raise HTTPException(status_code=422, detail="Nothing to change.")

    mine = (db.table("manual_detections").select("*")
            .eq("id", detection_id).execute())
    if mine.data:
        if patch.get("door_tag"):
            _ensure_door(db, mine.data[0]["org_id"],
                         mine.data[0]["document_id"], patch["door_tag"])
        done = (db.table("manual_detections").update(patch)
                .eq("id", detection_id).execute())
        return _as_detection(db, done.data[0], converted=False)

    # Not a hand-placed box, so it is one we derived.
    found = (db.table("detections").select("*")
             .eq("id", detection_id).execute())
    if not found.data:
        raise HTTPException(status_code=404, detail="No such detection.")
    det = found.data[0]

    # Coordinates the same as the box's own are no move: page fractions
    # come back from a browser rounded, so compared within a tolerance.
    moved = any(k in patch and abs(patch[k] - (det.get(k) or 0.0)) > _SAME_SPOT
                for k in ("x0", "y0", "x1", "y1"))
    if not moved:
        for k in ("x0", "y0", "x1", "y1"):
            patch.pop(k, None)

    if not moved and not patch:
        # Nothing changed. Converting here is what turned 196 detected boxes
        # into hand-placed ones that had not moved at all.
        return _as_derived(db, det)

    if not moved and set(patch) <= {"kind", "swing"}:
        # A type change. It says what the door is, not where -- so the box,
        # its id, its source, its tag position and its swing arc all stay.
        # The flag carries the type across the next re-read, which rebuilds
        # every detection: that, and only that, is what converting the box
        # used to protect.
        change = {**patch, "kind_by_hand": True}
        try:
            done = (db.table("detections").update(change)
                    .eq("id", detection_id).execute())
        except Exception as exc:  # noqa: BLE001 - before db/032 has been run
            log.warning("db: kind_by_hand not stored (has db/032 been run?): %s", exc)
            done = (db.table("detections").update(patch)
                    .eq("id", detection_id).execute())
        log.info("db: detection %s retyped in place", detection_id)
        return _as_derived(db, done.data[0])

    # A real move, a renumbering or a note: the box becomes a person's.
    sheet = (db.table("sheets").select("page")
             .eq("id", det["sheet_id"]).execute())
    page = sheet.data[0]["page"] if sheet.data else 0

    db.table("detection_tombstones").insert({
        "org_id": det["org_id"], "document_id": det["document_id"],
        "page": page, "door_tag": det.get("door_tag"),
        "x0": det["x0"], "y0": det["y0"], "x1": det["x1"], "y1": det["y1"],
        "reason": "moved by hand", "created_by": caller.user_id,
    }).execute()

    box = {
        "x0": patch.get("x0", det["x0"]), "y0": patch.get("y0", det["y0"]),
        "x1": patch.get("x1", det["x1"]), "y1": patch.get("y1", det["y1"]),
    }
    row = {
        "org_id": det["org_id"], "document_id": det["document_id"],
        "page": page,
        "door_tag": patch.get("door_tag", det.get("door_tag")), **box,
        "kind": patch.get("kind", det.get("kind")),
        "swing": patch.get("swing", det.get("swing")),
        "note": patch.get("note"), "created_by": caller.user_id,
    }
    if det.get("radius"):
        # The swing moves with its box. Dragging says the position is wrong,
        # not the measurement -- so the radius and the angles are untouched and
        # only the hinge shifts, by exactly as far as the box did.
        #
        # The shift is computed in page points, because the box is stored as
        # fractions of the page and the hinge is not.
        sizes = (db.table("sheets").select("width_pt,height_pt")
                 .eq("document_id", det["document_id"]).eq("page", page)
                 .execute())
        width = (sizes.data[0].get("width_pt") if sizes.data else None) or 0.0
        height = (sizes.data[0].get("height_pt") if sizes.data else None) or 0.0
        row.update({
            "hinge_x": det["hinge_x"] + (box["x0"] - det["x0"]) * width,
            "hinge_y": det["hinge_y"] + (box["y0"] - det["y0"]) * height,
            "radius": det["radius"], "start_deg": det.get("start_deg"),
            "end_deg": det.get("end_deg"), "from_measured": True,
        })
    # Where the number is printed is not where the door is. Moving the box
    # corrects the second and says nothing of the first, so the tag position
    # goes with it -- unless the door was renumbered, when the printed number
    # beside it is some other door's.
    renumbered = patch.get("door_tag") not in (None, det.get("door_tag"))
    tag = {} if renumbered else {k: det.get(k) for k in _TAG_FIELDS
                                 if det.get(k) is not None}
    _ensure_door(db, det["org_id"], det["document_id"], row.get("door_tag"))
    try:
        made = db.table("manual_detections").insert({**row, **tag}).execute()
    except Exception as exc:  # noqa: BLE001 - before db/032 has been run
        if not tag:
            raise
        log.warning("db: tag position not kept on the moved box "
                    "(has db/032 been run?): %s", exc)
        made = db.table("manual_detections").insert(row).execute()
    db.table("detections").delete().eq("id", detection_id).execute()

    log.info("db: detection %s moved by hand and recorded as replaced",
             detection_id)
    return _as_detection(db, made.data[0], converted=True)


@router.delete("/detections/{detection_id}")
async def remove_detection(detection_id: str,
                           reason: str | None = Query(None),
                           caller: Caller = Depends(require_caller)):
    """Remove a box.

    A hand-placed one is simply deleted -- nothing regenerates it. A measured
    one is recorded as removed instead, because the geometry pass is
    deterministic: the same drawing yields the same box every run, so without
    a record the next audit puts it straight back.
    """
    db = _db()
    mine = (db.table("manual_detections").select("*")
            .eq("id", detection_id).execute())
    if mine.data:
        db.table("manual_detections").delete().eq("id", detection_id).execute()
        gone = _drop_orphan_plan_door(db, mine.data[0]["document_id"],
                                      mine.data[0].get("door_tag"))
        return {"detection_id": detection_id, "deleted": True,
                "tombstoned": False, "door_deleted": gone}

    found = (db.table("detections").select("*")
             .eq("id", detection_id).execute())
    if not found.data:
        raise HTTPException(status_code=404, detail="No such detection.")
    det = found.data[0]

    sheet = (db.table("sheets").select("page")
             .eq("id", det["sheet_id"]).execute())
    db.table("detection_tombstones").insert({
        "org_id": det["org_id"], "document_id": det["document_id"],
        "page": sheet.data[0]["page"] if sheet.data else 0,
        "door_tag": det.get("door_tag"),
        "x0": det["x0"], "y0": det["y0"], "x1": det["x1"], "y1": det["y1"],
        "reason": reason,
        "created_by": caller.user_id,
    }).execute()
    db.table("detections").delete().eq("id", detection_id).execute()
    gone = _drop_orphan_plan_door(db, det["document_id"], det.get("door_tag"))
    log.info("db: detection %s removed and recorded", detection_id)
    return {"detection_id": detection_id, "deleted": True,
            "tombstoned": True, "door_deleted": gone}


@router.delete("/documents/{document_id}/suppressions")
async def clear_suppressions(document_id: str,
                             _key: str = Depends(require_api_key)):
    """Forget every removal, so the next audit reports what it actually finds.

    Deliberately its own call rather than something `?detect=true` does. A
    fresh pass does not make an old removal wrong: `detect=true` adds a vision
    pass, it does not change the geometry that produced the box in the first
    place. Clearing should be a decision, not a side effect.
    """
    db = _db()
    done = (db.table("detection_tombstones").delete()
            .eq("document_id", document_id).execute())
    return {"document_id": document_id, "cleared": len(done.data)}


@router.post("/documents/{document_id}/restore")
async def restore_document(document_id: str,
                           _key: str = Depends(require_api_key)):
    """Put an archived drawing set back. Nothing was lost, so nothing re-runs."""
    _db()
    if not store.set_document_status(document_id, "active"):
        raise HTTPException(status_code=404, detail="No such document.")
    return {"document_id": document_id, "archived": False}


@router.post("/projects/{project_id}/restore")
async def restore_project(project_id: str,
                          _key: str = Depends(require_api_key)):
    """Put an archived job back, documents included."""
    _db()
    if not store.set_project_status(project_id, "active"):
        raise HTTPException(status_code=404, detail="No such project.")
    return {"project_id": project_id, "archived": False}


@router.post("/documents/{document_id}/corrections",
             status_code=status.HTTP_201_CREATED)
async def correct(document_id: str, body: Correction,
                  caller: Caller = Depends(require_caller)):
    """Record that a person changed a value.

    The extracted value is never overwritten. `was` and `now` both stay, because
    the question asked later is not what the number is -- it is who changed it,
    and when.
    """
    db = _db()
    found = db.table("documents").select("org_id").eq("id", document_id).execute()
    if not found.data:
        raise HTTPException(status_code=404, detail="No such document.")

    door = (db.table("doors").select(body.field)
            .eq("document_id", document_id).eq("door_tag", body.door_tag)
            .execute())
    if not door.data:
        raise HTTPException(
            status_code=404,
            detail=f"Door {body.door_tag} is not in this document.")

    row = {
        "org_id": found.data[0]["org_id"],
        "document_id": document_id,
        "door_tag": body.door_tag,
        "field": body.field,
        "was": door.data[0].get(body.field),
        "now": body.value,
        "note": body.note,
        "created_by": caller.user_id,
    }
    made = db.table("corrections").insert(row).execute()
    log.info("db: %s on door %s changed to %r",
             body.field, body.door_tag, body.value)
    return made.data[0]


class BulkCorrection(BaseModel):
    """One value, applied to many doors at once.

    A building has one standard partition and a handful of variants, so the
    common edit is "these fifty doors are all wall type 2C". Sent one at a time
    that is fifty requests, fifty round trips, and a half-applied change if the
    connection drops in the middle.
    """

    field: CorrectableField
    value: str
    door_tags: list[str] = Field(
        min_length=1, max_length=500,
        description="Which doors. Numbers not in this document are reported "
        "back rather than silently ignored -- a typo in a pasted list should "
        "be visible, not absorbed.")
    note: str | None = None


@router.post("/documents/{document_id}/corrections/bulk",
             status_code=status.HTTP_201_CREATED)
async def correct_many(document_id: str, body: BulkCorrection,
                       caller: Caller = Depends(require_caller)):
    """Apply one correction to many doors in a single call.

    Same record as correcting them one by one: the extracted value is kept
    beside the new one, the edit is keyed on the door number, and it survives
    every re-read. This only spares the caller the round trips.
    """
    db = _db()
    found = db.table("documents").select("org_id").eq(
        "id", document_id).execute()
    if not found.data:
        raise HTTPException(status_code=404, detail="No such document.")
    org_id = found.data[0]["org_id"]

    wanted = list(dict.fromkeys(t for t in body.door_tags if t.strip()))
    known = (db.table("doors").select(f"door_tag,{body.field}")
             .eq("document_id", document_id).execute())
    was = {r["door_tag"]: r.get(body.field) for r in known.data
           if r.get("door_tag")}

    rows = [{
        "org_id": org_id, "document_id": document_id, "door_tag": tag,
        "field": body.field, "was": was.get(tag), "now": body.value,
        "note": body.note, "created_by": caller.user_id,
    } for tag in wanted if tag in was]
    missing = [tag for tag in wanted if tag not in was]

    if rows:
        _insert_rows("corrections", rows)
    log.info("db: %s set to %r on %d door(s)%s", body.field, body.value,
             len(rows), f", {len(missing)} unknown" if missing else "")
    return {"applied": len(rows), "field": body.field, "value": body.value,
            "not_in_document": missing}


@router.get("/documents/{document_id}/history")
async def history(document_id: str, _key: str = Depends(require_api_key)):
    """Every read of this document, and what each one found.

    The reason runs are logged at all: two rows here, with different
    `app_version`s and different `swings_measured`, is how a change is shown to
    have helped or hurt without anyone re-running six projects by hand.
    """
    return (_db().table("run_log").select("*")
            .eq("document_id", document_id)
            .order("created_at", desc=True).execute().data)
