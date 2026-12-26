"""Background YouTube session cookie rotator (RotateCookies keep-alive).

Refreshes short-lived Google/YouTube session tokens (such as
``__Secure-1PSIDTS``, ``__Secure-3PSIDTS``, and ``SIDCC``) every 15 minutes
using the long-lived ``__Secure-1PSID`` / ``SID`` cookies already present in
``cookies/youtube.txt``. No email/password login is performed, avoiding 2FA
and automated login lockouts.
"""

import asyncio
import json
import os
import re
import time
from typing import Any, Callable, Dict, Optional, Tuple

import httpx
import structlog

from app.utils.cookies import parse_netscape_cookies, update_netscape_cookie_values

logger = structlog.get_logger(__name__)

YT_ROTATE_PAGE_URL = (
    "https://accounts.youtube.com/RotateCookiesPage?origin=https://www.youtube.com&yt_pid=1"
)
YT_ROTATE_URL = "https://accounts.youtube.com/RotateCookies"
GOOGLE_ROTATE_URL = "https://accounts.google.com/RotateCookies"

ROTATABLE_COOKIE_NAMES = frozenset(
    {
        "__Secure-1PSIDTS",
        "__Secure-3PSIDTS",
        "SIDCC",
        "__Secure-1PSIDCC",
        "__Secure-3PSIDCC",
    }
)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_INIT_TOKEN_RE = re.compile(r"init\('([^']+)'")


def _extract_domain_cookies(cookie_path: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Load YouTube-scoped and Google-scoped cookie dicts from a Netscape file."""
    try:
        with open(cookie_path, "r", encoding="utf-8", errors="replace") as handle:
            content = handle.read()
    except OSError:
        return {}, {}

    entries = parse_netscape_cookies(content)
    yt_cookies: Dict[str, str] = {}
    google_cookies: Dict[str, str] = {}

    for (domain, _path, name), fields in entries.items():
        value = fields[6]
        if not value:
            continue
        if "youtube.com" in domain:
            yt_cookies[name] = value
        if "google.com" in domain:
            google_cookies[name] = value

    # Mirror shared __Secure-* session cookies if exported only under one domain
    for key in ("SID", "HSID", "SSID", "APISID", "SAPISID", "__Secure-1PSID", "__Secure-1PSIDTS"):
        if key in yt_cookies and key not in google_cookies:
            google_cookies[key] = yt_cookies[key]
        elif key in google_cookies and key not in yt_cookies:
            yt_cookies[key] = google_cookies[key]

    return yt_cookies, google_cookies


def _collect_rotated_from_mapping(raw_cookies: Dict[str, str]) -> Dict[str, str]:
    """Filter non-empty rotatable session tokens from a response cookie mapping."""
    return {
        name: val
        for name, val in raw_cookies.items()
        if name in ROTATABLE_COOKIE_NAMES and val and val.lower() != "deleted"
    }


async def _rotate_via_httpx(
    yt_cookies: Dict[str, str],
    google_cookies: Dict[str, str],
    proxy_url: Optional[str],
    timeout: float,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Execute the RotateCookies handshake using httpx, keeping domains isolated."""
    yt_rotated: Dict[str, str] = {}
    google_rotated: Dict[str, str] = {}
    client_kwargs: Dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": {"User-Agent": _BROWSER_UA},
    }
    if proxy_url and proxy_url.startswith(("http://", "https://")):
        client_kwargs["proxy"] = proxy_url

    async with httpx.AsyncClient(**client_kwargs) as client:
        page_resp = await client.get(
            YT_ROTATE_PAGE_URL,
            cookies=yt_cookies,
            headers={"Referer": "https://www.youtube.com/"},
        )
        yt_rotated.update(_collect_rotated_from_mapping(dict(page_resp.cookies)))

        token_match = (
            _INIT_TOKEN_RE.search(page_resp.text) if page_resp.status_code == 200 else None
        )
        if token_match:
            merged_yt = {**yt_cookies, **yt_rotated}
            rot_resp = await client.post(
                YT_ROTATE_URL,
                cookies=merged_yt,
                content=json.dumps([None, token_match.group(1), 1]).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Origin": "https://accounts.youtube.com",
                    "Referer": YT_ROTATE_PAGE_URL,
                    "X-Same-Domain": "1",
                },
            )
            yt_rotated.update(_collect_rotated_from_mapping(dict(rot_resp.cookies)))

        if "__Secure-1PSID" in google_cookies:
            g_resp = await client.post(
                GOOGLE_ROTATE_URL,
                cookies=google_cookies,
                content=b'[658,"-0000000000000000000"]',
                headers={"Content-Type": "application/json"},
            )
            google_rotated.update(_collect_rotated_from_mapping(dict(g_resp.cookies)))

    return yt_rotated, google_rotated


