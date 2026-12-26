"""Cookie file handling and atomic rotation persistence for yt-dlp executions.

yt-dlp rewrites the cookie jar file on every run (cookie value rotation).
When a deployment mounts the cookies directory read-only, direct writes
crash with ``OSError: Read-only file system`` (BUG-002). Executions
therefore run against a private writable temp copy; when
``persist_updates=True``, any newly rotated session tokens written by
yt-dlp are safely merged back into the source file under a lock (ignoring
read-only filesystem errors gracefully).
"""

import contextlib
import os
import shutil
import tempfile
import threading
from typing import Dict, Iterator, List, Optional, Tuple

import structlog

logger = structlog.get_logger(__name__)

_COOKIE_FILE_LOCK = threading.Lock()
_HTTPONLY_PREFIX = "#HttpOnly_"
_CORE_AUTH_COOKIES = frozenset({"SID", "__Secure-1PSID", "__Secure-3PSID"})

CookieKey = Tuple[str, str, str]  # (normalized_domain, path, name)
CookieFields = Tuple[str, str, str, str, str, str, str]


def _normalize_domain(raw_domain: str) -> str:
    """Strip the #HttpOnly_ prefix when comparing Netscape cookie domains."""
    if raw_domain.startswith(_HTTPONLY_PREFIX):
        return raw_domain[len(_HTTPONLY_PREFIX) :]
    return raw_domain


def _parse_cookie_line(line: str) -> Optional[Tuple[CookieKey, CookieFields]]:
    """Parse a single Netscape cookie line into its key and 7 fields."""
    stripped = line.strip()
    if not stripped:
        return None
    if stripped.startswith("#") and not stripped.startswith(_HTTPONLY_PREFIX):
        return None
    parts = stripped.split("\t")
    if len(parts) != 7:
        return None
    fields: CookieFields = (
        parts[0],
        parts[1],
        parts[2],
        parts[3],
        parts[4],
        parts[5],
        parts[6],
    )
    key: CookieKey = (_normalize_domain(parts[0]), parts[2], parts[5])
    return key, fields


def parse_netscape_cookies(content: str) -> Dict[CookieKey, CookieFields]:
    """Parse Netscape cookie file text into a keyed dictionary."""
    entries: Dict[CookieKey, CookieFields] = {}
    for line in content.splitlines():
        parsed = _parse_cookie_line(line)
        if parsed is not None:
            entries[parsed[0]] = parsed[1]
    return entries


def _render_updated_netscape(
    original_content: str,
    updates: Dict[CookieKey, CookieFields],
) -> Tuple[str, bool]:
    """Apply non-destructive cookie updates while preserving file comments."""
    seen: set[CookieKey] = set()
    changed = False
    out_lines: List[str] = []

    for line in original_content.splitlines():
        parsed = _parse_cookie_line(line)
        if parsed is None:
            out_lines.append(line)
            continue

        key, old_fields = parsed
        seen.add(key)
        new_fields = updates.get(key)
        if new_fields is not None and new_fields[6] and new_fields != old_fields:
            # Preserve #HttpOnly_ prefix from original line if updater omitted it
            raw_dom = old_fields[0] if old_fields[0].startswith(_HTTPONLY_PREFIX) else new_fields[0]
            merged = (raw_dom, *new_fields[1:])
            out_lines.append("\t".join(merged))
            changed = True
        else:
            out_lines.append(line)

    for key, new_fields in updates.items():
        if key not in seen and new_fields[6]:
            out_lines.append("\t".join(new_fields))
            changed = True

    rendered = "\n".join(out_lines) + "\n"
    return rendered, changed


def _atomic_write_cookie_file(cookie_path: str, content: str) -> bool:
    """Atomically replace cookie_path content; degrade silently on read-only mounts."""
    parent_dir = os.path.dirname(os.path.abspath(cookie_path)) or "."
    temp_out: Optional[str] = None
    try:
        fd, temp_out = tempfile.mkstemp(prefix=".ytdlp-cookie-sync-", suffix=".txt", dir=parent_dir)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        with contextlib.suppress(OSError):
            mode = os.stat(cookie_path).st_mode & 0o777
            os.chmod(temp_out, mode)
        os.replace(temp_out, cookie_path)
        temp_out = None
        return True
    except OSError as e:
        logger.debug("cookie_writeback_skipped", reason=str(e))
        return False
    finally:
        if temp_out is not None:
            with contextlib.suppress(OSError):
                os.unlink(temp_out)


def _matches_domain_suffix(domain: str, normalized_suffix: Optional[str]) -> bool:
    """Return True if domain matches normalized_suffix (or if no filter is set)."""
    if not normalized_suffix:
        return True
    dom = domain.lstrip(".").lower()
    return dom == normalized_suffix or dom.endswith(f".{normalized_suffix}")


