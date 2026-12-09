"""Writing a takeoff down, and reading it back.

The backend is the only writer. What the extractor found is a record of what was
on the drawing, and a record nobody can edit from a browser is the only kind
worth keeping -- see `corrections` for the part a person *is* allowed to change.

Two rules run through this file:

  storing must never break a takeoff   every write is best-effort. A database
                                       that is down, full or misconfigured
                                       costs you the memory of a run, not the
                                       run. The caller still gets its answer.

  re-reading replaces, never adds      a document has one set of doors. Reading
                                       it again after the extractor improves
                                       replaces them, so "which of these is the
                                       door?" always has one answer.
"""

from __future__ import annotations

import hashlib
import logging
import math
from collections import Counter
from typing import Any

from app.config import get_settings
from app.db.client import NoDatabase, client
from app.schemas import ExtractionResult, PlanAudit

log = logging.getLogger(__name__)

# Rows per insert. PostgREST takes a list in one call; a few hundred keeps the
# request from growing large enough to be rejected on a big set.
_BATCH = 500


def digest(data: bytes) -> str:
    """A file's identity. The same set arrives under a new name every week."""
    return hashlib.sha256(data).hexdigest()


def digest_path(path) -> tuple[str, int]:
    """The same, read from disk in blocks. Returns (sha256, size).

    Uploads are streamed to a temp file precisely so a 500 MB set is never held
    in memory; hashing it by reading it back in one go would undo that.
    """
    total = 0
    running = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(1024 * 1024):
            running.update(block)
            total += len(block)
    return running.hexdigest(), total


# --------------------------------------------------------------------------- #
# organisation and project
# --------------------------------------------------------------------------- #

def ensure_org(name: str) -> str:
    """The organisation, created if this is the first time it is mentioned."""
    db = client()
    found = db.table("organisations").select("id").eq("name", name).execute()
    if found.data:
        return found.data[0]["id"]
    made = db.table("organisations").insert({"name": name}).execute()
    log.info("db: created organisation %r", name)
    return made.data[0]["id"]


def ensure_project(org_id: str, name: str, code: str | None = None,
                   created_by: str | None = None) -> str:
    """The job, created if new. Named by a person, so matched by name."""
    db = client()
    found = (db.table("projects").select("id")
             .eq("org_id", org_id).eq("name", name).execute())
    if found.data:
        return found.data[0]["id"]
    row = {"org_id": org_id, "name": name}
    if code:
        row["code"] = code
    if created_by:
        row["created_by"] = created_by
    made = db.table("projects").insert(row).execute()
    log.info("db: created project %r", name)
    return made.data[0]["id"]


def find_document(project_id: str, sha256: str) -> dict[str, Any] | None:
    """This exact file in this job, if it has been read before.

    Scoped to the project on purpose. The same bytes in two jobs are two
    documents, so a file dropped into the wrong project is one row to delete
    rather than shared state to untangle.
    """
    db = client()
    found = (db.table("documents").select("*")
             .eq("project_id", project_id).eq("sha256", sha256).execute())
    return found.data[0] if found.data else None


def is_current(document: dict[str, Any]) -> bool:
    """Was this stored reading made by the reader running now?

    A database that predates db/018 has no such column at all; there nothing
    can be told, and a stored reading is reused as it always was.
    """
    from app.pipeline import READER_VERSION

    if "reader_version" not in document:
        return True
    return document.get("reader_version") == READER_VERSION


def stored_pdf(document_id: str) -> dict[str, Any] | None:
    """Where a document's original drawing set lives, if it is still on file.

    `source_uri` is null for a set that arrived as a multipart upload: it was
    read from a temp file and that file is gone. Only the signed-link route
    keeps the bytes, and only those documents can be re-rendered later.
    """
    db = client()
    found = (db.table("documents")
             .select("id,filename,project_id,source_uri,plans_uri,"
                     "sha256,size_bytes")
             .eq("id", document_id).execute())
    return found.data[0] if found.data else None


def drawings_uri(document: dict[str, Any]) -> str | None:
    """Which file to read this document's *drawings* from.

    Usually the one it arrived as. A set whose schedule and drawings came as
    two files keeps the drawings in `plans_uri`, and every caller that wants a
    floor plan -- the audit, the sheet preview -- wants that one instead.
    """
    return document.get("plans_uri") or document.get("source_uri")


def set_plans_uri(document_id: str, key: str) -> bool:
    """Remember where this document's drawings live."""
    db = client()
    done = (db.table("documents").update({"plans_uri": key})
            .eq("id", document_id).execute())
    return bool(done.data)


def set_document_status(document_id: str, status: str) -> bool:
    """Archive or restore one drawing set. False if there is no such document.

    Nothing is thrown away: the doors, sheets and detections stay exactly as
    they were, and so does the file. Restoring is the same call the other way
    round, which is the whole reason archiving is the default.
    """
    db = client()
    done = (db.table("documents").update({"status": status})
            .eq("id", document_id).execute())
    return bool(done.data)


def set_project_status(project_id: str, status: str) -> bool:
    """Archive or restore a whole job, documents included.

    The documents are set too rather than left to be inferred from the project,
    so that `documents.status` means one thing everywhere and a query never has
    to join to find out whether a set counts.
    """
    db = client()
    done = (db.table("projects").update({"status": status})
            .eq("id", project_id).execute())
    if not done.data:
        return False
    db.table("documents").update({"status": status}) \
        .eq("project_id", project_id).execute()
    return True


# --------------------------------------------------------------------------- #
# reading jobs -- see db/019
# --------------------------------------------------------------------------- #

# A job still 'reading' after this long was left by a server that stopped.
JOB_STALE_MINUTES = 45
# Locating doors on the plans of a large set legitimately runs past half an
# hour -- one 107-door water-treatment set took 37 minutes -- so a plan job is
# given longer before it is called interrupted.
PLAN_STALE_MINUTES = 120

# A job from the queue (db/042) is given up on only when nothing has touched it
# for this long -- no server has been up to take it.
QUEUE_STALE_MINUTES = 24 * 60

# What a person waiting is told when a job was left behind. What happened, never why.
_INTERRUPTED = {
    "plan": "Locating doors on the plans was interrupted. Please try again.",
}
_INTERRUPTED_READ = "Reading this drawing set was interrupted. Please upload it again."


def create_job(project_id: str, *, kind: str, source_key: str | None,
               filename: str | None, document_id: str | None = None,
               status: str = "reading") -> str:
    """Start a job and return its id.

    `kind` is read or reread for reading a set, plan for locating its doors on
    the plans. A plan job names its document from the start, so the document
    can say how its plan pass is going. `status` is queued for a plan job that
    waits its turn behind another on the same document (see `wait_turn`).
    """
    row = {"project_id": project_id, "kind": kind, "source_key": source_key,
           "filename": filename, "status": status, "document_id": document_id}
    return client().table("reading_jobs").insert(row).execute().data[0]["id"]


def finish_job(job_id: str, status: str, *, message: str | None = None,
               document_id: str | None = None, doors: int | None = None,
               needs_review: bool = False) -> None:
    """Record how a job ended: ready, no_schedule or failed -- and, for a
    ready one, whether its answer needs a person's eye (see core.review)."""
    from datetime import datetime, timezone

    update = {"status": status, "message": message, "doors": doors,
              "updated_at": datetime.now(timezone.utc).isoformat()}
    if document_id is not None:
        update["document_id"] = document_id
    client().table("reading_jobs").update(update).eq("id", job_id).execute()
    if needs_review:
        # Apart from the rest, so a database without the column still records
        # how the job ended; the message says the same thing in words.
        try:
            client().table("reading_jobs").update({"needs_review": True}).eq(
                "id", job_id).execute()
        except Exception as exc:  # noqa: BLE001 - the message still carries it
            log.warning("db: needs_review not recorded -- apply "
                        "db/020_needs_review.sql: %s", exc)


