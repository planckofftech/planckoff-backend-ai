"""Background reads and plan passes, taken from the jobs table (db/042).

A job of twenty-two drawing sets is read one set at a time -- two at once is
an out-of-memory kill on the host -- and each set's doors are then located on
its plans, one at a time too. All of that waiting used to live in the memory
of the server that took the uploads, and a deploy, a crash or a scale-down an
hour in lost every job still waiting. Nothing ever ran them.

Now a job carries what it runs with, and every server takes waiting jobs from
the table, oldest first, as it has room:

- Taking one is a single locked update (claim_reading_job): two servers asking
  at once get different jobs.
- A running job beats every 30 seconds. One silent for ten minutes -- its
  server died -- is taken by another server, or by its own once it is back.
- A server stopping in the ordinary way, a deploy, hands its running jobs
  back at once, without counting the try.
- A job is taken at most twice. A set that takes the server down with it is
  then failed, rather than taken by every server in turn.
- Plan passes on one set still run in the order they were asked for.

Before db/042 is run, or with JOB_QUEUE=false, `enqueue` says no and the
caller runs the job in its own memory, as before.

Reading a box drawn on a plan or a schedule (app/api/areas.py,
schedule_areas.py) goes through here too. Run again after its server stopped,
one whose result was already saved is not saved twice -- see those modules.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
import uuid
from typing import Any

from app.config import get_settings
from app.db import store

log = logging.getLogger(__name__)

# This server, as the jobs table knows it.
WORKER = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

# What a person waiting is told when a job was taken as often as it may be.
# What happened, never why.
_GAVE_UP = {
    "plan": "Locating doors on the plans did not finish. Please try again.",
    "schedule_area": "Reading this part of the schedule did not finish. "
                     "Please try again.",
}
_GAVE_UP_READ = "Reading this drawing set did not finish. Please upload it again."

# Whether db/042 has been run: known once true; looked at again after a while
# when false, so running it later needs no restart.
_READY_RECHECK_S = 60.0
_ready: bool | None = None
_ready_checked = 0.0

_wake: asyncio.Event | None = None
_loop_task: asyncio.Task | None = None
_running: dict[str, tuple[asyncio.Task, int]] = {}
_stopping = False


def _enabled() -> bool:
    return get_settings().job_queue


def ready() -> bool:
    """Whether jobs go through the queue: switched on, and db/042 run."""
    global _ready, _ready_checked
    if not _enabled():
        return False
    if _ready or (_ready is False
                  and time.monotonic() - _ready_checked < _READY_RECHECK_S):
        return bool(_ready)
    try:
        _ready = store.queue_ready()
    except Exception as exc:  # noqa: BLE001 - no queue is the old behaviour
        log.info("job queue unavailable: %s", exc)
        _ready = False
    _ready_checked = time.monotonic()
    if not _ready:
        log.info("job queue off: db/042 has not been run")
    return _ready


def source_key(job_id: str) -> str | None:
    """The stored file a job was opened for."""
    job = store.get_job(job_id)
    return (job or {}).get("source_key")


def enqueue(job_id: str, run: str, params: dict[str, Any], *,
            needs_key: bool = False) -> bool:
    """Hand a job to the queue. False where it cannot go there -- the caller
    then runs it in its own memory.

    `run` names the work: "read" or "plan". `needs_key`: the job reads a
    stored file, so one with no stored file cannot be run by another server.
    """
    if not job_id or not ready():
        return False
    try:
        params = dict(params, run=run)
        if needs_key and not params.get("key"):
            params["key"] = source_key(job_id)
            if not params["key"]:
                return False
        store.enqueue_job(job_id, params)
    except Exception as exc:  # noqa: BLE001 - run in memory instead
        log.warning("job %s not queued, running here: %s", job_id, exc)
        return False
    log.info("job %s queued (%s)", job_id, run)
    if _wake is not None:
        _wake.set()
    return True


async def _work(job: dict[str, Any]) -> None:
    """Run one job taken from the table."""
    from app.api import storage
    from app.schemas import DoorRow

    params = dict(job.get("params") or {})
    run = params.pop("run", None)
    if run == "read":
        await storage._read_job(job["id"], **params)
    elif run == "plan":
        rows = [DoorRow(**r) for r in params.pop("rows", None) or []]
        doors = params.pop("doors", None)
        await storage._plan_pass(
            params.pop("document_id"), None, rows, params.pop("schedule_page", None),
            job["id"], key=params.pop("key"), doors=set(doors) if doors else None,
            **params)
    elif run == "plan_area":
        from app.api import areas

        rows = [DoorRow(**r) for r in params.pop("rows", None) or []]
        await areas._read_area(params.pop("area_id"), params.pop("document_id"),
                               params.pop("key"), rows, params.pop("schedule_page"),
                               job["id"], **params)
    elif run == "schedule_area":
        from app.api import schedule_areas

        await schedule_areas._read_boxes(params["read_id"], params["document_id"],
                                         params["key"], job["id"], params["drawn"])
    else:
        raise ValueError(f"unknown job work {run!r}")


def _give_up(job: dict[str, Any]) -> None:
    """Fail a job, and the area read it was, so neither says reading for ever."""
    message = _GAVE_UP.get(job.get("kind"), _GAVE_UP_READ)
    store.finish_job(job["id"], "failed", message=message,
                     document_id=job.get("document_id"))
    params = job.get("params") or {}
    try:
        if params.get("run") == "plan_area":
            from app.db import areas
            areas.update(params["area_id"], status="failed", message=message)
        elif params.get("run") == "schedule_area":
            from app.db import schedule_areas
            schedule_areas.update(params["read_id"], status="failed", message=message)
    except Exception as exc:  # noqa: BLE001 - the job says it either way
        log.info("job %s: area read not marked failed: %s", job["id"], exc)


async def _beat(job_id: str) -> None:
    while True:
        await asyncio.sleep(store.HEARTBEAT_SECONDS)
        try:
            await asyncio.to_thread(store.beat, job_id, WORKER)
        except Exception as exc:  # noqa: BLE001 - the next beat may get through
            log.info("job %s: heartbeat not recorded: %s", job_id, exc)


async def _run(job: dict[str, Any]) -> None:
    job_id = job["id"]
    beating = asyncio.get_running_loop().create_task(_beat(job_id))
    started = time.perf_counter()
    log.info("job %s taken (%s, try %d)", job_id,
             (job.get("params") or {}).get("run"), job.get("attempts") or 1)
    try:
        await _work(job)
    except Exception as exc:  # noqa: BLE001 - each work records its own end
        log.warning("job %s failed after %.0f s: %s", job_id,
                    time.perf_counter() - started, exc)
        try:
            await asyncio.to_thread(_give_up, job)
        except Exception:  # noqa: BLE001 - the sweep covers it
            pass
    finally:
        beating.cancel()
        _running.pop(job_id, None)
        if _wake is not None:
            _wake.set()


async def _give_up_spent() -> None:
    """Fail the jobs taken as often as they may be whose server went silent."""
    try:
        spent = await asyncio.to_thread(store.spent_jobs)
    except Exception as exc:  # noqa: BLE001 - looked at again next round
        log.info("job queue: spent jobs not checked: %s", exc)
        return
    for job in spent:
        try:
            await asyncio.to_thread(_give_up, job)
            log.warning("job %s given up after %d tries", job["id"],
                        job.get("attempts") or 0)
        except Exception as exc:  # noqa: BLE001
            log.info("job %s not given up: %s", job["id"], exc)


_SWEEP_S = 60.0


async def _serve() -> None:
    """Take waiting jobs as this server has room, until it stops."""
    slots = max(1, get_settings().max_concurrent_extractions)
    swept = 0.0
    while not _stopping:
        assert _wake is not None
        # Cleared before looking, so a job queued while this looks is not
        # missed until the next poll.
        _wake.clear()
        try:
            if await asyncio.to_thread(ready):
                if time.monotonic() - swept >= _SWEEP_S:
                    swept = time.monotonic()
                    await _give_up_spent()
                while len(_running) < slots and not _stopping:
                    try:
                        job = await asyncio.to_thread(store.claim_job, WORKER)
                    except Exception as exc:  # noqa: BLE001 - next round
                        log.info("job queue: nothing taken: %s", exc)
                        break
                    if not job:
                        break
                    task = asyncio.get_running_loop().create_task(_run(job))
                    _running[job["id"]] = (task, int(job.get("attempts") or 1))
        except Exception as exc:  # noqa: BLE001 - a server that stops taking
            # jobs without a word is worse than one round missed.
            log.warning("job queue: round failed: %s", exc)
        try:
            await asyncio.wait_for(_wake.wait(), get_settings().job_poll_seconds)
        except asyncio.TimeoutError:
            pass


def start() -> None:
    """Start taking jobs. Called once the server is up."""
    global _wake, _loop_task, _stopping
    if not _enabled() or _loop_task is not None:
        return
    _stopping = False
    _wake = asyncio.Event()
    _loop_task = asyncio.get_running_loop().create_task(_serve())
    log.info("job queue: serving as %s", WORKER)


async def stop() -> None:
    """Stop taking jobs, and hand the running ones back for the next server.

    The work itself goes on in its thread until the process ends, and may
    even finish; the job is then taken again and run once more, which only
    stores the same answer twice. Better than a deploy losing it."""
    global _loop_task, _stopping
    _stopping = True
    if _wake is not None:
        _wake.set()
    if _loop_task is not None:
        _loop_task.cancel()
        _loop_task = None
    for job_id, (_task, attempts) in list(_running.items()):
        try:
            await asyncio.to_thread(store.hand_back, job_id, WORKER, attempts)
            log.info("job %s handed back", job_id)
        except Exception as exc:  # noqa: BLE001 - taken again once it is silent
            log.info("job %s not handed back: %s", job_id, exc)
