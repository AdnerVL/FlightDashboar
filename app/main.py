"""FastAPI app: serves the dashboard and the live helicopter state API."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import canonical_fallbacks, settings
from .fallback import build_stream
from .poller import FeederState, poll_loop, stream_fallback

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

state = FeederState(
    settings.helis, canonical_fallbacks(settings.fallback_providers), cfg=settings
)
# Held open for the process's lifetime when configured, so it is built once here
# rather than per connection — /api/health reports off it.
stream = build_stream(settings)

# Set when a background task dies. The app would otherwise keep serving a frozen
# snapshot that reads as merely stale, with the real cause — the poller is gone —
# visible nowhere. /api/health reports this and fails its status code on it.
task_failure: str | None = None


class ConfigError(RuntimeError):
    """A misconfiguration serious enough that starting up would be dishonest."""


def _validate_config() -> None:
    """Refuse to start on a fatal misconfiguration; log the survivable ones.

    Failing here rather than in the poll loop is the point. An unset FEEDER_URL
    used to surface as a puzzling exception once per second forever, on a
    dashboard that otherwise looked healthy.
    """
    for warning in settings.warnings():
        log.warning("%s", warning)
    if problems := settings.problems():
        for problem in problems:
            log.error("%s", problem)
        raise ConfigError("; ".join(problems))
    log.info(
        "Config: feeder=%s interval=%.1fs tracked=%d groups=%d fallback=%s",
        settings.feeder_url_safe,
        settings.poll_interval,
        len(settings.helis),
        len(settings.groups),
        ",".join(canonical_fallbacks(settings.fallback_providers)) if settings.fallback_enabled else "off",
    )


def _watch(task: asyncio.Task, name: str) -> None:
    """Record a background task that ended on its own — always a bug here.

    Both tasks are written to run for the life of the process and swallow their
    own per-iteration errors, so reaching this callback means something escaped
    that: the loop is gone and nothing is refreshing the state any more.
    """

    def done(t: asyncio.Task) -> None:
        global task_failure
        if t.cancelled():
            return
        exc = t.exception()
        task_failure = f"{name} stopped: {type(exc).__name__}: {exc}" if exc else f"{name} stopped unexpectedly"
        log.error("%s", task_failure, exc_info=exc)

    task.add_done_callback(done)


@asynccontextmanager
async def lifespan(app: FastAPI):
    _validate_config()
    tasks = [asyncio.create_task(poll_loop(state, settings), name="poll_loop")]
    if stream is not None:
        tasks.append(asyncio.create_task(stream_fallback(state, stream), name="adsbiq_stream"))
    for task in tasks:
        _watch(task, task.get_name())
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


def parse_cursors(raw: str | None) -> dict[str, tuple[int, float]]:
    """Decode the ``cur`` query parameter: ``id:epoch:timestamp`` items.

    One cursor per aircraft rather than a single shared watermark, so that a
    helicopter which stops reporting cannot pin the watermark and drag every
    other trail back to a full send. Malformed items are skipped individually —
    the worst case is a full resend of that one trail, which is exactly the old
    behavior, so there is nothing to gain by rejecting the whole request.
    """
    cursors: dict[str, tuple[int, float]] = {}
    if not raw:
        return cursors
    for item in raw.split(","):
        parts = item.rsplit(":", 2)
        if len(parts) != 3:
            continue
        hid, epoch, ts = parts
        try:
            cursors[hid] = (int(epoch), float(ts))
        except ValueError:
            continue
    return cursors


@app.get("/api/trails")
async def api_trails(cur: str | None = Query(default=None, max_length=8192)) -> JSONResponse:
    """Breadcrumb history per tracked helicopter (last 24h, reset after 30m offline).

    Incremental: pass ``cur`` as ``id:epoch:timestamp`` items and only newer
    points come back. Omit it for a full send.
    """
    return JSONResponse(state.trails_snapshot(parse_cursors(cur)))


@app.get("/api/health")
async def api_health() -> JSONResponse:
    """Liveness for humans and monitors alike.

    The status code carries the verdict, because a body-only `poll_ok: false` on
    a 200 is not something an external monitor can act on without parsing JSON.
    A dead background task is a hard 503; a feeder that is merely unreachable is
    503 too, since a dashboard that cannot see its feeder is not serving its
    purpose, whatever the process is doing.
    """
    healthy = state.last_poll_ok and task_failure is None
    return JSONResponse(
        {
            "status": "ok" if healthy else "degraded",
            "poll_ok": state.last_poll_ok,
            "last_poll_time": state.last_poll_time,
            "last_poll_duration": state.last_poll_duration,
            "last_error": state.last_error,
            "task_failure": task_failure,
            "tracked": len(state.helis),
            "feed": state.feed_status(),
            "fallback_enabled": settings.fallback_enabled,
            "fallback_providers": settings.fallback_providers if settings.fallback_enabled else [],
            "adsbiq_stream": stream.status() if stream is not None else None,
        },
        status_code=200 if healthy else 503,
    )


@app.get("/api/config")
async def api_config() -> JSONResponse:
    """Non-secret settings the frontend needs.

    Never the feeder credentials or the ADSBiq token — those are ours, and this
    endpoint is unauthenticated.

    ``tiles.url`` is the exception that is not really one: tiles are fetched by
    the browser, so a provider key embedded in that URL is *necessarily* visible
    to every visitor. That is how those keys are designed to be used, but it only
    holds if the key is restricted to your domain at the provider. An
    unrestricted key published here is one anyone can spend.
    """
    return JSONResponse(
        {
            "poll_interval": settings.poll_interval,
            "fallback_enabled": settings.fallback_enabled,
            "fallback_providers": settings.fallback_providers if settings.fallback_enabled else [],
            "tracked": settings.heli_ids,
            "groups": settings.groups,
            # Sent rather than hardcoded in app.js so switching tile providers is
            # a .env edit and a restart, not a code change.
            "tiles": {
                "url": settings.tile_url,
                "attribution": settings.tile_attribution,
                "max_zoom": settings.tile_max_zoom,
            },
            "home": settings.home_view,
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