def _as_seen(job: dict[str, Any]) -> dict[str, Any]:
    """A job as the caller should see it.

    A job still 'reading' long after it last moved was left behind by a server
    that stopped mid-way. It is reported as failed, so a waiting screen ends
    with an answer instead of waiting for ever.
    """
    from datetime import datetime, timezone

    if job["status"] not in ("reading", "queued"):
        return job
    if job.get("params") is not None:
        # Run from the queue (db/042): waiting hours behind twenty other sets
        # is normal, and a job whose server died is taken by another. Only one
        # that nothing has touched for a day is given up on.
        limit = QUEUE_STALE_MINUTES
    else:
        limit = PLAN_STALE_MINUTES if job.get("kind") == "plan" else JOB_STALE_MINUTES
    moved = datetime.fromisoformat(job["updated_at"].replace("Z", "+00:00"))
    if (datetime.now(timezone.utc) - moved).total_seconds() > limit * 60:
        job["status"] = "failed"
        job["message"] = _INTERRUPTED.get(job.get("kind"), _INTERRUPTED_READ)
    return job


def get_job(job_id: str) -> dict[str, Any] | None:
    """A job as the caller should see it, or None if there is no such job."""
    found = client().table("reading_jobs").select("*").eq("id", job_id).execute()
    return _as_seen(found.data[0]) if found.data else None


def latest_job(document_id: str, kind: str) -> dict[str, Any] | None:
    """The most recent job of this kind for a document, as the caller should
    see it, or None if it never had one."""
    found = (client().table("reading_jobs").select("*")
             .eq("document_id", document_id).eq("kind", kind)
             .order("created_at", desc=True).limit(1).execute())
    return _as_seen(found.data[0]) if found.data else None


# How often a queued plan job looks to see whether its turn has come.
_TURN_POLL_S = 3.0


def _ahead(job_id: str, document_id: str, kind: str = "plan") -> bool:
    """Is a job of this kind on this document, started before this one, still
    going?"""
    db = client()
    mine = db.table("reading_jobs").select("created_at").eq("id", job_id).execute().data
    if not mine:
        return False
    others = (db.table("reading_jobs").select("*")
              .eq("document_id", document_id).eq("kind", kind)
              .in_("status", ["queued", "reading"])
              .lt("created_at", mine[0]["created_at"]).execute().data)
    for job in others:
        if _as_seen(job)["status"] in ("queued", "reading"):
            return True
    return False


def plan_running(document_id: str) -> bool:
    """Is a plan read -- a pass over the set, a reprocess or an area read --
    queued or running on this document? A job left behind by a stopped
    server does not count."""
    jobs = (client().table("reading_jobs").select("*")
            .eq("document_id", document_id).eq("kind", "plan")
            .in_("status", ["queued", "reading"]).execute().data or [])
    return any(_as_seen(j)["status"] in ("queued", "reading") for j in jobs)


async def wait_turn(job_id: str | None, document_id: str, kind: str = "plan") -> None:
    """Wait until every job of this kind on this document started before this
    one has finished, then mark this one reading. Schedule area reads queue
    the same way, among themselves (kind "schedule_area").

    Plan reads on one document replace each other's boxes, so they run one at
    a time, in the order asked -- a second request is queued, never refused.
    The order is kept in the jobs table, so it holds across server instances.
    A job left behind by a stopped server stops counting once it is stale, so
    a queue never waits on a dead job for ever.
    """
    import asyncio
    from datetime import datetime, timezone

    if not job_id:
        return
    last_touch = 0.0
    waited = 0.0
    while True:
        try:
            if not await asyncio.to_thread(_ahead, job_id, document_id, kind):
                break
        except Exception as exc:  # noqa: BLE001 - a queue must not stop the read
            log.warning("db: could not check the plan queue: %s", exc)
            break
        if waited - last_touch >= 60:
            # Still waiting, not stuck: keep this job from looking stale.
            last_touch = waited
            try:
                client().table("reading_jobs").update(
                    {"updated_at": datetime.now(timezone.utc).isoformat()}
                ).eq("id", job_id).execute()
            except Exception:  # noqa: BLE001
                pass
        await asyncio.sleep(_TURN_POLL_S)
        waited += _TURN_POLL_S
    try:
        client().table("reading_jobs").update(
            {"status": "reading",
             "updated_at": datetime.now(timezone.utc).isoformat()}
        ).eq("id", job_id).execute()
    except Exception as exc:  # noqa: BLE001
        log.warning("db: could not mark job %s reading: %s", job_id, exc)


# --------------------------------------------------------------------------- #
# the job queue -- see db/042
# --------------------------------------------------------------------------- #

# A running job says so this often; one silent this long is taken by another
# server. Long enough that a slow page holding the interpreter cannot make a
# live job look dead and have it run twice.
HEARTBEAT_SECONDS = 30
CLAIM_STALE_SECONDS = 600
# Times a job is taken before it is failed: once, and once more after a server
# died running it. A set that kills the server is not handed to every server.
MAX_ATTEMPTS = 2


def queue_ready() -> bool:
    """Whether db/042 has been run."""
    try:
        client().table("reading_jobs").select("params").limit(1).execute()
        return True
    except NoDatabase:
        return False
    except Exception as exc:  # noqa: BLE001 - only the missing column is expected
        if "params" not in str(exc):
            raise
        return False


def enqueue_job(job_id: str, params: dict[str, Any]) -> None:
    """Hand a job to the queue with what it runs with. It waits as queued."""
    from datetime import datetime, timezone

    client().table("reading_jobs").update(
        {"params": params, "status": "queued", "attempts": 0,
         "claimed_by": None, "heartbeat_at": None,
         "updated_at": datetime.now(timezone.utc).isoformat()}
    ).eq("id", job_id).execute()


def claim_job(worker: str) -> dict[str, Any] | None:
    """The oldest job this server may run now, marked as its own; or None."""
    got = client().rpc("claim_reading_job", {
        "p_worker": worker, "p_stale_seconds": CLAIM_STALE_SECONDS,
        "p_max_attempts": MAX_ATTEMPTS}).execute().data
    if isinstance(got, dict):
        return got or None
    return got[0] if got else None


def beat(job_id: str, worker: str) -> None:
    """Still running it."""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    (client().table("reading_jobs").update({"heartbeat_at": now, "updated_at": now})
     .eq("id", job_id).eq("claimed_by", worker).eq("status", "reading").execute())


def hand_back(job_id: str, worker: str, attempts: int) -> None:
    """A server stopping gives its running job back to wait for the next one,
    without counting the try it never finished."""
    from datetime import datetime, timezone

    (client().table("reading_jobs").update(
        {"status": "queued", "claimed_by": None, "heartbeat_at": None,
         "attempts": max(0, attempts - 1),
         "updated_at": datetime.now(timezone.utc).isoformat()})
     .eq("id", job_id).eq("claimed_by", worker).eq("status", "reading").execute())


