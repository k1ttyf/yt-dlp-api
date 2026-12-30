"""Health check endpoints.

This module implements requirements 11, 30, and 37:
- Req 11: Health monitoring with component verification
- Req 30: Detailed health checks
- Req 37: Container health probes (liveness/readiness)
"""

import asyncio
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, Literal

import httpx
import structlog
from fastapi import APIRouter, status
from fastapi.responses import JSONResponse

from app import __version__
from app.api.schemas import ComponentHealth, HealthResponse, LivenessResponse, ReadinessResponse
from app.core.checks import check_ffmpeg, check_nodejs, check_ytdlp
from app.core.config import ConfigService
from app.utils.cookies import exec_cookie_copy
from app.utils.environment import subprocess_env, ytdlp_command


def _is_test_mode() -> bool:
    """Check if test mode is enabled via environment variable."""
    return os.environ.get("APP_TESTING_TEST_MODE", "").lower() in ("true", "1", "yes")


# Capture test mode at module import time (env var may not be visible in async context)
_TEST_MODE_CACHED = _is_test_mode()

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["health"])

# Track application start time for uptime calculation
_start_time: float = time.time()

# Lazily loaded so config (YAML + env) is read once, not on every /health call
_health_check_timeout: int | None = None

# Cached YouTube connectivity probe result: (expires_at_monotonic, ComponentHealth)
_youtube_connectivity_cache: tuple[float, ComponentHealth] | None = None


def reset_youtube_connectivity_cache() -> None:
    """Clear the cached YouTube connectivity probe result."""
    global _youtube_connectivity_cache
    _youtube_connectivity_cache = None


def reset_start_time() -> None:
    """Reset the start time (for testing)."""
    global _start_time
    _start_time = time.time()


async def _check_ytdlp() -> ComponentHealth:
    """Check yt-dlp availability and version."""
    result = await check_ytdlp()
    if result.available:
        return ComponentHealth(status="healthy", version=result.version)
    return ComponentHealth(
        status="unhealthy",
        details={"error": result.error or "yt-dlp not available"},
    )


async def _check_ffmpeg() -> ComponentHealth:
    """Check ffmpeg availability and version."""
    result = await check_ffmpeg()
    if result.available:
        return ComponentHealth(status="healthy", version=result.version)
    return ComponentHealth(
        status="unhealthy",
        details={"error": result.error or "ffmpeg not available"},
    )


async def _check_nodejs() -> ComponentHealth:
    """Check Node.js availability and version."""
    result = await check_nodejs()
    if result.available:
        return ComponentHealth(status="healthy", version=result.version)
    return ComponentHealth(
        status="unhealthy",
        version=result.version,
        details={"error": result.error or "Node.js not available"},
    )


def _check_storage() -> ComponentHealth:
    """Check storage availability."""
    try:
        from app.services.storage import get_storage_manager

        storage = get_storage_manager()
        usage = storage.get_disk_usage()

        return ComponentHealth(
            status="healthy",
            details={
                "available_gb": round(usage.available / (1024**3), 2),
                "used_percent": round(usage.percent_used, 1),
            },
        )
    except RuntimeError:
        # Storage manager not configured yet
        return ComponentHealth(
            status="unhealthy",
            details={"error": "Storage manager not configured"},
        )
    except Exception as e:
        return ComponentHealth(
            status="unhealthy",
            details={"error": str(e)},
        )


def _get_health_check_timeout() -> int:
    """Get the YouTube connectivity probe timeout, cached after first load."""
    global _health_check_timeout
    if _health_check_timeout is None:
        _health_check_timeout = ConfigService().load().timeouts.health_check
    return _health_check_timeout


def _get_youtube_cache_ttl() -> int:
    """Get cache TTL in seconds for YouTube connectivity probes."""
    raw = os.environ.get("APP_HEALTH_YOUTUBE_CACHE_TTL")
    if raw is not None:
        try:
            return max(0, int(raw))
        except ValueError:
            return 1800
    return 0 if _is_test_mode() else 1800