def _build_domain_cookie_updates(
    existing: Dict[CookieKey, CookieFields],
    clean_values: Dict[str, str],
    expires_epoch: int,
    normalized_suffix: Optional[str],
) -> Dict[CookieKey, CookieFields]:
    """Compute Netscape cookie line updates restricted to normalized_suffix."""
    updates: Dict[CookieKey, CookieFields] = {}
    matched_names: set[str] = set()

    for key, fields in existing.items():
        if not _matches_domain_suffix(key[0], normalized_suffix):
            continue
        name = fields[5]
        if name in clean_values:
            matched_names.add(name)
            exp = str(expires_epoch) if expires_epoch > 0 else fields[4]
            updates[key] = (*fields[:4], exp, name, clean_values[name])

    target_domains = (
        (f".{normalized_suffix}",) if normalized_suffix else (".youtube.com", ".google.com")
    )
    default_exp = str(expires_epoch) if expires_epoch > 0 else "0"
    for name, value in clean_values.items():
        if name not in matched_names:
            for dom in target_domains:
                updates[(dom, "/", name)] = (dom, "TRUE", "/", "TRUE", default_exp, name, value)
    return updates


def update_netscape_cookie_values(
    cookie_path: str,
    rotated_values: Dict[str, str],
    expires_epoch: int = 0,
    domain_suffix: Optional[str] = None,
) -> bool:
    """Update named cookies (e.g. __Secure-1PSIDTS, SIDCC) for matching domains.

    Args:
        cookie_path: Path to Netscape cookie file on disk.
        rotated_values: Mapping of cookie_name -> new non-empty value.
        expires_epoch: New expiration timestamp (0 preserves or sets session/future expiry).
        domain_suffix: Optional domain filter (e.g. "youtube.com" or "google.com") so
            domain-scoped session tokens are never overwritten across domains.

    Returns:
        True when at least one cookie changed and was written to disk.
    """
    clean_values = {k: v for k, v in rotated_values.items() if k and v}
    if not clean_values or not os.path.isfile(cookie_path):
        return False

    normalized_suffix = domain_suffix.lstrip(".").lower() if domain_suffix else None

    with _COOKIE_FILE_LOCK:
        try:
            with open(cookie_path, "r", encoding="utf-8", errors="replace") as f:
                original = f.read()
        except OSError:
            return False

        existing = parse_netscape_cookies(original)
        updates = _build_domain_cookie_updates(
            existing, clean_values, expires_epoch, normalized_suffix
        )
        rendered, changed = _render_updated_netscape(original, updates)
        if not changed:
            return False
        return _atomic_write_cookie_file(cookie_path, rendered)


def merge_cookie_jar_file(source_path: str, temp_jar_path: str) -> bool:
    """Merge non-empty rotated cookies from a yt-dlp temp jar back into source_path.

    Never deletes core long-lived login cookies (SID, __Secure-1PSID). If
    yt-dlp stripped all core auth cookies (e.g. session was rejected), the
    write-back is aborted so the source file is not corrupted.
    """
    if not os.path.isfile(source_path) or not os.path.isfile(temp_jar_path):
        return False

    with _COOKIE_FILE_LOCK:
        try:
            with open(source_path, "r", encoding="utf-8", errors="replace") as src_f:
                original_text = src_f.read()
            with open(temp_jar_path, "r", encoding="utf-8", errors="replace") as tmp_f:
                updated_text = tmp_f.read()
        except OSError:
            return False

        orig_entries = parse_netscape_cookies(original_text)
        new_entries = parse_netscape_cookies(updated_text)
        if not new_entries:
            return False

        orig_auth = {f[5] for f in orig_entries.values() if f[5] in _CORE_AUTH_COOKIES and f[6]}
        new_auth = {f[5] for f in new_entries.values() if f[5] in _CORE_AUTH_COOKIES and f[6]}
        if orig_auth and not new_auth:
            logger.warning("cookie_writeback_aborted_auth_stripped")
            return False

        rendered, changed = _render_updated_netscape(original_text, new_entries)
        if not changed:
            return False
        return _atomic_write_cookie_file(source_path, rendered)


@contextlib.contextmanager
def exec_cookie_copy(cmd: List[str], persist_updates: bool = False) -> Iterator[List[str]]:
    """Yield the command with its --cookies argument pointing to a temp copy.

    Args:
        cmd: yt-dlp command argument list.
        persist_updates: When True and the with-block exits cleanly without
            an exception, merge rotated cookie tokens back into the original
            cookie file if writable.

    Yields:
        The command list, with the cookie path swapped for a private
        writable copy that is deleted on exit.
    """
    try:
        cookie_index = cmd.index("--cookies") + 1
    except ValueError:
        yield cmd
        return

    if cookie_index >= len(cmd):
        yield cmd
        return

    cookie_path = cmd[cookie_index]
    if not os.path.isfile(cookie_path):
        yield cmd
        return

    fd, temp_path = tempfile.mkstemp(prefix="ytdlp-cookies-", suffix=".txt")
    succeeded = False
    try:
        with _COOKIE_FILE_LOCK, os.fdopen(fd, "wb") as target, open(cookie_path, "rb") as source:
            shutil.copyfileobj(source, target)

        patched = list(cmd)
        patched[cookie_index] = temp_path
        yield patched
        succeeded = True
    finally:
        if succeeded and persist_updates:
            merge_cookie_jar_file(cookie_path, temp_path)
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