def spent_jobs() -> list[dict[str, Any]]:
    """Jobs taken as often as they may be whose last server went silent:
    failed rather than taken again."""
    from datetime import datetime, timedelta, timezone

    rows = (client().table("reading_jobs").select("*")
            .in_("status", ["queued", "reading"])
            .gte("attempts", MAX_ATTEMPTS).execute().data or [])
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=CLAIM_STALE_SECONDS)
    spent = []
    for job in rows:
        if job.get("params") is None:
            continue
        seen = job.get("heartbeat_at") or job.get("updated_at")
        if job["status"] == "queued" or (
                seen and datetime.fromisoformat(seen.replace("Z", "+00:00")) < cutoff):
            spent.append(job)
    return spent


def stored_keys(project_id: str) -> list[str]:
    """Every stored file under a job, for deleting them alongside the rows."""
    db = client()
    found = (db.table("documents").select("source_uri")
             .eq("project_id", project_id).execute())
    return [r["source_uri"] for r in found.data if r.get("source_uri")]


def delete_document(document_id: str) -> bool:
    """Destroy one drawing set and everything read from it.

    The schedule, sheets, detections and corrections go with it -- every table
    referencing `documents` is `on delete cascade`, so this is one statement
    and cannot half-succeed.
    """
    db = client()
    done = db.table("documents").delete().eq("id", document_id).execute()
    return bool(done.data)


def delete_project(project_id: str) -> bool:
    """Destroy a job and every document under it.

    This also takes the job's `run_log` rows, which are the record of what was
    spent reading it. That history cannot be reconstructed -- the runs are gone
    and the money is not coming back -- which is why the endpoint asks twice.
    """
    db = client()
    done = db.table("projects").delete().eq("id", project_id).execute()
    return bool(done.data)


def _upsert_document(org_id: str, project_id: str, *, sha256: str,
                     filename: str, size_bytes: int, page_count: int | None,
                     revision: str | None, source_uri: str | None) -> str:
    db = client()
    existing = find_document(project_id, sha256)
    row = {
        "org_id": org_id,
        "project_id": project_id,
        "sha256": sha256,
        "filename": filename,
        "size_bytes": size_bytes,
        "page_count": page_count,
        "revision": revision,
        "source_uri": source_uri,
    }
    from app.pipeline import READER_VERSION

    # Recorded where the column exists (db/018); a database without it yet
    # stores the reading exactly as before rather than failing to store it.
    versioned = {**row, "reader_version": READER_VERSION}
    try:
        if existing:
            db.table("documents").update(versioned).eq("id", existing["id"]).execute()
            return existing["id"]
        return db.table("documents").insert(versioned).execute().data[0]["id"]
    except Exception as exc:  # noqa: BLE001 - only the missing column is expected
        if "reader_version" not in str(exc):
            raise
    if existing:
        db.table("documents").update(row).eq("id", existing["id"]).execute()
        return existing["id"]
    return db.table("documents").insert(row).execute().data[0]["id"]


def _record_marks(db, document_id: str, audit: PlanAudit) -> None:
    """Whether the set's marks name a kind of door, for the edits that come
    after the read. Never raises: before db/043 there is nowhere to put it,
    and `marks_are` then tells from the stored boxes."""
    try:
        db.table("documents").update({
            "marks_are": audit.marks_are,
            "doors_per_mark": audit.doors_per_mark,
        }).eq("id", document_id).execute()
    except Exception as exc:  # noqa: BLE001 - see the docstring
        log.info("db: mark convention not stored (has db/043 been run?): %s", exc)


def marks_are(document_id: str, boxes: list[dict] | None = None,
              db=None) -> str:
    """'type' where this set's marks name a kind of door, as its last plan
    read decided. Before db/043, or for a set no read since has decided, the
    stored boxes say: only such a set holds one mark twice on one sheet."""
    try:
        got = ((db or client()).table("documents").select("marks_are")
               .eq("id", document_id).execute().data)
        if got and got[0].get("marks_are"):
            return got[0]["marks_are"]
    except Exception as exc:  # noqa: BLE001 - see the docstring
        log.info("db: mark convention not read (has db/043 been run?): %s", exc)
    seen = Counter((b.get("sheet_id") or b.get("page"), b.get("door_tag"))
                   for b in boxes or [] if b.get("door_tag"))
    return "type" if any(n > 1 for n in seen.values()) else ""


def label_building(document_id: str, building: str) -> bool:
    """Record the building a set was read as being for. True if stored.

    Left alone once a person has named it -- '' included, since clearing a
    wrong label is naming it too. Never raises: before db/040 there is nowhere
    to put it, and the reading it follows has already been stored.
    """
    try:
        db = client()
        got = (db.table("documents").select("building_by_person")
               .eq("id", document_id).execute().data)
        if not got or got[0].get("building_by_person"):
            return False
        db.table("documents").update({"building": building}).eq(
            "id", document_id).execute()
        return True
    except Exception as exc:  # noqa: BLE001 - see the docstring
        log.info("db: building not stored (has db/040 been run?): %s", exc)
        return False


def name_building(document_id: str, building: str) -> dict[str, Any] | None:
    """A person names the building a set is for. The row, or None if no such
    document. Raises where db/040 has not been run."""
    done = (client().table("documents")
            .update({"building": building, "building_by_person": True})
            .eq("id", document_id).execute())
    return done.data[0] if done.data else None


# --- drawings whose doors are scheduled in another set (db/041) -------------

def _linking_ready(db) -> bool:
    """Whether db/041 has been run. Before it, there is nowhere to say whose
    schedule a set of drawings uses, and such a file is turned away as it
    always was rather than stored with no way to use it."""
    try:
        db.table("documents").select("schedule_document_id").limit(1).execute()
        return True
    except Exception as exc:  # noqa: BLE001 - only the missing column is expected
        if "schedule_document_id" not in str(exc):
            raise
        log.info("db: drawings-only sets need db/041")
        return False


def has_schedule_doors(document_id: str) -> bool:
    """Whether the set has doors read from a schedule of its own."""
    got = (client().table("doors").select("id").eq("document_id", document_id)
           .eq("source", "schedule").limit(1).execute().data)
    return bool(got)


def save_drawings_only(*, project_id: str, filename: str, sha256: str,
                       size_bytes: int, page_count: int | None,
                       revision: str | None, source_uri: str | None) -> str | None:
    """Store a set of drawings that has no door schedule of its own. Its id,
    or None where it is not stored: db/041 not run, or the file is already a
    set with a schedule -- reading such a set again and finding no schedule
    must not empty it of its doors."""
    try:
        db = client()
        if not _linking_ready(db):
            return None
        existing = find_document(project_id, sha256)
        if existing and has_schedule_doors(existing["id"]):
            return None
        org = db.table("projects").select("org_id").eq("id", project_id).execute().data
        if not org:
            return None
        return _upsert_document(org[0]["org_id"], project_id, sha256=sha256,
                                filename=filename, size_bytes=size_bytes,
                                page_count=page_count, revision=revision,
                                source_uri=source_uri)
    except Exception as exc:  # noqa: BLE001 - the caller says no schedule instead
        log.warning("db: drawings not stored: %s", exc)
        return None


def schedule_doors_by_set(project_id: str, *, leave_out: str = "") -> dict[str, set[str]]:
    """Each set in the job that schedules its own doors, and their numbers."""
    db = client()
    docs = [d["id"] for d in (db.table("documents").select("id")
                              .eq("project_id", project_id).eq("status", "active")
                              .execute().data or [])
            if d["id"] != leave_out]
    out: dict[str, set[str]] = {}
    for doc_id in docs:
        rows = (db.table("doors").select("door_tag").eq("document_id", doc_id)
                .eq("source", "schedule").execute().data or [])
        tags = {r["door_tag"] for r in rows if r.get("door_tag")}
        if tags:
            out[doc_id] = tags
    return out


def unlinked_drawings(project_id: str) -> list[dict[str, Any]]:
    """Sets in the job with no schedule of their own and no link yet, that no
    person has decided about: the ones a newly read schedule may be for."""
    db = client()
    if not _linking_ready(db):
        return []
    docs = (db.table("documents")
            .select("id, filename, source_uri, schedule_document_id, "
                    "schedule_link_by_person")
            .eq("project_id", project_id).eq("status", "active")
            .execute().data or [])
    return [d for d in docs
            if not d.get("schedule_document_id")
            and not d.get("schedule_link_by_person")
            and d.get("source_uri")
            and not has_schedule_doors(d["id"])]


def schedule_link(document_id: str) -> str | None:
    """The set whose schedule this set's doors are in, if it has one."""
    try:
        got = (client().table("documents").select("schedule_document_id")
               .eq("id", document_id).execute().data)
    except Exception as exc:  # noqa: BLE001 - before db/041 there is no link
        if "schedule_document_id" not in str(exc):
            raise
        return None
    return (got[0].get("schedule_document_id") or None) if got else None


def schedule_sharing(document_id: str) -> dict[str, Any] | None:
    """The sets that share one door schedule with this one -- the set whose
    schedule it is, and the drawings linked to it -- or None where this set
    shares it with no other.

    TRWD's A-601, in Volume I, lists the doors of both buildings; Volume I
    draws RC1's six and Volume II, linked to it, CC1's six. Each alone has
    half the schedule on its plans, and is wrong to say so.

    {"schedule_document_id": id, "sets": [{"id", "filename"}, ...]}, the
    schedule's own set first.
    """
    try:
        db = client()
        got = (db.table("documents").select("id, schedule_document_id")
               .eq("id", document_id).execute().data)
        if not got:
            return None
        schedule = got[0].get("schedule_document_id") or document_id
        sets = (db.table("documents").select("id, filename, schedule_document_id")
                .eq("status", "active")
                .or_(f"id.eq.{schedule},schedule_document_id.eq.{schedule}")
                .order("created_at").execute().data or [])
    except NoDatabase:
        return None
    except Exception as exc:  # noqa: BLE001 - before db/041 there is no link
        log.info("db: schedule sharing not read: %s", exc)
        return None
    if len(sets) < 2 or not any(s["id"] == schedule for s in sets):
        return None
    sets.sort(key=lambda s: s["id"] != schedule)
    return {"schedule_document_id": schedule,
            "sets": [{"id": s["id"], "filename": s.get("filename")} for s in sets]}


def placed_tags(document_ids: list[str]) -> dict[str, set[str]]:
    """Each door number boxed on these sets' plans, and the sets it is boxed
    on -- by the system or by a person."""
    if not document_ids:
        return {}
    db = client()
    out: dict[str, set[str]] = {}
    for table in ("detections", "manual_detections"):
        try:
            rows = (db.table(table).select("document_id, door_tag")
                    .in_("document_id", document_ids).execute().data or [])
        except Exception as exc:  # noqa: BLE001 - one kind of box is still an answer
            log.info("db: %s not read for placing: %s", table, exc)
            continue
        for r in rows:
            if r.get("door_tag"):
                out.setdefault(r["door_tag"], set()).add(r["document_id"])
    return out


def link_schedule(document_id: str, schedule_document_id: str) -> bool:
    """Record what a reading found: these drawings' doors are in that set's
    schedule. Left alone once a person has decided. True if stored."""
    try:
        db = client()
        got = (db.table("documents").select("schedule_link_by_person")
               .eq("id", document_id).execute().data)
        if not got or got[0].get("schedule_link_by_person"):
            return False
        db.table("documents").update(
            {"schedule_document_id": schedule_document_id}).eq(
            "id", document_id).execute()
        return True
    except Exception as exc:  # noqa: BLE001 - the drawings are stored either way
        log.info("db: schedule link not stored: %s", exc)
        return False


def name_schedule_link(document_id: str, schedule_document_id: str | None
                       ) -> dict[str, Any] | None:
    """A person says whose schedule these drawings' doors are in, or none.
    The row, or None if no such document. Raises where db/041 is not run."""
    done = (client().table("documents")
            .update({"schedule_document_id": schedule_document_id,
                     "schedule_link_by_person": True})
            .eq("id", document_id).execute())
    return done.data[0] if done.data else None


