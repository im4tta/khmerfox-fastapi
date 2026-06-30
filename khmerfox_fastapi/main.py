"""FastAPI port of the KhmerFox web UI.

Wraps khmerfox's existing scraping core (Config, GmapsScraper, export_places)
behind a FastAPI app instead of Flask, so it can be deployed to FastAPI Cloud.
The frontend (HTML/CSS/JS dashboard) is unchanged from the original UI.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

# Patch Playwright's Node.js driver to strip isMobile/deviceScaleFactor from
# setDefaultViewport (Camoufox Firefox fork doesn't support these params).
_site = Path(__file__).resolve().parent.parent / ".venv"
# Check common site-packages paths (local dev + Docker/Cloud)
_pw_core_candidates = [
    _site / "Lib/site-packages/playwright/driver/package/lib/coreBundle.js",  # Windows
    _site / "lib/python3.12/site-packages/playwright/driver/package/lib/coreBundle.js",  # Linux 3.12
    _site / "lib/python3.13/site-packages/playwright/driver/package/lib/coreBundle.js",  # Linux 3.13
]
_pw_core = next((p for p in _pw_core_candidates if p.is_file()), None)
if _pw_core:
    src = _pw_core.read_bytes()
    old = b"deviceScaleFactor: this._options.deviceScaleFactor || 1,\n          isMobile: !!this._options.isMobile"
    new = b"// patched: deviceScaleFactor & isMobile removed (Camoufox compat)"
    if old in src:
        _pw_core.write_bytes(src.replace(old, new))

import json
import logging
import os
import re
import threading
from dataclasses import asdict
from datetime import datetime
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from khmerfox.core import AVAILABLE_FIELDS, DATA_DIR, Config, GmapsScraper, export_places
from pydantic import BaseModel, Field

from khmerfox_fastapi.ui import render_index

app = FastAPI(
    title="KhmerFox",
    description="Cambodia-focused Google Maps scraper — web UI & API",
    version="0.1.0",
)

MAX_LOGS = 1000
# A plain threading.Lock is used (rather than asyncio.Lock) because the
# logging.Handler.emit() callback below is invoked synchronously and can't
# await a lock; this lock is only ever held briefly, never across an await.
_lock = threading.Lock()
_state: dict[str, Any] = {
    "running": False,
    "config": None,
    "paths": [],
    "error": None,
    "started_at": None,
    "finished_at": None,
    "places_found": 0,
    "places_scraped": 0,
    "places_data": [],
    "stop_event": None,
}
_logs: list[str] = []


class _MemHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        msg = self.format(record)
        with _lock:
            _logs.append(msg)
            if len(_logs) > MAX_LOGS:
                _logs.pop(0)


class ScrapeRequest(BaseModel):
    query: str
    territory: str = "Cambodia"
    format: str = Field(default="csv", alias="format")
    max_results: int = 0
    concurrency: int = 4
    log_level: str = "INFO"
    proxy: str = ""
    headless: bool = True
    screenshots: bool = False
    fields: list[str] | None = None

    model_config = {"populate_by_name": True}


def _reset_state(config: Config) -> None:
    with _lock:
        _state.update(
            {
                "running": True,
                "config": config,
                "paths": [],
                "error": None,
                "started_at": datetime.now().isoformat(),
                "finished_at": None,
                "places_found": 0,
                "places_scraped": 0,
                "places_data": [],
                "stop_event": asyncio.Event(),
            }
        )
        _logs.clear()


def _finish(paths: list[Path] | None = None, error: str | None = None) -> None:
    with _lock:
        _state.update(
            {
                "running": False,
                "paths": [str(p) for p in (paths or [])],
                "error": error,
                "finished_at": datetime.now().isoformat(),
            }
        )


async def _worker(config: Config) -> None:
    _reset_state(config)
    handler = _MemHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))
    root = logging.getLogger()
    root.setLevel(getattr(logging, config.log_level, logging.INFO))
    root.addHandler(handler)

    def bump() -> None:
        with _lock:
            _state["places_scraped"] += 1

    with _lock:
        stop_event = _state.get("stop_event")

    try:
        places = await GmapsScraper(config, progress_callback=bump, stop_event=stop_event).run()
        with _lock:
            _state["places_found"] = len(places)
            _state["places_scraped"] = len(places)
        paths = export_places(places, config.query, config.output_format, config.fields)
        with _lock:
            _state["places_data"] = [p.to_dict() for p in places]
        _finish(paths=paths)
    except Exception as exc:  # noqa: BLE001
        logging.exception("Scrape failed")
        _finish(error=str(exc))
    finally:
        root.removeHandler(handler)


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return render_index(AVAILABLE_FIELDS)


@app.post("/stop")
async def stop_scrape() -> JSONResponse:
    with _lock:
        if not _state["running"]:
            return JSONResponse({"status": "not running"})
        event = _state.get("stop_event")
        if event:
            event.set()
        return JSONResponse({"status": "stopping"})


@app.post("/scrape")
async def start_scrape(req: ScrapeRequest) -> JSONResponse:
    with _lock:
        if _state["running"]:
            raise HTTPException(status_code=409, detail="A scrape is already running")

    query = req.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Query required")

    fields = None
    if req.fields:
        fields = [str(f).strip() for f in req.fields if str(f).strip()]

    config = Config(
        query=query,
        territory=req.territory.strip(),
        headless=req.headless,
        log_level=req.log_level.upper(),
        output_format=req.format.lower(),
        max_results=req.max_results,
        concurrency=min(req.concurrency, 8),
        proxy=req.proxy.strip(),
        screenshots=req.screenshots,
        fields=fields,
    )

    # Fire-and-forget: the worker runs on the same event loop, no extra
    # thread/asyncio.run() needed (unlike the original Flask version).
    asyncio.create_task(_worker(config))
    return JSONResponse({"status": "started", "query": query})


@app.get("/status")
async def status() -> JSONResponse:
    with _lock:
        payload = dict(_state)
        payload.pop("stop_event", None)  # not JSON serializable
        if payload.get("config"):
            payload["config"] = asdict(payload["config"])
        payload["logs"] = _logs[-250:]
    return JSONResponse(payload)


@app.get("/results")
async def results() -> JSONResponse:
    files = []
    if DATA_DIR.exists():
        for f in sorted(DATA_DIR.iterdir(), key=os.path.getmtime, reverse=True):
            if f.is_file() and f.suffix.lower() in {".csv", ".json", ".md", ".xlsx"}:
                files.append(
                    {
                        "name": f.name,
                        "type": f.suffix.lower().lstrip("."),
                        "size": f.stat().st_size,
                        "modified": datetime.fromtimestamp(f.stat().st_mtime).isoformat(),
                    }
                )
    return JSONResponse({"files": files})


@app.get("/places-data")
async def places_data() -> JSONResponse:
    with _lock:
        places = list(_state.get("places_data", []))

    if not places:
        latest = sorted(DATA_DIR.glob("*.json"), key=os.path.getmtime, reverse=True)
        if latest:
            with contextlib.suppress(Exception):
                data = json.loads(latest[0].read_text(encoding="utf-8"))
                places = data.get("places", [])

    # Fallback: extract lat/lng from maps_url if missing
    for p in places:
        if not p.get("latitude") or not p.get("longitude"):
            url = p.get("maps_url") or p.get("url") or ""
            m = re.search(r"/@(-?\d+\.\d+),(-?\d+\.\d+)", url) or re.search(
                r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)", url
            )
            if m:
                p["latitude"], p["longitude"] = m.group(1), m.group(2)

    return JSONResponse({"places": places})


@app.get("/download/{filename}")
async def download(filename: str) -> FileResponse:
    safe_name = os.path.basename(filename)
    path = DATA_DIR / safe_name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path, filename=safe_name)
