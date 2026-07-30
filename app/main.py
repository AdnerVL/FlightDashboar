"""FastAPI app: serves the dashboard and the live helicopter state API."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import settings
from .fallback import build_stream
from .poller import FeederState, poll_loop, stream_fallback

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

state = FeederState(settings.helis)
# Held open for the process's lifetime when configured, so it is built once here
# rather than per connection — /api/health reports off it.
stream = build_stream() if settings.fallback_enabled else None


@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks = [asyncio.create_task(poll_loop(state))]
    if stream is not None:
        tasks.append(asyncio.create_task(stream_fallback(state, stream)))
    log.info("Dashboard starting on http://%s:%d", settings.listen_host, settings.listen_port)
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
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
            "fallback_providers": settings.fallback_providers if settings.fallback_enabled else [],
            "adsbiq_stream": stream.status() if stream is not None else None,
        }
    )


@app.get("/api/config")
async def api_config() -> JSONResponse:
    """Non-secret settings the frontend needs (no credentials exposed)."""
    return JSONResponse(
        {
            "poll_interval": settings.poll_interval,
            "fallback_enabled": settings.fallback_enabled,
            "fallback_providers": settings.fallback_providers if settings.fallback_enabled else [],
            "tracked": settings.heli_ids,
            "groups": settings.groups,
        }
    )


class RevalidatingStatic(StaticFiles):
    """Static files that the browser must revalidate before reusing.

    Starlette sends ETag and Last-Modified but no Cache-Control, which leaves
    the browser free to apply *heuristic* freshness — it may reuse a cached
    app.js for hours without ever asking us. On a dashboard whose JS and CSS get
    edited in place that shows up as "my change isn't there", with a stale copy
    running and no error anywhere. `no-cache` means revalidate, not "don't
    store": the ETag still turns an unchanged asset into a 304, so this costs a
    conditional request, not a re-download.
    """

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


def _asset_version(name: str) -> str:
    """Cache-busting token for a static asset: its mtime."""
    try:
        return str(int((STATIC_DIR / name).stat().st_mtime))
    except OSError:
        return "0"


@app.get("/")
async def index() -> HTMLResponse:
    """The dashboard UI, with its asset URLs stamped by file mtime.

    no-cache on the assets themselves only helps a browser that bothers to ask.
    Stamping the URL means an edited app.js is a *different* URL, so a stale
    copy cannot be reused however the page was cached — the failure mode this
    replaces was a tab quietly running last week's JavaScript with no error
    anywhere to show for it.
    """
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for asset in ("app.js", "style.css"):
        html = html.replace(f"/static/{asset}", f"/static/{asset}?v={_asset_version(asset)}")
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


app.mount("/static", RevalidatingStatic(directory=STATIC_DIR), name="static")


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
