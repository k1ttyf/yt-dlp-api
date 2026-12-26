"""Netscape cookies.txt serialization and validation for CDP browser cookies."""

import contextlib
import os
import tempfile
import time
from typing import Any, List, Mapping, Optional, Sequence

ALLOWED_DOMAIN_SUFFIXES = (
    "youtube.com",
    "google.com",
    "googlevideo.com",
    "ytimg.com",
)
CORE_SESSION_COOKIES = frozenset({"SID", "__Secure-1PSID", "__Secure-3PSID"})
SECONDARY_AUTH_COOKIES = frozenset(
    {"LOGIN_INFO", "SAPISID", "__Secure-3PAPISID", "__Secure-1PSIDTS"}
)


def _sanitize_field(value: Any) -> str:
    """Remove tabs and newlines from a cookie field to prevent line injection."""
    return str(value).replace("\t", "").replace("\r", "").replace("\n", "").strip()


def is_relevant_domain(domain: str) -> bool:
    """Return True if cookie domain belongs to YouTube or Google auth scope."""
    normalized = domain.lstrip(".").lower()
    return any(
        normalized == suffix or normalized.endswith(f".{suffix}")
        for suffix in ALLOWED_DOMAIN_SUFFIXES
    )


def has_youtube_auth_cookies(cookies: Sequence[Mapping[str, Any]]) -> bool:
    """Return True if CDP cookies contain an authenticated YouTube session."""
    yt_names: set[str] = set()
    for cookie in cookies:
        domain = str(cookie.get("domain", "")).lstrip(".").lower()
        name = str(cookie.get("name", ""))
        value = str(cookie.get("value", ""))
        if not name or not value:
            continue
        if domain == "youtube.com" or domain.endswith(".youtube.com"):
            yt_names.add(name)

    has_core = bool(yt_names & CORE_SESSION_COOKIES)
    has_secondary = bool(yt_names & SECONDARY_AUTH_COOKIES)
    return has_core and has_secondary


def format_netscape_cookies(
    cookies: Sequence[Mapping[str, Any]],
    now_epoch: Optional[int] = None,
) -> str:
    """Serialize CDP cookies into a Netscape cookies.txt string.

    Session cookies (expires <= 0) are assigned a 24-hour future epoch because
    Python's ``http.cookiejar.MozillaCookieJar`` treats ``0`` as 1970-01-01
    (expired) and drops them on load.
    """
    now = int(time.time()) if now_epoch is None else int(now_epoch)
    session_fallback_expiry = now + 86400

    lines: List[str] = [
        "# Netscape HTTP Cookie File",
        "# Generated automatically by yt-dlp-api cookie-refresher (Chromium CDP)",
        "",
    ]

    for cookie in cookies:
        raw_domain = _sanitize_field(cookie.get("domain", ""))
        name = _sanitize_field(cookie.get("name", ""))
        value = _sanitize_field(cookie.get("value", ""))
        if not raw_domain or not name or not value or not is_relevant_domain(raw_domain):
            continue

        include_subdomains = "TRUE" if raw_domain.startswith(".") else "FALSE"
        path = _sanitize_field(cookie.get("path", "/")) or "/"
        secure = "TRUE" if bool(cookie.get("secure", False)) else "FALSE"

        raw_expires = cookie.get("expires", 0)
        is_session = bool(cookie.get("session", False))
        try:
            exp_int = int(float(raw_expires))
        except (TypeError, ValueError):
            exp_int = 0

        if is_session or exp_int <= 0:
            exp_int = session_fallback_expiry

        lines.append(
            f"{raw_domain}\t{include_subdomains}\t{path}\t{secure}\t{exp_int}\t{name}\t{value}"
        )

    return "\n".join(lines) + "\n"


def atomic_write_netscape_file(cookie_path: str, content: str) -> None:
    """Atomically write Netscape cookie text to disk with restrictive permissions."""
    abs_target = os.path.abspath(cookie_path)
    parent_dir = os.path.dirname(abs_target) or "."
    os.makedirs(parent_dir, exist_ok=True)

    fd, temp_path = tempfile.mkstemp(prefix=".youtube-cookies-", suffix=".tmp", dir=parent_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        with contextlib.suppress(OSError):
            os.chmod(temp_path, 0o600)
        os.replace(temp_path, abs_target)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise
