"""RFC 6238 TOTP generator for Google Authenticator 2-Step Verification."""

import base64
import hashlib
import hmac
import struct
import time
from typing import Optional, Tuple
from urllib.parse import parse_qs, urlparse


def parse_totp_secret(raw_secret: str) -> Tuple[str, int, int]:
    """Extract normalized Base32 secret, digits, and period from key or otpauth URI.

    Args:
        raw_secret: Raw Base32 key (with optional spaces/dashes) or otpauth:// URI.

    Returns:
        Tuple of (normalized_base32_secret, digits, period_seconds).

    Raises:
        ValueError: If no valid Base32 secret is present.
    """
    cleaned = raw_secret.strip()
    digits = 6
    period = 30

    if cleaned.lower().startswith("otpauth://"):
        parsed = urlparse(cleaned)
        query = parse_qs(parsed.query)
        secret_vals = query.get("secret", [])
        if not secret_vals:
            raise ValueError("otpauth URI missing 'secret' parameter")
        cleaned = secret_vals[0]
        if "digits" in query:
            digits = int(query["digits"][0])
        if "period" in query:
            period = int(query["period"][0])

    normalized = "".join(ch for ch in cleaned.upper() if ch.isalnum())
    if not normalized:
        raise ValueError("TOTP secret is empty")

    padding = (-len(normalized)) % 8
    base64.b32decode(normalized + ("=" * padding), casefold=True)
    return normalized, digits, period


def seconds_remaining_in_window(
    at_time: Optional[float] = None,
    period: int = 30,
) -> float:
    """Return remaining seconds in the current TOTP time window."""
    now = time.time() if at_time is None else at_time
    return float(period) - (now % float(period))


def generate_totp_code(raw_secret: str, at_time: Optional[float] = None) -> str:
    """Compute the current RFC 6238 TOTP code compatible with Google Authenticator.

    Args:
        raw_secret: Base32 secret key or otpauth:// URI.
        at_time: Optional Unix timestamp (defaults to current wall-clock time).

    Returns:
        Zero-padded numeric TOTP code (typically 6 digits).
    """
    normalized, digits, period = parse_totp_secret(raw_secret)
    padding = (-len(normalized)) % 8
    key = base64.b32decode(normalized + ("=" * padding), casefold=True)

    now = int(time.time() if at_time is None else at_time)
    counter = now // period
    counter_bytes = struct.pack(">Q", counter)

    digest = hmac.new(key, counter_bytes, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    otp = binary % (10**digits)
    return str(otp).zfill(digits)