def _insert(table: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    db = client()
    for start in range(0, len(rows), _BATCH):
        chunk = rows[start:start + _BATCH]
        out.extend(db.table(table).insert(chunk).execute().data or [])
    return out


# Door columns added after the table was made (db/033). Until that has run,
# their values are stored in `extra`, where they always used to be.
_NEWER_DOOR_FIELDS = ("door_thickness", "frame_type")


def _insert_doors(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Store door rows, and still store them if db/033 has not been run.

    A missing column fails the whole insert, and with it the schedule a
    person waited for. So that one failure is retried with the newer fields
    folded back into `extra`."""
    try:
        return _insert("doors", rows)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        if not any(f in str(exc) for f in _NEWER_DOOR_FIELDS):
            raise
        log.warning("db: doors stored without %s (has db/033 been run?)",
                    ", ".join(_NEWER_DOOR_FIELDS))
        older = []
        for row in rows:
            row = dict(row)
            extra = dict(row.get("extra") or {})
            for field in _NEWER_DOOR_FIELDS:
                value = row.pop(field, None)
                if value:
                    extra.setdefault(field, value)
            row["extra"] = extra
            older.append(row)
        return _insert("doors", older)


# --------------------------------------------------------------------------- #
# the schedule
# --------------------------------------------------------------------------- #

def _same_schedule(a: dict, page: int, title: str) -> bool:
    def norm(t):
        return " ".join((t or "").upper().split())
    return a.get("page") == page and norm(a.get("title")) == norm(title)


def removed_schedules(db, document_id: str) -> list[dict]:
    """The schedules a person removed from this document. [] before db/034."""
    try:
        got = (db.table("documents").select("removed_schedules")
               .eq("id", document_id).execute().data)
    except Exception as exc:  # noqa: BLE001 - the column may not exist yet
        log.info("db: removed schedules not read (has db/034 been run?): %s", exc)
        return []
    return (got[0].get("removed_schedules") if got else None) or []


def _leave_out_removed(db, document_id: str, result: ExtractionResult) -> None:
    """Take the schedules a person removed out of a fresh reading."""
    gone = removed_schedules(db, document_id)
    if not gone or not result.tables:
        return
    keep = [t for t in result.tables
            if not any(_same_schedule(g, t.page, t.title) for g in gone)]
    if len(keep) == len(result.tables):
        return
    left = len(result.tables) - len(keep)
    result.tables = keep
    result.rows = [r for t in keep for r in t.rows]
    result.row_count = len(result.rows)
    result.warnings.append(
        f"{left} schedule(s) removed from this set earlier were left out again.")
    log.info("db: %d removed schedule(s) left out of the re-read of %s",
             left, document_id)


def save_extraction(*, org: str = "", project: str = "", filename: str,
                    result: ExtractionResult, sha256: str, size_bytes: int,
                    project_id: str | None = None, org_id: str | None = None,
                    revision: str | None = None,
                    source_uri: str | None = None
                    ) -> tuple[str, int] | None:
    """Store a schedule reading. Returns (document id, doors stored), or None.

    The count is what reached the database, not what was read off the sheet.
    Those differ whenever a number repeats within a level -- one set prints a
    partial schedule on an earlier sheet and the full one later, 61 rows for 43
    doors -- and reporting the rows read meant the number on screen was a third
    higher than the takeoff behind it, with nothing to explain the gap.

    Never raises for a database reason. A takeoff that cannot be written down is
    still a takeoff, and the caller has already been given it.
    """
    try:
        # Either the ids are known -- the caller came in through a project
        # endpoint -- or they are named and made if missing, which is what a
        # script or a first run does.
        if not project_id:
            org_id = ensure_org(org)
            project_id = ensure_project(org_id, project)
        elif not org_id:
            got = (client().table("projects").select("org_id")
                   .eq("id", project_id).execute())
            if not got.data:
                log.warning("db: no project %s; not storing", project_id)
                return None
            org_id = got.data[0]["org_id"]

        document_id = _upsert_document(
            org_id, project_id, sha256=sha256, filename=filename,
            size_bytes=size_bytes, page_count=result.pages_scanned,
            revision=revision, source_uri=source_uri)

        db = client()
        # Replace, never add. See the note at the top of this file.
        # Doors somebody found on the drawing outlive the schedule being read
        # again. They are not in it -- that is the whole point of them -- so a
        # plain wipe deletes them and nothing brings them back, leaving a
        # hand-placed box pointing at a door number with no door behind it.
        #
        # Same rule as corrections and manual detections: derived data is
        # rebuilt, what a person put there is not.
        kept = (db.table("doors").select("*")
                .eq("document_id", document_id).eq("source", "plan")
                .execute().data or [])
        db.table("doors").delete().eq("document_id", document_id).execute()
        db.table("schedules").delete().eq("document_id", document_id).execute()

        # Schedules a person removed stay removed. Taken out of the result
        # itself, so the caller handed it back does not show them either.
        _leave_out_removed(db, document_id, result)
        tables = result.tables or []
        made = _insert("schedules", [
            {"document_id": document_id, "page": t.page, "title": t.title,
             "headers": t.headers, "field_map": t.field_map,
             "row_count": t.row_count,
             # Flat columns rather than a nested object, because a stored
             # schedule is read back with `select *` and nothing reading a
             # document has ever seen the response's nested shape. See 017.
             "box_x0": t.box.x0 if t.box else None,
             "box_y0": t.box.y0 if t.box else None,
             "box_x1": t.box.x1 if t.box else None,
             "box_y1": t.box.y1 if t.box else None,
             "box_source": t.box.source if t.box else None}
            for t in tables
        ])
        schedule_id = {t.page: m["id"] for t, m in zip(tables, made)}
        # Each door with the schedule it came from. It used to be every door
        # with the first table's id -- keyed by page, so two tables on one page
        # were one schedule -- and no door could be traced to its own table,
        # which removing a schedule needs. The rows are the tables' rows in
        # order; where they are not, the old link is all there is.
        if sum(len(t.rows) for t in tables) == len(result.rows):
            owner = [m["id"] for t, m in zip(tables, made) for _ in t.rows]
        else:
            owner = [schedule_id.get(tables[0].page if tables else 0)] * len(result.rows)

        rows, seen, repeated = [], set(), []
        for index, door in enumerate(result.rows):
            tag = door.door_tag or None
            # `doors` allows one row per number *per level*, and that
            # constraint is doing real work: one set's damaged font read doors
            # 106 and 108 both as "10". Refusing the whole save over it would
            # lose eighty good rows, so the repeat is dropped and named in the
            # log instead.
            #
            # Keyed on the level too, because a building that numbers per
            # storey repeats itself legitimately: one residential set has 001
            # on level 1 and 001 outside, and S1-0 in the garage and on level
            # 1. Those are five different doors, and on the number alone three
            # of them were thrown away as duplicates.
            key = (tag, door.level)
            if tag and key in seen:
                repeated.append(tag)
                continue
            if tag:
                seen.add(key)
            values = door.model_dump(exclude={"extra"})
            # Null, not "". A row with no number printed on it is a row whose
            # number we do not know -- and the difference decides whether a
            # schedule can be stored at all. `doors` is unique on
            # (document_id, door_tag); Postgres holds two empty strings equal
            # and two nulls distinct, so a second untagged row was rejected and
            # the whole save failed:
            #
            #   duplicate key value violates unique constraint
            #   "doors_document_id_door_tag_key"
            #   Key (document_id, door_tag)=(..., ) already exists.
            #
            # The caller then saw "Read the schedule but could not store it"
            # after half a minute of work, and a schedule with two blank
            # numbers in it -- a continuation row, a sub-heading -- could never
            # be saved. `tag` above already worked this out; `model_dump` put
            # the empty string back.
            values["door_tag"] = tag
            rows.append({
                "org_id": org_id, "document_id": document_id,
                "schedule_id": owner[index],
                "row_index": index, **values, "extra": door.extra,
            })
        _insert_doors(rows)

        # Put back the ones a person found, unless the schedule now carries
        # that number itself -- a door that has since been scheduled belongs to
        # the schedule, and keeping both would price it twice.
        scheduled = {r.get("door_tag") for r in rows if r.get("door_tag")}
        restored = [
            {k: v for k, v in door.items() if k not in ("id", "schedule_id")}
            for door in kept if door.get("door_tag") not in scheduled
        ]
        if restored:
            for door, index in zip(restored, range(len(rows),
                                                   len(rows) + len(restored))):
                door["row_index"] = index
            _insert("doors", restored)
            log.info("db: kept %d door(s) found on the drawing rather than in "
                     "the schedule", len(restored))

        # A read of the whole schedule replaces everything the system read,
        # tables read from a drawn box included. A person's corrections stand
        # (they live apart, keyed on the door number), as do doors found on
        # the drawing (kept above). A box read this replaced can no longer be
        # undone -- its undo would put back values from before this read.
        from app.db import schedule_areas
        schedule_areas.supersede(document_id)

        if repeated:
            log.warning("db: %d door number(s) appear twice and were stored "
                        "once: %s", len(repeated), ", ".join(repeated[:8]))
        log.info("db: stored %d door(s) for %s", len(rows), filename)
        _log_run(org_id, project_id, document_id, "extract", result=result,
                 doors=len(rows))
        return document_id, len(rows) + len(restored)
    except NoDatabase:
        return None
    except Exception as exc:  # noqa: BLE001 - storing must not break a takeoff
        log.warning("db: could not store the schedule for %s: %s", filename, exc)
        return None


# --------------------------------------------------------------------------- #
# the drawings
# --------------------------------------------------------------------------- #

# How near two boxes must be to be the same box, in box-widths between their
# centres. Half a width: clearly closer than the one-leaf distance at which the
# plan pipeline decides an arc belongs to the next door along, so suppressing a
# repeat can never suppress its neighbour.
#
# Measured in box-widths rather than points because detections are stored as
# page fractions, and a fraction means different distances on a 24x36 sheet and
# an 11x17. A door box is a door box on both.
_SAME_BOX = 0.5


def _centre(box: dict) -> tuple[float, float]:
    return ((box["x0"] + box["x1"]) / 2, (box["y0"] + box["y1"]) / 2)


def _same_box(a: dict, b: dict) -> bool:
    """Are these two boxes, on one page, the same box?"""
    ca, cb = _centre(a), _centre(b)
    width = max(a["x1"] - a["x0"], b["x1"] - b["x0"], 1e-6)
    return math.hypot(ca[0] - cb[0], ca[1] - cb[1]) <= width * _SAME_BOX


def is_suppressed(det: dict, tombstones: list[dict],
                  by_position: bool = False) -> bool:
    """Has a person already removed this box?

    By number where there is one: a tagged door that comes back on the same
    sheet is the same door, wherever the box landed this time. By position
    where there is not -- an untagged box has no other handle, and untagged is
    most of what gets deleted, because a circle fitted to a structural column
    has no number by definition.

    `by_position` is for a set whose marks name a kind of door. There D6 on a
    sheet is seven doors, and removing one of them is not removing the other
    six: the number has to match and so does the place.
    """
    for dead in tombstones:
        if dead["page"] != det.get("page"):
            continue
        if dead.get("door_tag") and det.get("door_tag"):
            if dead["door_tag"] == det["door_tag"] and (
                    not by_position or _same_box(dead, det)):
                return True
            continue
        if dead.get("door_tag") or det.get("door_tag"):
            continue
        if _same_box(dead, det):
            return True
    return False


def by_position(audit: PlanAudit) -> bool:
    """Does this read's set need its boxes told apart by place, not number?
    Where its marks name a kind of door: one mark, many boxes on one sheet."""
    return audit.marks_are == "type"


def box_key(tag: str, sheet: Any, box: dict, positioned: bool) -> tuple:
    """What makes a stored box one box. The number and the sheet, and in a set
    whose marks name a kind of door the place as well -- see `by_position`."""
    if not positioned:
        return (tag, sheet)
    cx, cy = _centre(box)
    return (tag, sheet, round(cx, 3), round(cy, 3))


def placed_by_hand(page: int, door, hand: list[dict],
                   positioned: bool) -> bool:
    """Has a person placed this door by hand on this page? Then nothing the
    system finds is written beside it. By number, or in a type set by number
    and place: a hand-placed D6 is one of the D6s, not all of them."""
    if not door.tag:
        return False
    here = {"x0": door.location.x0, "y0": door.location.y0,
            "x1": door.location.x1, "y1": door.location.y1}
    return any(m.get("page") == page and m.get("door_tag") == door.tag
               and (not positioned or _same_box(m, here)) for m in hand)


def tombstones(document_id: str) -> list[dict[str, Any]]:
    """Boxes a person has removed, which must not come back."""
    try:
        db = client()
        return (db.table("detection_tombstones").select("*")
                .eq("document_id", document_id).execute().data)
    except NoDatabase:
        return []
    except Exception as exc:  # noqa: BLE001 - a missing table must not stop an audit
        log.warning("db: could not read tombstones: %s", exc)
        return []


def manual_detections(document_id: str) -> list[dict[str, Any]]:
    """Boxes a person placed. Never rebuilt, never wiped by an audit."""
    try:
        db = client()
        return (db.table("manual_detections").select("*")
                .eq("document_id", document_id).execute().data)
    except NoDatabase:
        return []
    except Exception as exc:  # noqa: BLE001
        log.warning("db: could not read manual detections: %s", exc)
        return []


def _detection_row(org_id: str, document_id: str, sheet_id: str, door) -> dict[str, Any]:
    """One detection as it is stored."""
    arc = door.arc
    return {
        "org_id": org_id, "document_id": document_id,
        "sheet_id": sheet_id, "door_tag": door.tag or None,
        "x0": door.location.x0, "y0": door.location.y0,
        "x1": door.location.x1, "y1": door.location.y1,
        "kind": door.type, "swing": door.swing or None,
        "source": door.source, "confidence": door.confidence or None,
        "measured_width": door.measured_width or None,
        "is_primary": door.primary, "sheet_scale": door.sheet_scale,
        "also_on": door.also_on,
        # Flat, like the box and the arc beside them: a detection is
        # read back with `select *`, and the nested `tag_box` of the
        # audit response is a shape no stored reader has ever seen.
        "tag_x0": door.tag_box.x0 if door.tag_box else None,
        "tag_y0": door.tag_box.y0 if door.tag_box else None,
        "tag_x1": door.tag_box.x1 if door.tag_box else None,
        "tag_y1": door.tag_box.y1 if door.tag_box else None,
        "tag_shape": door.tag_shape or None,
        "hinge_x": arc.hinge_x if arc else None,
        "hinge_y": arc.hinge_y if arc else None,
        "radius": arc.radius if arc else None,
        "start_deg": arc.start_deg if arc else None,
        "end_deg": arc.end_deg if arc else None,
        "residual": arc.residual if arc else None,
        "other_leaf": (door.other_leaf.model_dump()
                       if door.other_leaf else None),
    }


def _record_walls(db, document_id: str, detected) -> None:
    """Write each door's wall type onto `doors`, from its primary sighting.

    The wall type belongs to the door, not to one sheet's sighting of it.
    That is also what puts it within reach of `corrections`: keyed on the
    door number, applied by `doors_current`, surviving every re-read.
    """
    walls = {
        door.tag: {
            "wall_type": door.wall_type or None,
            "wall_type_options": door.wall_type_options or None,
            "wall_type_source": door.wall_type_source or None,
        }
        for door in detected
        if door.tag and door.primary
        and (door.wall_type or door.wall_type_options)
    }
    for tag, values in walls.items():
        db.table("doors").update(values).eq(
            "document_id", document_id).eq("door_tag", tag).execute()
    if walls:
        log.info("db: wall type recorded for %d door(s)", len(walls))


def _record_pages(db, document_id: str, pages) -> None:
    """Every page of the set, named, for a person choosing pages to read again.

    On its own, so a database without db/021_document_pages.sql still stores
    the audit and only this list is missing.
    """
    if not pages:
        return
    try:
        rows = [{"document_id": document_id, "page": p.page,
                 "number": p.number or None, "title": p.title or None,
                 "unreadable": p.unreadable} for p in pages]
        for start in range(0, len(rows), _BATCH):
            db.table("document_pages").upsert(
                rows[start:start + _BATCH],
                on_conflict="document_id,page").execute()
    except Exception as exc:  # noqa: BLE001 - the list is extra, the audit is not
        log.warning("db: page list not recorded -- apply "
                    "db/021_document_pages.sql: %s", exc)


def document_pages(document_id: str) -> list[dict[str, Any]]:
    """Every page of a set, in order, as the last plan pass named them. Empty
    for a set no plan pass has listed yet."""
    try:
        return (client().table("document_pages")
                .select("page, number, title, unreadable")
                .eq("document_id", document_id).order("page").execute().data)
    except Exception as exc:  # noqa: BLE001 - a missing list is not worth failing over
        log.warning("db: page list not read: %s", exc)
        return []


def save_audit(document_id: str, audit: PlanAudit) -> bool:
    """Store where each door was found and what its swing measures."""
    try:
        db = client()
        document = (db.table("documents").select("id, org_id, project_id")
                    .eq("id", document_id).execute())
        if not document.data:
            return False
        org_id = document.data[0]["org_id"]
        # Pages removed while this read ran are not stored, sheet or boxes.
        from app.db import removed_pages
        audit = removed_pages.leave_out(db, document_id, audit)

        # Read before the wipe: the types people set, to put back below.
        #
        # A read of the whole set replaces everything the system placed, the
        # boxes from earlier area reads included. Only what a person did by
        # hand stands: boxes placed or moved (manual_detections, untouched
        # here), boxes removed (tombstones, below) and types set (below). An
        # area read this replaces can no longer be undone -- its undo would
        # put back boxes from before this read, on top of it.
        from app.db import areas

        typed = _types_by_hand(db, document_id)
        areas.supersede(db, document_id)
        db.table("detections").delete().eq("document_id", document_id).execute()
        db.table("sheets").delete().eq("document_id", document_id).execute()

        made = _insert("sheets", [
            {"document_id": document_id, "page": s.page, "number": s.number,
             "title": s.title, "level": s.level, "leads": s.leads,
             "scanned": s.scanned, "is_enlargement": s.is_enlargement,
             "width_pt": s.width, "height_pt": s.height}
            for s in audit.floor_plans
        ])
        sheet_id = {s.page: m["id"] for s, m in zip(audit.floor_plans, made)}
        _record_unread(db, sheet_id, audit.unread)

        # Boxes a person has already removed. The geometry pass is
        # deterministic, so without this the same wrong box is written back on
        # every audit and removed again by hand on every audit.
        dead = tombstones(document_id)
        positioned = by_position(audit)
        rows, seen, suppressed = [], set(), 0
        for door in audit.detected:
            page = door.location.page
            box = {"page": page, "door_tag": door.tag or None,
                   "x0": door.location.x0, "y0": door.location.y0,
                   "x1": door.location.x1, "y1": door.location.y1}
            if dead and is_suppressed(box, dead, positioned):
                suppressed += 1
                continue
            if page not in sheet_id:
                # Drawn on a sheet the audit did not list as a floor plan.
                # Nothing to hang it on, and inventing a sheet row would put a
                # door on a drawing we never said was one.
                continue
            key = box_key(door.tag or "", sheet_id[page], box, positioned)
            if key in seen:
                continue
            seen.add(key)
            rows.append(_detection_row(org_id, document_id, sheet_id[page], door))
        _keep_types(rows, typed, {v: k for k, v in sheet_id.items()})
        _insert("detections", rows)
        _record_walls(db, document_id, audit.detected)
        _record_pages(db, document_id, audit.pages)
        _record_marks(db, document_id, audit)

        if suppressed:
            log.info("db: %d detection(s) left out -- removed by hand earlier",
                     suppressed)
        log.info("db: stored %d detection(s) on %d sheet(s)",
                 len(rows), len(made))
        _log_run(org_id, document.data[0]["project_id"], document_id, "audit",
                 audit=audit, doors=audit.door_count)
        return True
    except NoDatabase:
        return False
    except Exception as exc:  # noqa: BLE001 - storing must not break an audit
        log.warning("db: could not store the audit: %s", exc)
        return False


# An unnumbered box keeps a person's type across a re-read where the new box's
# centre is this close to the old one's, as a fraction of the page.
_SAME_DOOR = 0.01


def _types_by_hand(db, document_id: str) -> list[dict]:
    """The door types people set on detected boxes, read before a pass
    rebuilds them -- each with its page and centre, to find the same door in
    what replaces it. [] before db/032 has been run."""
    try:
        rows = (db.table("detections")
                .select("sheet_id, door_tag, kind, swing, x0, y0, x1, y1")
                .eq("document_id", document_id).eq("kind_by_hand", True)
                .execute().data)
        if not rows:
            return []
        pages = {s["id"]: s["page"] for s in
                 db.table("sheets").select("id, page")
                 .eq("document_id", document_id).execute().data}
    except Exception as exc:  # noqa: BLE001 - see the docstring
        log.info("db: no hand-set door types read (%s)", exc)
        return []
    return [{"page": pages.get(r["sheet_id"]), "door_tag": r.get("door_tag"),
             "kind": r.get("kind"), "swing": r.get("swing"),
             "cx": ((r["x0"] or 0) + (r["x1"] or 0)) / 2,
             "cy": ((r["y0"] or 0) + (r["y1"] or 0)) / 2} for r in rows]


def _keep_types(rows: list[dict], typed: list[dict], page_of: dict[str, int]) -> None:
    """Put a type a person set back on the same door in a rebuilt set of rows.

    By number where the door has one; an unnumbered box by where it stands.
    The type is what they said the door is, and a re-read does not get to
    overrule it -- which is all the old habit of converting a retyped box to a
    hand-placed one ever bought, at the cost of its tag position and arc.
    """
    if not typed:
        return
    by_tag = {t["door_tag"]: t for t in typed if t["door_tag"]}
    loose = [t for t in typed if not t["door_tag"]]
    for row in rows:
        hit = by_tag.get(row.get("door_tag")) if row.get("door_tag") else None
        if hit is None and not row.get("door_tag"):
            cx, cy = (row["x0"] + row["x1"]) / 2, (row["y0"] + row["y1"]) / 2
            hit = next((t for t in loose if t["page"] == page_of.get(row["sheet_id"])
                        and abs(t["cx"] - cx) <= _SAME_DOOR
                        and abs(t["cy"] - cy) <= _SAME_DOOR), None)
        if hit is not None:
            row["kind"] = hit["kind"]
            row["swing"] = hit["swing"]
            row["kind_by_hand"] = True
    # One shape for every row of a bulk insert.
    if any(r.get("kind_by_hand") for r in rows):
        for row in rows:
            row.setdefault("kind_by_hand", False)


def _overlaps(a: dict, b: dict) -> bool:
    return (a["page"] == b["page"] and a["x0"] < b["x1"] and b["x0"] < a["x1"]
            and a["y0"] < b["y1"] and b["y0"] < a["y1"])


def _record_unread(db, sheet_id: dict[int, str], unread, *,
                   cleared: list[dict] | None = None) -> None:
    """Put on each sheet the parts of it the vision pass did not read.

    `cleared` are regions just read again: what was listed under them goes,
    and whatever this pass could not read takes its place. Without `cleared`
    the sheet's list is replaced outright -- a full pass rebuilt the sheet.

    Its own call, and its failure is its own: before db/031_sheet_unread.sql
    has been run the column does not exist, and that must not lose the doors.
    """
    fresh: dict[int, list[dict]] = {}
    for u in unread or []:
        fresh.setdefault(u.page, []).append(u.model_dump())
    pages = set(fresh) | ({c["page"] for c in cleared} if cleared is not None
                          else set(sheet_id))
    try:
        for page in pages:
            if page not in sheet_id:
                continue
            listed = fresh.get(page, [])
            if cleared is not None:
                before = (db.table("sheets").select("unread")
                          .eq("id", sheet_id[page]).execute().data)
                kept = [u for u in ((before[0].get("unread") if before else None) or [])
                        if not any(_overlaps(u, c) for c in cleared)]
                listed = kept + listed
            db.table("sheets").update({"unread": listed}).eq(
                "id", sheet_id[page]).execute()
    except Exception as exc:  # noqa: BLE001 - see the docstring
        log.warning("db: could not record the unread parts of the sheets "
                    "(has db/031_sheet_unread.sql been run?): %s", exc)


def save_reprocess(document_id: str, audit: PlanAudit, *,
                   pages: list[int] | None = None,
                   doors: set[str] | None = None,
                   regions: list[dict] | None = None) -> dict[str, Any] | None:
    """Store a pass a person asked for, replacing only what it was asked about.

    `save_audit` rebuilds the whole document, which is right for a pass over
    every sheet and wrong here: redoing door 117 must not wipe the 36 doors
    nobody asked about. So the detections replaced are the ones the request
    covers -- on the named sheets, of the named doors, or both -- and the rest
    stand. A door a person placed by hand on a sheet is theirs; nothing is
    written beside it there.

    Returns what changed, or None where nothing could be stored.
    """
    try:
        db = client()
        document = (db.table("documents").select("id, org_id, project_id")
                    .eq("id", document_id).execute())
        if not document.data:
            return None
        org_id = document.data[0]["org_id"]
        # Pages removed while this read ran are not stored.
        from app.db import removed_pages
        audit = removed_pages.leave_out(db, document_id, audit)
        if doors:
            # Only doors that still exist: one undone while this ran (the
            # schedule box read that added it) gets no box.
            standing = {d["door_tag"] for d in
                        (db.table("doors").select("door_tag")
                         .eq("document_id", document_id).execute().data or [])
                        if d.get("door_tag")}
            doors = doors & standing
            if not doors:
                # None left. Going on would read an empty set as "every
                # door" below and replace them all.
                log.info("db: reprocess of %s stored nothing -- the doors "
                         "asked about are gone", document_id)
                return {"replaced": 0, "added": 0, "kept_hand_placed": [],
                        "left_out_removed": 0}
            audit = audit.model_copy(update={
                "detected": [d for d in audit.detected if d.tag in doors]})

        # Sheets are added, never rebuilt: manual boxes key on the page, but
        # the frontend holds sheet ids, and a sheet nobody asked about keeps
        # its own.
        existing = (db.table("sheets").select("*")
                    .eq("document_id", document_id).execute().data)
        sheet_id = {s["page"]: s["id"] for s in existing}
        new = [s for s in audit.floor_plans if s.page not in sheet_id]
        made = _insert("sheets", [
            {"document_id": document_id, "page": s.page, "number": s.number,
             "title": s.title, "level": s.level, "leads": s.leads,
             "scanned": s.scanned, "is_enlargement": s.is_enlargement,
             "width_pt": s.width, "height_pt": s.height}
            for s in new
        ])
        sheet_id.update({s.page: m["id"] for s, m in zip(new, made)})
        for s in audit.floor_plans:
            if s.scanned and s not in new:
                db.table("sheets").update({"scanned": True, "leads": True}).eq(
                    "id", sheet_id[s.page]).execute()

        asked_sheets = {sheet_id[p] for p in pages if p in sheet_id} if pages else None
        page_of = {v: k for k, v in sheet_id.items()}

        def in_region(det: dict) -> bool:
            # The rest of a sheet: only boxes inside the parts read again are
            # replaced. Replacing the whole sheet would drop every door the
            # first read found outside them.
            if not regions:
                return True
            cx = ((det.get("x0") or 0) + (det.get("x1") or 0)) / 2
            cy = ((det.get("y0") or 0) + (det.get("y1") or 0)) / 2
            page = page_of.get(det["sheet_id"])
            return any(r["page"] == page and r["x0"] <= cx <= r["x1"]
                       and r["y0"] <= cy <= r["y1"] for r in regions)

        def covered(det: dict) -> bool:
            return ((asked_sheets is None or det["sheet_id"] in asked_sheets)
                    and (not doors or det.get("door_tag") in doors)
                    and in_region(det))

        current = (db.table("detections")
                   .select("id, sheet_id, door_tag, is_primary, x0, y0, x1, y1")
                   .eq("document_id", document_id).execute().data)
        replaced = [d["id"] for d in current if covered(d)]
        typed = _types_by_hand(db, document_id)
        for start in range(0, len(replaced), _BATCH):
            db.table("detections").delete().in_(
                "id", replaced[start:start + _BATCH]).execute()

        dead = tombstones(document_id)
        hand = [m for m in manual_detections(document_id) if m.get("door_tag")]
        positioned = by_position(audit)
        rows, seen, kept, suppressed = [], set(), set(), 0
        for door in audit.detected:
            page = door.location.page
            box = {"page": page, "door_tag": door.tag or None,
                   "x0": door.location.x0, "y0": door.location.y0,
                   "x1": door.location.x1, "y1": door.location.y1}
            if dead and is_suppressed(box, dead, positioned):
                suppressed += 1
                continue
            if placed_by_hand(page, door, hand, positioned):
                kept.add(door.tag)
                continue
            if page not in sheet_id:
                continue
            key = box_key(door.tag or "", sheet_id[page], box, positioned)
            if key in seen:
                continue
            seen.add(key)
            rows.append(_detection_row(org_id, document_id, sheet_id[page], door))

        # A door now primary on the sheet it was redone on is no longer primary
        # on the sheet it was left on, or it is counted twice. Not in a type
        # set, where a mark primary here and there is two doors.
        primary = ({r["door_tag"] for r in rows if r["is_primary"] and r["door_tag"]}
                   if not positioned else set())
        gone = set(replaced)
        demote = [d["id"] for d in current if d["id"] not in gone
                  and d.get("is_primary") and d.get("door_tag") in primary]
        if demote:
            db.table("detections").update({"is_primary": False}).in_(
                "id", demote).execute()

        _keep_types(rows, typed, page_of)
        _insert("detections", rows)
        written = {r["door_tag"] for r in rows if r["door_tag"]}
        _record_walls(db, document_id,
                      [d for d in audit.detected if d.tag in written])
        _record_pages(db, document_id, audit.pages)
        _record_marks(db, document_id, audit)
        # What was read again is no longer unread; what this pass could not
        # read is. A whole sheet read again clears that sheet's list.
        if regions:
            cleared = regions
        elif pages:
            cleared = [{"page": p, "x0": 0.0, "y0": 0.0, "x1": 1.0, "y1": 1.0}
                       for p in pages]
        else:
            cleared = []
        _record_unread(db, sheet_id, audit.unread, cleared=cleared)

        log.info("db: reprocess replaced %d detection(s) with %d; %d left as "
                 "placed by hand, %d left out as removed by hand",
                 len(replaced), len(rows), len(kept), suppressed)
        _log_run(org_id, document.data[0]["project_id"], document_id, "audit",
                 audit=audit, doors=audit.door_count)
        return {"replaced": len(replaced), "added": len(rows),
                "kept_hand_placed": sorted(kept), "left_out_removed": suppressed}
    except NoDatabase:
        return None
    except Exception as exc:  # noqa: BLE001 - storing must not break a pass
        log.warning("db: could not store the reprocess: %s", exc)
        return None


# --------------------------------------------------------------------------- #
# what it cost and found
# --------------------------------------------------------------------------- #

def _log_run(org_id: str, project_id: str, document_id: str, kind: str, *,
             result: ExtractionResult | None = None,
             audit: PlanAudit | None = None, doors: int = 0) -> None:
    """One summary row per read. Nothing joins to it.

    That is the point: it keeps the history that makes "did last night's change
    help?" answerable, without putting a second copy of every door in the
    database and reopening the question of which copy is the door.
    """
    settings = get_settings()
    row: dict[str, Any] = {
        "org_id": org_id, "project_id": project_id, "document_id": document_id,
        "kind": kind, "app_version": settings.app_version,
        "doors_scheduled": doors,
    }
    if result is not None:
        row.update(method=result.method.value,
                   pages_scanned=result.pages_scanned,
                   duration_ms=result.duration_ms,
                   warnings=result.warnings,
                   model=result.ai_model or None,
                   cost_usd=result.ai_cost_usd)
    if audit is not None:
        counted = [d for d in audit.detected if d.primary]
        row.update(pages_scanned=audit.pages_scanned,
                   duration_ms=audit.duration_ms,
                   doors_located=len(audit.located),
                   swings_measured=sum(1 for d in counted if d.arc),
                   warnings=audit.warnings)
        if audit.scan_cost:
            row.update(model=audit.scan_cost.model,
                       cost_usd=audit.scan_cost.estimated_usd,
                       tiles_sent=audit.scan_cost.tiles_sent)
    try:
        client().table("run_log").insert(row).execute()
    except Exception as exc:  # noqa: BLE001 - a missing log entry is not fatal
        log.warning("db: could not write the run log: %s", exc)
