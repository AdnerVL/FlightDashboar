"""FastAPI app: serves the dashboard and the live helicopter state API."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import settings
from .poller import FeederState, poll_loop

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

state = FeederState(settings.helis)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(poll_loop(state))
    log.info("Dashboard starting on http://%s:%d", settings.listen_host, settings.listen_port)
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Helicopter Fleet Dashboard", lifespan=lifespan)


@app.get("/api/aircraft")
async def api_aircraft() -> JSONResponse:
    """Current state of every tracked helicopter."""
    return JSONResponse(state.snapshot())


@app.get("/api/trails")
async def api_trails() -> JSONResponse:
    """Breadcrumb history per tracked helicopter (last 24h, reset after 30m offline)."""
    return JSONResponse(state.trails_snapshot())


@app.get("/api/health")
async def api_health() -> JSONResponse:
    return JSONResponse(
        {
            "poll_ok": state.last_poll_ok,
            "last_poll_time": state.last_poll_time,
            "last_error": state.last_error,
            "tracked": len(state.helis),
            "fallback_enabled": settings.fallback_enabled,
        }
    )


@app.get("/api/config")
async def api_config() -> JSONResponse:
    """Non-secret settings the frontend needs (no credentials exposed)."""
    return JSONResponse(
        {
            "poll_interval": settings.poll_interval,
            "fallback_enabled": settings.fallback_enabled,
            "tracked": settings.heli_ids,
        }
    )


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def run() -> None:
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.listen_host,
        port=settings.listen_port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    run()
