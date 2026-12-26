"""Internal HTTP control server and periodic scheduler for cookie-refresher."""

import asyncio
import contextlib
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, Optional

import structlog
from fastapi import FastAPI
from pydantic import BaseModel

from cookie_refresher.refresher import BrowserCookieRefresher, RefresherConfig

logger = structlog.get_logger(__name__)


class RefreshRequest(BaseModel):
    """Request body for on-demand cookie refresh."""

    force: bool = True


class InteractiveRequest(BaseModel):
    """Request body for starting an interactive noVNC login window."""

    timeout_seconds: int = 600


_config = RefresherConfig.from_env()
_refresher = BrowserCookieRefresher(_config)
_scheduler_task: Optional[asyncio.Task[None]] = None
_interactive_task: Optional[asyncio.Task[Dict[str, Any]]] = None


async def _periodic_refresh_loop(refresher: BrowserCookieRefresher) -> None:
    """Refresh YouTube cookies shortly after startup and every configured interval."""
    await asyncio.sleep(5.0)
    while True:
        if not refresher.interactive_active:
            await refresher.refresh_once(force=False)
        interval = max(60, refresher.config.refresh_interval_seconds)
        await asyncio.sleep(float(interval))


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Start and stop the background Chromium refresh scheduler."""
    global _scheduler_task
    _scheduler_task = asyncio.create_task(_periodic_refresh_loop(_refresher))
    logger.info(
        "cookie_refresher_service_started",
        interval_seconds=_config.refresh_interval_seconds,
        cookie_path=_config.cookie_path,
    )
    yield
    if _interactive_task and not _interactive_task.done():
        _interactive_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _interactive_task
    if _scheduler_task:
        _scheduler_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _scheduler_task


app = FastAPI(title="yt-dlp Cookie Refresher Sidecar", lifespan=lifespan)


@app.get("/health")
async def health() -> Dict[str, Any]:
    """Return refresher health and login state."""
    return _refresher.get_status()


@app.post("/refresh")
async def refresh_cookies(request: Optional[RefreshRequest] = None) -> Dict[str, Any]:
    """Trigger an immediate Chromium cookie refresh (coalesced under lock)."""
    if _refresher.interactive_active:
        return {"refreshed": False, "reason": "interactive_login_in_progress"}
    force = True if request is None else request.force
    return await _refresher.refresh_once(force=force)


@app.post("/interactive/start")
async def start_interactive_login(
    request: Optional[InteractiveRequest] = None,
) -> Dict[str, Any]:
    """Open Chromium on the noVNC virtual desktop for one-time manual Google login."""
    global _interactive_task
    if _interactive_task is not None and not _interactive_task.done():
        return {
            "started": True,
            "already_running": True,
            "novnc_tunnel_url": "http://localhost:6080/vnc.html?autoconnect=true",
        }
    raw_timeout = 600 if request is None else request.timeout_seconds
    timeout_sec = max(60, min(1800, raw_timeout))
    _interactive_task = asyncio.create_task(
        _refresher.run_interactive_login(timeout_seconds=timeout_sec)
    )
    return {
        "started": True,
        "timeout_seconds": timeout_sec,
        "novnc_tunnel_url": "http://localhost:6080/vnc.html?autoconnect=true",
    }


@app.post("/interactive/stop")
async def stop_interactive_login() -> Dict[str, Any]:
    """Cancel an active interactive noVNC login window."""
    global _interactive_task
    if _interactive_task is not None and not _interactive_task.done():
        _interactive_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _interactive_task
        _interactive_task = None
        return {"stopped": True}
    return {"stopped": False, "reason": "not_running"}
