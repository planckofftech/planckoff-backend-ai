"""Door & frame AI pricing from manufacturer PDFs stored in R2.

Reads PDFs directly from R2 under `DOOR_PRICE_BOOKS_PREFIX` (default
`door-price-books/<Manufacturer>/<file>.pdf`), sorted by leading numeric
prefix (`1_...`, `2_...`, `3_...`). Searches #1 first and falls back to #2,
#3, etc. only when the item is not found in the earlier PDF.

Zero database reads or writes: all PDF caching and run state are in-memory.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.ai.client import AiUnavailableError, get_client
from app.ai.pricing import cost_usd
from app.config import get_settings
from app.db import files

log = logging.getLogger(__name__)

_CACHE_LOCK = threading.Lock()
_FETCHED_PDFS: dict[str, Path] = {}
_PDF_PAGES_CACHE: dict[str, list[str]] = {}

_PREFIX_NUM_RE = re.compile(r"^(\d+)_")


def _priority_key(filename: str) -> tuple[int, str]:
    """Sort `1_...`, `2_...`, `3_...` numerically; unprefixed files come after."""
    m = _PREFIX_NUM_RE.match(filename)
    return (int(m.group(1)), filename.lower()) if m else (999_999, filename.lower())


def list_door_books() -> dict[str, list[str]]:
    """List R2 PDFs under `door-price-books/` grouped by manufacturer, ordered by priority."""
    settings = get_settings()
    prefix = settings.door_price_books_prefix.lstrip("/")
    if prefix and not prefix.endswith("/"):
        prefix += "/"

    s3 = files.client()
    paginator = s3.get_paginator("list_objects_v2")
    by_maker: dict[str, list[tuple[tuple[int, str], str]]] = {}

    for page in paginator.paginate(Bucket=settings.r2_bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj.get("Key", "")
            if not key.lower().endswith(".pdf"):
                continue
            rel = key[len(prefix):] if key.startswith(prefix) else key
            parts = [p for p in rel.split("/") if p]
            if len(parts) < 2:
                continue
            maker = parts[0].strip()
            filename = parts[-1].strip()
            by_maker.setdefault(maker, []).append((_priority_key(filename), key))

    return {
        maker: [key for _, key in sorted(entries, key=lambda x: x[0])]
        for maker, entries in sorted(by_maker.items(), key=lambda kv: kv[0].lower())
    }


def _load_pdf_pages(r2_key: str) -> list[str]:
    """Download an R2 PDF once (cached on disk/memory) and extract text per page."""
    import fitz

    with _CACHE_LOCK:
        if r2_key in _PDF_PAGES_CACHE:
            return _PDF_PAGES_CACHE[r2_key]
        local = _FETCHED_PDFS.get(r2_key)
        if local is None or not local.exists():
            local = files.fetch(r2_key)
            _FETCHED_PDFS[r2_key] = local

    doc = fitz.open(local)
    try:
        pages = [page.get_text("text") or "" for page in doc]
    finally:
        doc.close()

    with _CACHE_LOCK:
        _PDF_PAGES_CACHE[r2_key] = pages
    return pages


_REGEX_SYNONYMS: dict[str, str] = {
    "hm": r"\b(?:hm|hollow\s*metal|steel)\b",
    "hollow metal": r"\b(?:hm|hollow\s*metal|steel)\b",
    "wd": r"\b(?:wd|wood|timber|veneer)\b",
    "al": r"\b(?:al|aluminum)\b",
    "kd": r"\b(?:kd|k\.?d\.?|knock\s*down)\b",
    "single": r"\b(?:single|sgl)\b",
    "pair": r"\b(?:pair|double|dbl)\b",
    "flush": r"\b(?:flush|plain)\b",
    "honeycomb": r"\bhoney\s*comb\b",
    "polystyrene": r"\bpoly\s*styrene\b",
    "particleboard": r"\bparticle\s*board\b",
    "particle board": r"\bparticle\s*board\b",
}


def _build_regex_patterns(component: str, attrs: dict[str, Any]) -> list[re.Pattern[str]]:
    """Build compiled regex patterns for word and Division-08 spec matching."""
    patterns: list[re.Pattern[str]] = []
    seen: set[str] = set()

    def _add(expr: str) -> None:
        if expr in seen:
            return
        seen.add(expr)
        try:
            patterns.append(re.compile(expr, re.IGNORECASE))
        except re.error:
            pass

    _add(rf"\b{re.escape(component)}s?\b")

    for _, v in attrs.items():
        if v is None:
            continue
        s = str(v).strip()
        low = s.lower()
        if not s or low in {"-", "--", "n/a", "none", "tbd"}:
            continue

        # Direct synonym expansion (e.g. HM -> hollow metal, 18GA -> 18 ga/gauge)
        if low in _REGEX_SYNONYMS:
            _add(_REGEX_SYNONYMS[low])

        # Gauge pattern: "18GA" / "18 GA" -> matches 18GA, 18 GA, 18-Gauge, 18 Ga.
        m_ga = re.fullmatch(r"(\d{1,2})\s*ga(?:uge)?\.?", low)
        if m_ga:
            num = m_ga.group(1)
            _add(rf"\b{num}\s*[- ]?ga(?:uge)?\.?\b")

        # Feet-inches pattern: "3'-0\"" -> matches 3'-0", 3'0", 3'-0, 3' 0"
        m_ft = re.fullmatch(r"(\d+)\s*['’]\s*-?\s*(\d+)\s*[\"”]?", low)
        if m_ft:
            ft, inch = m_ft.group(1), m_ft.group(2)
            _add(rf"\b{ft}\s*['’]\s*-?\s*{inch}\s*[\"”]?")

        # Fractional inch pattern: "1-3/4\"" or "5-3/4\"" -> matches 1-3/4, 1 3/4, 1.75
        m_frac = re.fullmatch(r"(\d+)\s*[-\s]\s*(\d+/\d+)\s*[\"”]?", low)
        if m_frac:
            whole, frac = m_frac.group(1), re.escape(m_frac.group(2))
            _add(rf"\b{whole}\s*[-\s]\s*{frac}")

        # Word-boundary regex for each meaningful token (avoids partial-word false positives)
        for tok in re.split(r"[\s/,\-\"'’”()]+", low):
            if len(tok) < 2:
                continue
            if tok in _REGEX_SYNONYMS:
                _add(_REGEX_SYNONYMS[tok])
            else:
                _add(rf"\b{re.escape(tok)}\b")

    return patterns


def _score_pages(pages: list[str], component: str, attrs: dict[str, Any], max_pages: int = 10) -> list[tuple[int, str]]:
    """Select the most relevant pages from a price book using regex word/spec matching."""
    patterns = _build_regex_patterns(component, attrs)

    # Always include first 2 pages (TOC / general rules) + top-scoring pages
    scored: list[tuple[int, int]] = []
    for idx, text in enumerate(pages, 1):
        if not text.strip():
            continue
        score = sum(1 for pat in patterns if pat.search(text))
        # Boost pages that actually contain dollar figures or numeric price tables
        if "$" in text or re.search(r"\b\d{2,4}(?:\.\d{2})?\b", text):
            score += 2
        if score > 0:
            scored.append((score, idx))

    scored.sort(key=lambda x: (-x[0], x[1]))
    chosen_nums = sorted({1, 2} & set(range(1, len(pages) + 1)) | {idx for _, idx in scored[:max_pages]})
    return [(n, pages[n - 1][:6000]) for n in chosen_nums]


@dataclass
class ComponentQuote:
    component: str  # "door" | "frame"
    manufacturer: str
    status: str     # "found" | "missing_variable" | "not_found" | "skipped"
    price: float | None = None
    book_key: str | None = None
    pages: list[int] = field(default_factory=list)
    section: str = ""
    missing_variables: list[str] = field(default_factory=list)
    notes: str = ""


_SYSTEM_PROMPT = (
    "You are an expert Division 08 commercial door & frame estimator. "
    "Given a door or frame specification and excerpted pages from a manufacturer's price book PDF, "
    "determine the list price strictly from the printed tables and adders.\n\n"
    "Return ONLY valid JSON with this exact shape:\n"
    "{\n"
    '  "status": "found" | "missing_variable" | "not_in_book",\n'
    '  "price": <number or null>,\n'
    '  "pages": [<integer pdf page numbers used>],\n'
    '  "section": "<short section or table heading from the PDF page, e.g. \'Flush HM Doors - 18 Ga\' or \'Series AS Frames\'>",\n'
    '  "missing_variables": [<exact attribute names missing from the row that are required to price it, e.g. "thickness", "fireRating", "frameGauge", "throatThickness", "width", "height">],\n'
    '  "notes": "<brief explanation with base price + adders or why not found>"\n'
    "}\n\n"
    "Rules:\n"
    "- Never invent a price. If the pages do not cover this product/material at all, return status \"not_in_book\".\n"
    "- If the product IS in the pages, but a required attribute (like thickness, fireRating, gauge, width, height) is missing/empty in the input row and changes the price, return status \"missing_variable\" and list the missing attribute name(s).\n"
    "- If found, return status \"found\" and the exact calculated list price as a number."
)


async def _ask_ai_for_book(
    component: str,
    manufacturer: str,
    book_key: str,
    attrs: dict[str, Any],
    page_excerpts: list[tuple[int, str]],
    model: str,
) -> ComponentQuote:
    client = get_client()
    pages_block = "\n\n".join(f"--- PDF PAGE {n} ---\n{txt}" for n, txt in page_excerpts)
    user_prompt = (
        f"Component to price: {component.upper()}\n"
        f"Manufacturer: {manufacturer}\n"
        f"Price Book File: {book_key}\n"
        f"Row Attributes:\n{json.dumps(attrs, indent=2)}\n\n"
        f"Price Book Pages:\n{pages_block}"
    )

    resp = await client.chat.completions.create(
        model=model,
        temperature=0,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
    )
    usage = resp.usage
    if usage:
        usd = cost_usd(model, usage.prompt_tokens or 0, usage.completion_tokens or 0)
        log.info(
            "door_pricing AI call: %s %s (%s) in=%d out=%d usd=$%.5f",
            manufacturer, component, book_key,
            usage.prompt_tokens or 0, usage.completion_tokens or 0, usd,
        )

    raw = (resp.choices[0].message.content or "").strip()
    data = json.loads(raw) if raw else {}
    status = str(data.get("status") or "not_in_book")
    price_val = data.get("price")
    price = float(price_val) if isinstance(price_val, (int, float)) and price_val >= 0 else None
    pages = [int(p) for p in data.get("pages", []) if isinstance(p, (int, float))]
    section = str(data.get("section") or "").strip()
    missing = [str(m) for m in data.get("missing_variables", []) if m]
    notes = str(data.get("notes") or "")

    return ComponentQuote(
        component=component,
        manufacturer=manufacturer,
        status=status,
        price=price,
        book_key=book_key,
        pages=pages,
        section=section,
        missing_variables=missing,
        notes=notes,
    )


async def price_component(
    component: str,
    manufacturer: str,
    attrs: dict[str, Any],
    books_by_maker: dict[str, list[str]],
    model: str,
    spec_cache: dict[str, ComponentQuote] | None = None,
) -> ComponentQuote:
    """Search manufacturer's PDFs in priority order (1_, 2_, 3_...) until found."""
    maker_clean = (manufacturer or "").strip()
    if not maker_clean:
        return ComponentQuote(component=component, manufacturer="", status="skipped")

    # Deduplicate identical specs within the same run to avoid redundant OpenRouter calls
    cache_key: str | None = None
    if spec_cache is not None:
        norm_attrs = {k: v for k, v in attrs.items() if k not in {"doorTag", "quantity"} and v not in (None, "")}
        cache_key = f"{component}|{maker_clean.lower()}|{json.dumps(norm_attrs, sort_keys=True)}"
        if cache_key in spec_cache:
            return spec_cache[cache_key]

    # Case-insensitive lookup of manufacturer folder in R2
    book_keys: list[str] = []
    for k, v in books_by_maker.items():
        if k.lower() == maker_clean.lower():
            book_keys = v
            break

    if not book_keys:
        quote = ComponentQuote(
            component=component,
            manufacturer=maker_clean,
            status="not_found",
            notes=f"No PDFs found in R2 for '{maker_clean}'",
        )
        if spec_cache is not None and cache_key is not None:
            spec_cache[cache_key] = quote
        return quote

    for book_key in book_keys:
        pages = _load_pdf_pages(book_key)
        excerpts = _score_pages(pages, component, attrs)
        if not excerpts:
            continue
        quote = await _ask_ai_for_book(component, maker_clean, book_key, attrs, excerpts, model)
        if quote.status in ("found", "missing_variable"):
            if spec_cache is not None and cache_key is not None:
                spec_cache[cache_key] = quote
            return quote
        # If "not_in_book", continue to next PDF (2_, 3_, ...)

    quote = ComponentQuote(
        component=component,
        manufacturer=maker_clean,
        status="not_found",
        notes=f"Checked {len(book_keys)} PDF(s) for '{maker_clean}'; item not found.",
    )
    if spec_cache is not None and cache_key is not None:
        spec_cache[cache_key] = quote
    return quote


