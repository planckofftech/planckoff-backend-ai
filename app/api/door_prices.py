"""Door & frame AI pricing endpoints (in-memory, zero DB writes)."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any
 
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.api.deps import require_api_key
from app.config import get_settings
from app.db.files import NoFileStore
from app.price_book import door_pricing

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["door-prices"], dependencies=[Depends(require_api_key)])

# In-memory run store (no DB writes for initial testing)
_RUNS: dict[str, dict[str, Any]] = {}
_ACTIVE_TASKS: set[asyncio.Task] = set()


class DoorPriceItemInput(BaseModel):
    id: str
    doorTag: str = ""
    doorManufacturer: str = ""
    frameManufacturer: str = ""
    hardwareSetCost: float = 0.0
    quantity: float | None = 1
    width: float | str | None = None
    widthDisplay: str | None = None
    height: float | str | None = None
    heightDisplay: str | None = None
    thickness: float | str | None = None
    thicknessDisplay: str | None = None
    doorMaterial: str | None = None
    doorCore: str | None = None
    doorCoreType: str | None = None
    doorFace: str | None = None
    doorFaceType: str | None = None
    doorGauge: str | None = None
    doorEdge: str | None = None
    doorFinish: str | None = None
    fireRating: str | None = None
    stcRating: str | None = None
    leafCount: int | str | None = None
    leafCountDisplay: str | None = None
    liteKitType: str | None = None
    liteKitSize: str | None = None
    louverType: str | None = None
    louverSize: str | None = None
    frameMaterial: str | None = None
    frameProfile: str | None = None
    frameGauge: str | None = None
    throatThickness: str | None = None
    frameAssembly: str | None = None
    frameAnchor: str | None = None
    frameFinish: str | None = None
    wallType: str | None = None


class DoorAiPriceRequest(BaseModel):
    project_id: str = Field(..., min_length=1)
    doors: list[DoorPriceItemInput] = Field(..., min_length=1, max_length=500)


@router.get("/door-price-books")
async def get_door_price_books() -> dict[str, Any]:
    """List available Door & Frame manufacturers and their ordered R2 PDFs."""
    try:
        books = await asyncio.to_thread(door_pricing.list_door_books)
    except NoFileStore as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"R2 storage is not configured: {exc}",
        ) from exc
    return {
        "manufacturers": list(books.keys()),
        "books": books,
    }


async def _execute_run(run_id: str, doors: list[dict[str, Any]]) -> None:
    run = _RUNS[run_id]
    settings = get_settings()
    model = settings.ai_price

    try:
        books_by_maker = await asyncio.to_thread(door_pricing.list_door_books)
        spec_cache: dict[str, door_pricing.ComponentQuote] = {}
        sem = asyncio.Semaphore(3)

        async def _one(door: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                res = await door_pricing.price_door_row(door, books_by_maker, model, spec_cache=spec_cache)
                run["progress"]["done"] += 1
                run["results"].append(res)
                return res

        await asyncio.gather(*(_one(d) for d in doors))
        run["status"] = "done"
    except Exception as exc:  # noqa: BLE001
        log.exception("Door AI price run %s failed", run_id)
        run["status"] = "failed"
        run["error"] = f"{type(exc).__name__}: {exc}"


@router.post("/door-prices/ai-price", status_code=status.HTTP_202_ACCEPTED)
async def start_door_ai_price(body: DoorAiPriceRequest) -> dict[str, Any]:
    """Start an in-memory AI pricing run for the given doors."""
    if not get_settings().ai_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI not configured: OPENROUTER_API_KEY is not set",
        )

    run_id = str(uuid.uuid4())
    doors_dicts = [d.model_dump() for d in body.doors]
    _RUNS[run_id] = {
        "run_id": run_id,
        "project_id": body.project_id,
        "status": "running",
        "progress": {"done": 0, "total": len(doors_dicts)},
        "results": [],
        "error": None,
    }

    task = asyncio.create_task(_execute_run(run_id, doors_dicts))
    _ACTIVE_TASKS.add(task)
    task.add_done_callback(_ACTIVE_TASKS.discard)

    return {"run_id": run_id}


@router.get("/door-prices/ai-price/{run_id}")
async def get_door_ai_price_run(run_id: str) -> dict[str, Any]:
    """Poll an in-memory door AI pricing run."""
    run = _RUNS.get(run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Door pricing run not found (note: runs are in-memory and reset on server restart).",
        )
    return run