def _get_cached_youtube_health(ttl: int) -> ComponentHealth | None:
    """Return a cached YouTube connectivity status if still fresh."""
    if ttl <= 0 or _youtube_connectivity_cache is None:
        return None
    expires_at, cached_health = _youtube_connectivity_cache
    if time.monotonic() < expires_at:
        return cached_health
    return None


def _store_youtube_health_cache(result: ComponentHealth, ttl: int) -> ComponentHealth:
    """Cache the YouTube connectivity probe result and return it."""
    global _youtube_connectivity_cache
    if ttl > 0:
        effective_ttl = ttl if result.status == "healthy" else min(ttl, 60)
        _youtube_connectivity_cache = (time.monotonic() + effective_ttl, result)
    return result


def _get_youtube_cookie_file() -> str | None:
    """Return the configured YouTube cookie file path when it exists on disk."""
    try:
        from app.main import get_cookie_service

        cookie_path = get_cookie_service().get_cookie_path("youtube")
        if cookie_path and os.path.isfile(cookie_path):
            return cookie_path
    except RuntimeError:
        pass
    return None


def _build_youtube_probe_cmd(test_url: str, force_cookies: bool = False) -> list[str]:
    """Build the yt-dlp command for the YouTube connectivity probe."""
    cmd = [
        *ytdlp_command(),
        "--simulate",
        "--no-playlist",
        "--skip-download",
        "--print",
        "id",
    ]
    on_demand = os.environ.get("APP_YOUTUBE_COOKIES_ON_DEMAND", "").lower() in (
        "true",
        "1",
        "yes",
    )
    if force_cookies or not on_demand:
        cookie_path = _get_youtube_cookie_file()
        if cookie_path:
            cmd.extend(["--cookies", cookie_path])

    cmd.append(test_url)
    return cmd


async def _run_youtube_probe_once(raw_cmd: list[str], timeout: int) -> tuple[int, bytes, bytes]:
    """Execute a single yt-dlp connectivity probe subprocess against a temp cookie copy."""
    proc: asyncio.subprocess.Process | None = None
    try:
        with exec_cookie_copy(raw_cmd) as cmd:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=subprocess_env(),
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=float(timeout))
            return proc.returncode or 0, stdout, stderr
    except asyncio.TimeoutError:
        if proc is not None:
            proc.kill()
            await proc.wait()
        raise


def _get_cookie_refresher_url() -> str | None:
    """Return the configured internal cookie-refresher base URL if valid."""
    raw = (
        os.environ.get("APP_YOUTUBE_COOKIE_REFRESHER_URL")
        or os.environ.get("COOKIE_REFRESHER_URL")
        or ""
    ).strip()
    if raw.startswith(("http://", "https://")):
        return raw.rstrip("/")
    return None


def _is_cookie_auth_error(stderr: bytes) -> bool:
    """Return True if yt-dlp stderr indicates stale cookies or a YouTube bot/login gate."""
    lowered = stderr.decode(errors="replace").lower()
    auth_markers = (
        "cookies are no longer valid",
        "rotated in the browser",
        "login_required",
        "sign in to confirm you",
        "please sign in",
        "asked to sign in",
        "this helps protect our community",
    )
    return any(marker in lowered for marker in auth_markers)


async def _refresh_youtube_cookies_via_sidecar() -> bool:
    """Ask the internal cookie-refresher sidecar to mint fresh YouTube cookies."""
    refresher_url = _get_cookie_refresher_url()
    if not refresher_url:
        return False

    endpoint = f"{refresher_url}/refresh"
    try:
        async with httpx.AsyncClient(timeout=45.0, trust_env=False) as client:
            resp = await client.post(endpoint, json={"force": True})
        if resp.status_code != 200:
            logger.warning(
                "health_sidecar_cookie_refresh_http_error",
                status_code=resp.status_code,
            )
            return False
        data = resp.json()
        refreshed = bool(data.get("refreshed"))
        if refreshed:
            try:
                from app.main import get_cookie_service

                cookie_service = get_cookie_service()
                if hasattr(cookie_service, "_invalidate_cache"):
                    cookie_service._invalidate_cache("youtube")
            except RuntimeError:
                pass
            logger.info("health_sidecar_cookie_refresh_succeeded")
        else:
            logger.warning(
                "health_sidecar_cookie_refresh_declined",
                reason=data.get("reason"),
            )
        return refreshed
    except Exception as e:
        logger.warning("health_sidecar_cookie_refresh_failed", error=str(e))
        return False