async def _rotate_via_curl_cffi(
    yt_cookies: Dict[str, str],
    google_cookies: Dict[str, str],
    proxy_url: Optional[str],
    timeout: float,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Execute the RotateCookies handshake using curl_cffi, keeping domains isolated."""
    from curl_cffi.requests import AsyncSession  # type: ignore[import-not-found]

    yt_rotated: Dict[str, str] = {}
    google_rotated: Dict[str, str] = {}
    session_kwargs: Dict[str, Any] = {"impersonate": "chrome", "timeout": timeout}
    if proxy_url:
        session_kwargs["proxies"] = {"http": proxy_url, "https": proxy_url}

    async with AsyncSession(**session_kwargs) as session:
        page_resp = await session.get(
            YT_ROTATE_PAGE_URL,
            cookies=yt_cookies,
            headers={"Referer": "https://www.youtube.com/"},
        )
        yt_rotated.update(_collect_rotated_from_mapping(dict(page_resp.cookies)))

        token_match = (
            _INIT_TOKEN_RE.search(page_resp.text) if page_resp.status_code == 200 else None
        )
        if token_match:
            merged_yt = {**yt_cookies, **yt_rotated}
            rot_resp = await session.post(
                YT_ROTATE_URL,
                cookies=merged_yt,
                data=json.dumps([None, token_match.group(1), 1]),
                headers={
                    "Content-Type": "application/json",
                    "Origin": "https://accounts.youtube.com",
                    "Referer": YT_ROTATE_PAGE_URL,
                    "X-Same-Domain": "1",
                },
            )
            yt_rotated.update(_collect_rotated_from_mapping(dict(rot_resp.cookies)))

        if "__Secure-1PSID" in google_cookies:
            g_resp = await session.post(
                GOOGLE_ROTATE_URL,
                cookies=google_cookies,
                data='[658,"-0000000000000000000"]',
                headers={"Content-Type": "application/json"},
            )
            google_rotated.update(_collect_rotated_from_mapping(dict(g_resp.cookies)))

    return yt_rotated, google_rotated


async def rotate_youtube_cookies_once(
    cookie_path: str,
    proxy_url: Optional[str] = None,
    timeout: float = 15.0,
) -> bool:
    """Perform one cookie rotation cycle and persist domain-scoped tokens to disk.

    Args:
        cookie_path: Path to Netscape youtube.txt cookie file.
        proxy_url: Optional proxy URL (defaults to YTDLP_PROXY env var).
        timeout: HTTP request timeout in seconds.

    Returns:
        True if rotated tokens were obtained and written to cookie_path.
    """
    if not cookie_path or not os.path.isfile(cookie_path):
        return False

    yt_cookies, google_cookies = _extract_domain_cookies(cookie_path)
    if not any(k in yt_cookies for k in ("__Secure-1PSID", "__Secure-3PSID", "SID")):
        return False

    effective_proxy = (
        proxy_url if proxy_url is not None else os.environ.get("YTDLP_PROXY", "").strip()
    ) or None

    try:
        try:
            yt_rotated, google_rotated = await _rotate_via_curl_cffi(
                yt_cookies, google_cookies, effective_proxy, timeout
            )
        except ImportError:
            yt_rotated, google_rotated = await _rotate_via_httpx(
                yt_cookies, google_cookies, effective_proxy, timeout
            )
    except Exception as e:
        logger.warning("youtube_cookie_rotation_failed", error=str(e))
        return False

    if not yt_rotated and not google_rotated:
        logger.debug("youtube_cookie_rotation_noop")
        return False

    future_expiry = int(time.time()) + 31536000
    updated_yt = (
        update_netscape_cookie_values(
            cookie_path,
            yt_rotated,
            expires_epoch=future_expiry,
            domain_suffix="youtube.com",
        )
        if yt_rotated
        else False
    )
    updated_google = (
        update_netscape_cookie_values(
            cookie_path,
            google_rotated,
            expires_epoch=future_expiry,
            domain_suffix="google.com",
        )
        if google_rotated
        else False
    )
    updated = updated_yt or updated_google
    if updated:
        rotated_keys = sorted(set(yt_rotated.keys()) | set(google_rotated.keys()))
        logger.info("youtube_cookies_rotated", rotated_keys=rotated_keys)
    return updated


async def cookie_rotation_scheduler(
    cookie_path: str,
    interval_seconds: float = 900.0,
    on_rotated: Optional[Callable[[], None]] = None,
    run_once: bool = False,
) -> Optional[bool]:
    """Periodically refresh YouTube session cookies in the background.

    Args:
        cookie_path: Path to Netscape youtube.txt file.
        interval_seconds: Seconds between refresh cycles (default 900 = 15 min).
        on_rotated: Optional callback invoked after a successful token write.
        run_once: Run a single iteration and return (for unit tests).

    Returns:
        Rotation result when run_once is True, otherwise None.
    """
    if interval_seconds <= 0:
        return False if run_once else None

    logger.info("cookie_rotation_scheduler_started", interval_seconds=interval_seconds)

    first_pass = True
    while True:
        # Run an initial refresh shortly after startup (15s) to roll stale 1PSIDTS early,
        # then wait the full interval on subsequent iterations.
        wait_seconds = (
            interval_seconds if (run_once or not first_pass) else min(15.0, interval_seconds)
        )
        first_pass = False
        await asyncio.sleep(wait_seconds)

        rotated = await rotate_youtube_cookies_once(cookie_path)
        if rotated and on_rotated is not None:
            on_rotated()

        if run_once:
            return rotated
