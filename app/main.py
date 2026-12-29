import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api import job_queue
from app.api.areas import router as areas_router
from app.api.price_watch import router as price_watch_router
from app.api.prices import router as prices_router
from app.api.door_prices import router as door_prices_router
from app.api.routes import router
from app.api.pages import router as pages_router
from app.api.schedule_areas import router as schedule_areas_router
from app.api.storage import router as storage_router
from app.api.thumbnails import router as thumbnails_router
from app.api.full_pages import router as full_pages_router
from app.config import get_settings

settings = get_settings()

logging.basicConfig(
    level=settings.log_level.upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

# A placeholder key is fine on a laptop and is an open door anywhere else.
# Checked here, at import, so a misconfigured deployment fails to start instead
# of serving every takeoff to anyone who guesses the default.
if settings.require_real_api_key and settings.api_key == "dev-key":
    raise RuntimeError(
        "API_KEY is still the default 'dev-key' while REQUIRE_REAL_API_KEY is "
        "set. Refusing to start: set API_KEY to a real secret."
    )
if settings.api_key == "dev-key":
    logging.getLogger(__name__).warning(
        "API_KEY is the default 'dev-key' -- fine locally, never in a "
        "deployment. Set REQUIRE_REAL_API_KEY=true there to make this fatal."
    )

@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Background reads and plan passes waiting in the jobs table (db/042):
    # taken while this server is up, handed back when it stops.
    job_queue.start()
    try:
        yield
    finally:
        await job_queue.stop()


app = FastAPI(
    lifespan=lifespan,
    title="Planckoff Door Schedule Extraction API",
    version=__version__,
    description=(
        "Takes a construction PDF, returns the door schedule as structured JSON.\n\n"
        "Structure is recovered by code wherever it survives in the PDF; the "
        "vision model is the fallback for pages where it genuinely did not. "
        "The `method` field reports which tier produced the rows."
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router)
# Kept separate from the takeoff endpoints: one produces answers, the other
# remembers them, and the second is useless without a database while the first
# has never needed one.
app.include_router(storage_router)
# Parts of a plan a person drew around, read for their doors.
app.include_router(areas_router)
# Door schedule tables a person drew around, read on their own.
app.include_router(schedule_areas_router)
# Plan pages a person removed from a set, and putting them back.
app.include_router(pages_router)
# Small pictures of every page, for the viewer's Thumbnails panel.
app.include_router(thumbnails_router)
# Every page at viewing size, kept, so opening one is not a /preview render.
app.include_router(full_pages_router)
# Hardware list prices. Reads only what scripts/load_price_book.py stored.
app.include_router(prices_router)
# Door & frame list prices from R2 door-price-books/ (in-memory, no DB writes).
app.include_router(door_prices_router)
# Watching the makers' websites for new editions of those books.
app.include_router(price_watch_router)