async def _probe_youtube_with_recovery(test_url: str, timeout: int) -> tuple[int, bytes, bytes]:
    """Run the YouTube connectivity probe, retrying with cookies and sidecar refresh on failure."""
    initial_cmd = _build_youtube_probe_cmd(test_url, force_cookies=False)
    returncode, stdout, stderr = await _run_youtube_probe_once(initial_cmd, timeout)

    if (
        returncode != 0
        and "--cookies" not in initial_cmd
        and _get_youtube_cookie_file() is not None
    ):
        authed_cmd = _build_youtube_probe_cmd(test_url, force_cookies=True)
        returncode, stdout, stderr = await _run_youtube_probe_once(authed_cmd, timeout)

    if (
        returncode != 0
        and _is_cookie_auth_error(stderr)
        and await _refresh_youtube_cookies_via_sidecar()
    ):
        refreshed_cmd = _build_youtube_probe_cmd(test_url, force_cookies=True)
        returncode, stdout, stderr = await _run_youtube_probe_once(refreshed_cmd, timeout)

    return returncode, stdout, stderr


async def _check_youtube_connectivity() -> ComponentHealth:
    """Check YouTube connectivity with a lightweight test.

    Performs a quick yt-dlp simulation on a known public video
    to verify YouTube is accessible and the API can communicate
    with YouTube's servers.

    Uses "Me at the zoo" (jNQXAC9IVRw) - the first YouTube video ever uploaded,
    which is unlikely to be removed or made private.

    Timeout: `timeouts.health_check` seconds (APP_TIMEOUTS_HEALTH_CHECK).
    """
    cache_ttl = _get_youtube_cache_ttl()
    cached = _get_cached_youtube_health(cache_ttl)
    if cached is not None:
        return cached

    start_time = time.time()
    timeout = _get_health_check_timeout()
    test_video_id = "jNQXAC9IVRw"
    test_url = f"https://www.youtube.com/watch?v={test_video_id}"

    try:
        returncode, stdout, stderr = await _probe_youtube_with_recovery(test_url, timeout)

        latency_ms = int((time.time() - start_time) * 1000)

        if returncode == 0 and test_video_id.encode() in stdout:
            return _store_youtube_health_cache(
                ComponentHealth(status="healthy", details={"latency_ms": latency_ms}),
                cache_ttl,
            )

        # Log stderr server-side for debugging, don't expose to clients
        if stderr:
            logger.warning(
                "youtube_connectivity_check_failed",
                returncode=returncode,
                stderr=stderr.decode()[:500],
            )

        return _store_youtube_health_cache(
            ComponentHealth(
                status="unhealthy",
                details={"error": "YouTube connectivity test failed"},
            ),
            cache_ttl,
        )
    except asyncio.TimeoutError:
        return _store_youtube_health_cache(
            ComponentHealth(
                status="unhealthy",
                details={"error": f"YouTube connectivity test timed out (>{timeout}s)"},
            ),
            cache_ttl,
        )
    except FileNotFoundError:
        return ComponentHealth(
            status="unhealthy",
            details={"error": "yt-dlp not found for YouTube connectivity test"},
        )
    except Exception as e:
        return ComponentHealth(
            status="unhealthy",
            details={"error": f"YouTube connectivity test error: {str(e)}"},
        )