def _component_result(q: ComponentQuote, maker: str) -> dict[str, Any]:
    """Convert a ComponentQuote to independent UI status/price/citation fields."""
    if not maker or q.status == "skipped":
        return {
            "status": None,
            "price": None,
            "missing": [],
            "book": None,
            "pages": [],
            "section": "",
            "notes": "",
        }
    if q.status == "found" and q.price is not None:
        return {
            "status": "confirm",
            "price": round(q.price, 2),
            "missing": [],
            "book": q.book_key,
            "pages": q.pages,
            "section": q.section,
            "notes": q.notes,
        }
    missing = q.missing_variables if q.status == "missing_variable" and q.missing_variables else ["priceNotFoundInBook"]
    return {
        "status": "missing",
        "price": None,
        "missing": missing,
        "book": q.book_key,
        "pages": q.pages,
        "section": q.section,
        "notes": q.notes,
    }


async def price_door_row(
    door: dict[str, Any],
    books_by_maker: dict[str, list[str]],
    model: str,
    spec_cache: dict[str, ComponentQuote] | None = None,
) -> dict[str, Any]:
    """Price Door and Frame independently from R2 PDFs (no cumulative sum)."""
    door_maker = str(door.get("doorManufacturer") or "").strip()
    frame_maker = str(door.get("frameManufacturer") or "").strip()

    door_attrs = {
        "doorTag": door.get("doorTag"),
        "quantity": door.get("quantity") or 1,
        "width": door.get("widthDisplay") or door.get("width"),
        "height": door.get("heightDisplay") or door.get("height"),
        "thickness": door.get("thicknessDisplay") or door.get("thickness"),
        "doorMaterial": door.get("doorMaterial"),
        "doorCore": door.get("doorCore") or door.get("doorCoreType"),
        "doorFace": door.get("doorFace") or door.get("doorFaceType"),
        "doorGauge": door.get("doorGauge"),
        "doorEdge": door.get("doorEdge"),
        "doorFinish": door.get("doorFinish"),
        "fireRating": door.get("fireRating"),
        "stcRating": door.get("stcRating"),
        "leafCount": door.get("leafCountDisplay") or door.get("leafCount"),
        "liteKitType": door.get("liteKitType"),
        "liteKitSize": door.get("liteKitSize"),
        "louverType": door.get("louverType"),
        "louverSize": door.get("louverSize"),
    }

    frame_attrs = {
        "doorTag": door.get("doorTag"),
        "width": door.get("widthDisplay") or door.get("width"),
        "height": door.get("heightDisplay") or door.get("height"),
        "fireRating": door.get("fireRating"),
        "frameMaterial": door.get("frameMaterial"),
        "frameProfile": door.get("frameProfile"),
        "frameGauge": door.get("frameGauge"),
        "throatThickness": door.get("throatThickness"),
        "frameAssembly": door.get("frameAssembly"),
        "frameAnchor": door.get("frameAnchor"),
        "frameFinish": door.get("frameFinish"),
        "wallType": door.get("wallType"),
    }

    door_q = await price_component("door", door_maker, door_attrs, books_by_maker, model, spec_cache=spec_cache)
    frame_q = await price_component("frame", frame_maker, frame_attrs, books_by_maker, model, spec_cache=spec_cache)

    d_res = _component_result(door_q, door_maker)
    f_res = _component_result(frame_q, frame_maker)

    log.info(
        "[DoorPricing] doorTag=%s | doorStatus=%s doorPrice=%s (p.%s %s) | frameStatus=%s framePrice=%s (p.%s %s)",
        door.get("doorTag"),
        d_res["status"],
        d_res["price"],
        d_res["pages"],
        d_res["section"],
        f_res["status"],
        f_res["price"],
        f_res["pages"],
        f_res["section"],
    )

    return {
        "doorId": door.get("id"),
        "doorTag": door.get("doorTag"),
        "doorStatus": d_res["status"],
        "doorPrice": d_res["price"],
        "doorMissingVariables": d_res["missing"],
        "doorBook": d_res["book"],
        "doorPages": d_res["pages"],
        "doorSection": d_res["section"],
        "doorNotes": d_res["notes"],
        "frameStatus": f_res["status"],
        "framePrice": f_res["price"],
        "frameMissingVariables": f_res["missing"],
        "frameBook": f_res["book"],
        "framePages": f_res["pages"],
        "frameSection": f_res["section"],
        "frameNotes": f_res["notes"],
    }
