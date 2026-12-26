"""Unit tests for the background YouTube RotateCookies keep-alive service."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.services.cookie_rotator as rotator_module
from app.services.cookie_rotator import cookie_rotation_scheduler, rotate_youtube_cookies_once

SAMPLE_NETSCAPE = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t1999999999\t__Secure-1PSID\tpsid-long-lived\n"
    ".youtube.com\tTRUE\t/\tTRUE\t1999999999\t__Secure-1PSIDTS\tsidts-old\n"
    ".youtube.com\tTRUE\t/\tTRUE\t1999999999\tSIDCC\tsidcc-old\n"
)


class TestCookieRotator:
    """Tests for RotateCookies handshake and Netscape persistence."""

    @pytest.mark.asyncio
    async def test_rotates_and_persists_new_psidts_via_httpx(self, tmp_path: Path) -> None:
        """Test RotateCookiesPage + RotateCookies updates __Secure-1PSIDTS and SIDCC on disk."""
        cookie_file = tmp_path / "youtube.txt"
        cookie_file.write_text(SAMPLE_NETSCAPE)

        page_resp = MagicMock()
        page_resp.status_code = 200
        page_resp.text = "<script>init('-5270579600125631160', 1, 0)</script>"
        page_resp.cookies = {}

        rotate_resp = MagicMock()
        rotate_resp.status_code = 200
        rotate_resp.cookies = {
            "__Secure-1PSIDTS": "sidts-fresh-rotated",
            "SIDCC": "sidcc-fresh",
        }

        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.get = AsyncMock(return_value=page_resp)
        mock_client.post = AsyncMock(return_value=rotate_resp)

        with (
            patch.object(
                rotator_module,
                "_rotate_via_curl_cffi",
                side_effect=ImportError("no curl_cffi in test venv"),
            ),
            patch.object(rotator_module.httpx, "AsyncClient", return_value=mock_client),
        ):
            ok = await rotate_youtube_cookies_once(str(cookie_file), proxy_url="http://warp:1080")

        assert ok is True
        content = cookie_file.read_text()
        assert "__Secure-1PSIDTS\tsidts-fresh-rotated" in content
        assert "SIDCC\tsidcc-fresh" in content
        assert "__Secure-1PSID\tpsid-long-lived" in content

    @pytest.mark.asyncio
    async def test_google_fallback_does_not_clobber_youtube_domain_token(
        self, tmp_path: Path
    ) -> None:
        """Tokens from accounts.google.com only update .google.com, never .youtube.com."""
        dual_domain_netscape = (
            SAMPLE_NETSCAPE
            + ".google.com\tTRUE\t/\tTRUE\t1999999999\t__Secure-1PSID\tg-psid\n"
            + ".google.com\tTRUE\t/\tTRUE\t1999999999\t__Secure-1PSIDTS\tg-old-ts\n"
        )
        cookie_file = tmp_path / "youtube.txt"
        cookie_file.write_text(dual_domain_netscape)

        page_resp = MagicMock(status_code=200, text="<html></html>", cookies={})
        google_resp = MagicMock(
            status_code=200,
            cookies={"__Secure-1PSIDTS": "sidts-from-google"},
        )

        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.get = AsyncMock(return_value=page_resp)
        mock_client.post = AsyncMock(return_value=google_resp)

        with (
            patch.object(rotator_module, "_rotate_via_curl_cffi", side_effect=ImportError),
            patch.object(rotator_module.httpx, "AsyncClient", return_value=mock_client),
        ):
            ok = await rotate_youtube_cookies_once(str(cookie_file))

        assert ok is True
        text = cookie_file.read_text()
        assert ".google.com\tTRUE\t/\tTRUE" in text
        assert "sidts-from-google" in text
        # .youtube.com token must NOT be overwritten by .google.com token
        assert ".youtube.com\tTRUE\t/\tTRUE\t1999999999\t__Secure-1PSIDTS\tsidts-old" in text

    @pytest.mark.asyncio
    async def test_skips_missing_or_unauthenticated_cookie_file(self, tmp_path: Path) -> None:
        """Returns False without network calls when cookie file is absent or lacks SID/PSID."""
        assert await rotate_youtube_cookies_once(str(tmp_path / "missing.txt")) is False

        anon_file = tmp_path / "anon.txt"
        anon_file.write_text(
            "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tCONSENT\tYES\n"
        )
        assert await rotate_youtube_cookies_once(str(anon_file)) is False

    @pytest.mark.asyncio
    async def test_scheduler_run_once_invokes_callback(self, tmp_path: Path) -> None:
        """Scheduler triggers on_rotated callback when rotation updates cookies."""
        triggered = []

        with patch.object(
            rotator_module, "rotate_youtube_cookies_once", new=AsyncMock(return_value=True)
        ):
            res = await cookie_rotation_scheduler(
                cookie_path=str(tmp_path / "youtube.txt"),
                interval_seconds=0.01,
                on_rotated=lambda: triggered.append(True),
                run_once=True,
            )

        assert res is True
        assert triggered == [True]