def _check_cookies() -> ComponentHealth:
    """Check cookie status for providers."""
    try:
        # Import from main to get the configured cookie service
        from app.main import get_cookie_service

        cookie_service = get_cookie_service()
        providers = cookie_service.list_providers_with_cookies()

        if not providers:
            return ComponentHealth(
                status="unhealthy",
                details={"error": "No cookie files configured"},
            )

        # Check if any provider has valid cookies
        healthy_providers = [p for p, info in providers.items() if info.get("exists", False)]

        if healthy_providers:
            details: Dict[str, Any] = {}
            for provider, info in providers.items():
                details[provider] = {
                    "exists": info.get("exists", False),
                    "age_hours": info.get("age_hours"),
                }
                if info.get("age_hours") and info["age_hours"] > 168:  # 7 days
                    details[provider]["warning"] = "Cookie file is older than 7 days"

            return ComponentHealth(status="healthy", details=details)

        return ComponentHealth(
            status="unhealthy",
            details={"error": "No valid cookie files found", "providers": providers},
        )
    except RuntimeError:
        # Cookie service not configured yet
        return ComponentHealth(
            status="unhealthy",
            details={"error": "Cookie service not configured"},
        )
    except Exception as e:
        return ComponentHealth(
            status="unhealthy",
            details={"error": str(e)},
        )


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={
        200: {"description": "All components healthy"},
        503: {"description": "One or more components unhealthy"},
    },
)
async def health_check() -> JSONResponse:
    """
    Detailed health check endpoint.

    Verifies all system components:
    - yt-dlp availability and version
    - ffmpeg availability and version
    - Node.js >= 22 availability (the oldest yt-dlp accepts)
    - Cookie file status
    - Storage availability
    - YouTube connectivity (timeouts.health_check, default 10s)

    Returns HTTP 200 if all components are healthy,
    HTTP 503 if any component is unhealthy.
    """
    # Run all async checks concurrently
    ytdlp_task = _check_ytdlp()
    ffmpeg_task = _check_ffmpeg()
    nodejs_task = _check_nodejs()
    youtube_task = _check_youtube_connectivity()

    ytdlp_health, ffmpeg_health, nodejs_health, youtube_health = await asyncio.gather(
        ytdlp_task, ffmpeg_task, nodejs_task, youtube_task
    )

    # These are sync checks
    storage_health = _check_storage()
    cookie_health = _check_cookies()

    components = {
        "ytdlp": ytdlp_health,
        "ffmpeg": ffmpeg_health,
        "nodejs": nodejs_health,
        "storage": storage_health,
        "cookie": cookie_health,
        "youtube_connectivity": youtube_health,
    }

    # Determine overall status
    all_healthy = all(c.status == "healthy" for c in components.values())
    overall_status: Literal["healthy", "unhealthy"] = "healthy" if all_healthy else "unhealthy"

    uptime = time.time() - _start_time

    response = HealthResponse(
        status=overall_status,
        timestamp=datetime.now(timezone.utc).isoformat(),
        version=__version__,
        uptime_seconds=round(uptime, 2),
        test_mode=_TEST_MODE_CACHED,
        components=components,
    )

    status_code = status.HTTP_200_OK if all_healthy else status.HTTP_503_SERVICE_UNAVAILABLE

    logger.info(
        "health_check_completed",
        status=overall_status,
        components={k: v.status for k, v in components.items()},
    )

    return JSONResponse(content=response.model_dump(), status_code=status_code)


@router.get("/liveness", response_model=LivenessResponse)
async def liveness_check() -> LivenessResponse:
    """
    Liveness probe endpoint.

    Returns HTTP 200 if the process is alive.
    Used by container orchestration to determine if the container
    should be restarted.
    """
    return LivenessResponse(status="alive")


@router.get(
    "/readiness",
    response_model=ReadinessResponse,
    responses={
        200: {"description": "Service is ready to accept traffic"},
        503: {"description": "Service is not ready"},
    },
)
async def readiness_check() -> JSONResponse:
    """
    Readiness probe endpoint.

    Returns HTTP 200 if the service is ready to accept traffic.
    Used by load balancers to determine if traffic should be routed
    to this instance.

    Checks:
    - yt-dlp is available
    - Storage manager is configured
    """
    issues = []

    # Quick yt-dlp check
    ytdlp_health = await _check_ytdlp()
    if ytdlp_health.status != "healthy":
        issues.append("yt-dlp not available")

    # Quick storage check
    storage_health = _check_storage()
    if storage_health.status != "healthy":
        issues.append("Storage not ready")

    if issues:
        response = ReadinessResponse(
            status="not_ready",
            ready=False,
            message="; ".join(issues),
        )
        return JSONResponse(
            content=response.model_dump(),
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    return JSONResponse(
        content=ReadinessResponse(status="ready", ready=True).model_dump(),
        status_code=status.HTTP_200_OK,
    )
