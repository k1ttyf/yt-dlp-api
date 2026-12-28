"""Unit tests for the real-Chromium cookie-refresher sidecar modules."""

import http.cookiejar
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.cookie_service import CookieService
from cookie_refresher.cdp import build_chromium_args, cleanup_profile_locks
from cookie_refresher.netscape import (
    atomic_write_netscape_file,
    format_netscape_cookies,
    has_youtube_auth_cookies,
)
from cookie_refresher.refresher import BrowserCookieRefresher, RefresherConfig, parse_first_api_key
from cookie_refresher.totp import generate_totp_code, parse_totp_secret, seconds_remaining_in_window


class TestTotpGenerator:
    """Tests for Google Authenticator RFC 6238 TOTP generation."""

    def test_rfc6238_sha1_vector(self) -> None:
        """Matches RFC 6238 SHA-1 reference vector for ASCII '12345678901234567890'."""
        # Base32("12345678901234567890") == "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        secret = "GEZD GNBV GY3T QOJQ GEZD GNBV GY3T QOJQ"
        assert generate_totp_code(secret, at_time=59) == "287082"
        assert generate_totp_code(secret, at_time=1111111109) == "081804"

    def test_parses_otpauth_uri_and_spaced_lowercase_secret(self) -> None:
        """Accepts both raw spaced keys and full otpauth:// QR URIs."""
        uri = "otpauth://totp/Google:bot@example.com?secret=jbsw%20y3dp%20ehpk%203pxp&issuer=Google"
        norm, digits, period = parse_totp_secret(uri)
        assert norm == "JBSWY3DPEHPK3PXP"
        assert digits == 6
        assert period == 30
        assert len(generate_totp_code(uri, at_time=1700000000)) == 6
        assert 0.0 < seconds_remaining_in_window(at_time=1700000005.0, period=30) <= 30.0


class TestNetscapeSerializer:
    """Tests for CDP cookie conversion and MozillaCookieJar compatibility."""

    def test_formats_session_and_persistent_cookies_for_mozilla_jar_and_cookie_service(
        self, tmp_path: Path
    ) -> None:
        """Session cookies (expires <= 0) get a future epoch so MozillaCookieJar keeps them."""
        cdp_cookies = [
            {
                "domain": ".youtube.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "expires": 1999999999.0,
                "session": False,
                "name": "__Secure-1PSID",
                "value": "psid-value",
            },
            {
                "domain": ".youtube.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "expires": -1,
                "session": True,
                "name": "__Secure-1PSIDTS",
                "value": "psidts-session-value",
            },
            {
                "domain": ".youtube.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "expires": 1999999999.0,
                "session": False,
                "name": "LOGIN_INFO",
                "value": "login-info-val",
            },
            {
                "domain": ".example.org",
                "path": "/",
                "secure": False,
                "expires": 1999999999.0,
                "name": "UNRELATED",
                "value": "ignored",
            },
        ]

        assert has_youtube_auth_cookies(cdp_cookies) is True
        content = format_netscape_cookies(cdp_cookies)
        cookie_path = tmp_path / "youtube.txt"
        atomic_write_netscape_file(str(cookie_path), content)

        # 1. Python's MozillaCookieJar (used inside yt-dlp) loads all 3 YouTube cookies unexpired
        jar = http.cookiejar.MozillaCookieJar(str(cookie_path))
        jar.load()
        loaded_names = {c.name for c in jar}
        assert loaded_names == {"__Secure-1PSID", "__Secure-1PSIDTS", "LOGIN_INFO"}

        # 2. CookieService Netscape format validation succeeds
        svc = CookieService({"providers": {"youtube": {"cookie_path": str(cookie_path)}}})
        assert svc.validate_netscape_format(cookie_path.read_text(), "youtube") is True


class TestChromiumArgsAndLocks:
    """Tests for anti-detection Chromium flags and stale lock cleanup."""

    def test_chromium_args_exclude_headless_and_webdriver_flags(self) -> None:
        """Chromium runs headed on Xvfb without --headless or --enable-automation."""
        args = build_chromium_args(
            "/usr/bin/chromium",
            "/data/chrome-profile",
            9222,
            proxy_url="http://proxy.internal:1080",
        )
        assert "--headless" not in args
        assert "--enable-automation" not in args
        assert "--disable-blink-features=AutomationControlled" in args
        assert "--proxy-server=http://proxy.internal:1080" in args

    def test_cleanup_profile_locks_removes_singleton_files(self, tmp_path: Path) -> None:
        """Stale SingletonLock files from previous container boots are removed."""
        lock_file = tmp_path / "SingletonLock"
        lock_file.write_text("stale")
        cleanup_profile_locks(str(tmp_path))
        assert not lock_file.exists()


class TestBrowserCookieRefresherFlow:
    """Tests for BrowserCookieRefresher session refresh, auto-login, and CAPTCHA safety."""

    @staticmethod
    def _authenticated_cookies() -> list[dict[str, object]]:
        return [
            {
                "domain": ".youtube.com",
                "path": "/",
                "secure": True,
                "expires": 1999999999,
                "name": "__Secure-1PSID",
                "value": "psid-ok",
            },
            {
                "domain": ".youtube.com",
                "path": "/",
                "secure": True,
                "expires": 1999999999,
                "name": "__Secure-1PSIDTS",
                "value": "psidts-ok",
            },
            {
                "domain": ".youtube.com",
                "path": "/",
                "secure": True,
                "expires": 1999999999,
                "name": "LOGIN_INFO",
                "value": "li-ok",
            },
        ]

    def test_parse_first_api_key(self) -> None:
        """Extracts first API key from JSON array or plain string."""
        assert parse_first_api_key('["secret-1", "secret-2"]') == "secret-1"
        assert parse_first_api_key("plain-key") == "plain-key"
        assert parse_first_api_key("") is None

    @pytest.mark.asyncio
    async def test_refresh_already_logged_in_freezes_on_robots_and_closes_browser(
        self, tmp_path: Path
    ) -> None:
        """Active profile navigates to robots.txt, closes browser, writes file, and reloads API."""
        cookie_out = tmp_path / "youtube.txt"
        events: list[str] = []

        session = MagicMock()
        session.navigate = AsyncMock(side_effect=lambda url, **_: events.append(f"nav:{url}"))
        session.get_all_cookies = AsyncMock(return_value=self._authenticated_cookies())
        session.evaluate = AsyncMock(return_value=True)
        session.close = AsyncMock(side_effect=lambda: events.append("closed"))

        async def factory():
            return session

        cfg = RefresherConfig(
            cookie_path=str(cookie_out),
            api_reload_url="http://ytdlp-api:8000/api/v1/admin/reload-cookie",
            api_key="k1",
            min_force_interval_seconds=0,
        )
        refresher = BrowserCookieRefresher(cfg, session_factory=factory)

        mock_http = MagicMock()
        mock_http.__aenter__ = AsyncMock(return_value=mock_http)
        mock_http.__aexit__ = AsyncMock(return_value=False)
        mock_http.post = AsyncMock()

        with patch("cookie_refresher.refresher.httpx.AsyncClient", return_value=mock_http):
            result = await refresher.refresh_once(force=True)

        assert result["refreshed"] is True
        assert cookie_out.is_file()
        assert "nav:https://www.youtube.com/robots.txt" in events
        assert "closed" in events
        mock_http.post.assert_awaited_once()
        assert mock_http.post.call_args.kwargs["headers"]["X-API-Key"] == "k1"

    @pytest.mark.asyncio
    async def test_auto_login_with_totp_and_export(self, tmp_path: Path) -> None:
        """Logged-out session signs in with email, password, and 6-digit TOTP code."""
        cookie_out = tmp_path / "youtube.txt"
        logged_in_state = {"done": False}

        session = MagicMock()
        session.navigate = AsyncMock()
        session.close = AsyncMock()
        session.press_enter = AsyncMock()
        session.click_selector = AsyncMock(return_value=False)

        typed_inputs: list[tuple[str, str]] = []

        async def fake_focus_and_type(selector: str, text: str) -> bool:
            typed_inputs.append((selector, text))
            if "totp" in selector:
                logged_in_state["done"] = True
            return True

        session.focus_and_type = AsyncMock(side_effect=fake_focus_and_type)
        session.get_element_center = AsyncMock(return_value=(100.0, 100.0))

        async def fake_cookies():
            return self._authenticated_cookies() if logged_in_state["done"] else []

        async def fake_eval(expr: str):
            if "recaptcha" in expr:
                return None
            if "location.href" in expr:
                return (
                    "https://www.youtube.com/"
                    if logged_in_state["done"]
                    else "https://accounts.google.com/signin/v2/challenge/totp"
                )
            if "LOGGED_IN" in expr:
                return logged_in_state["done"]
            return None

        session.get_all_cookies = AsyncMock(side_effect=fake_cookies)
        session.evaluate = AsyncMock(side_effect=fake_eval)

        cfg = RefresherConfig(
            cookie_path=str(cookie_out),
            google_email="bot@example.com",
            google_password="test-password",
            google_totp_secret="JBSWY3DPEHPK3PXP",
            api_reload_url=None,
            min_force_interval_seconds=0,
        )

        async def factory():
            return session

        refresher = BrowserCookieRefresher(cfg, session_factory=factory)
        with patch("cookie_refresher.refresher.asyncio.sleep", new=AsyncMock()):
            result = await refresher.refresh_once(force=True)

        assert result["refreshed"] is True
        assert cookie_out.is_file()
        assert any(sel.startswith('input[type="email"]') for sel, _ in typed_inputs)
        assert any(sel.startswith('input[type="password"]') for sel, _ in typed_inputs)
        totp_entries = [val for sel, val in typed_inputs if "totp" in sel]
        assert len(totp_entries) == 1
        assert len(totp_entries[0]) == 6 and totp_entries[0].isdigit()

    @pytest.mark.asyncio
    async def test_captcha_gate_aborts_immediately_and_requests_manual_novnc(
        self, tmp_path: Path
    ) -> None:
        """CAPTCHA detection stops automated login immediately without interacting with it."""
        session = MagicMock()
        session.navigate = AsyncMock()
        session.close = AsyncMock()
        session.get_all_cookies = AsyncMock(return_value=[])
        session.focus_and_type = AsyncMock()

        async def fake_eval(expr: str):
            if "recaptcha" in expr:
                return "captcha_challenge"
            return False

        session.evaluate = AsyncMock(side_effect=fake_eval)

        cfg = RefresherConfig(
            cookie_path=str(tmp_path / "youtube.txt"),
            google_email="bot@example.com",
            google_password="test-password",
            api_reload_url=None,
        )

        async def factory():
            return session

        refresher = BrowserCookieRefresher(cfg, session_factory=factory)
        result = await refresher.refresh_once(force=True)

        assert result == {"refreshed": False, "reason": "captcha_challenge"}
        assert refresher.manual_login_required is True
        session.focus_and_type.assert_not_called()

    def test_is_post_login_redirect_ignores_continue_query_and_setsid(self) -> None:
        """Query string ?continue=...youtube.com and SetSID hop must not abort login early."""
        assert (
            BrowserCookieRefresher._is_post_login_redirect(
                "https://accounts.google.com/v3/signin/challenge/pwd"
                "?service=youtube&continue=https%3A%2F%2Fwww.youtube.com%2F%3Fhl%3Den"
            )
            is False
        )
        assert (
            BrowserCookieRefresher._is_post_login_redirect(
                "https://accounts.google.com/v3/signin/challenge/totp"
                "?continue=https://www.youtube.com/?hl=en"
            )
            is False
        )
        assert (
            BrowserCookieRefresher._is_post_login_redirect(
                "https://accounts.youtube.com/accounts/SetSID?ssdc=1"
            )
            is False
        )
        assert BrowserCookieRefresher._is_post_login_redirect("https://www.youtube.com/?hl=en")
        assert BrowserCookieRefresher._is_post_login_redirect("https://myaccount.google.com/")
        assert BrowserCookieRefresher._is_post_login_redirect(
            "https://accounts.google.com/signin/v2/speedbump/passkey"
        )

    @staticmethod
    def _build_setsid_login_session(
        stale_cookies: list[dict[str, object]],
        fresh_cookies: list[dict[str, object]],
        typed_inputs: list[tuple[str, str]],
    ) -> MagicMock:
        """Build a mocked CDP session simulating ?continue=youtube.com, TOTP, and SetSID hop."""
        stage = {"step": "initial", "setsid_polls": 0}
        stage_urls = {
            "initial": (
                "https://accounts.google.com/v3/signin/identifier"
                "?continue=https%3A%2F%2Fwww.youtube.com%2F%3Fhl%3Den"
            ),
            "totp_prompt": (
                "https://accounts.google.com/v3/signin/challenge/totp"
                "?continue=https%3A%2F%2Fwww.youtube.com%2F%3Fhl%3Den"
            ),
            "logged_in": "https://www.youtube.com/?hl=en",
        }

        async def fake_focus_and_type(selector: str, text: str) -> bool:
            typed_inputs.append((selector, text))
            if "password" in selector:
                stage["step"] = "totp_prompt"
            elif "totp" in selector:
                stage["step"] = "setsid_1"
            return True

        async def fake_center(selector: str) -> tuple[float, float] | None:
            return (
                None if ("totp" in selector and stage["step"] != "totp_prompt") else (100.0, 100.0)
            )

        async def fake_eval(expr: str) -> object:
            if "LOGGED_IN" in expr:
                return stage["step"] == "logged_in"
            if "location.href" not in expr:
                return None
            if stage["step"] == "setsid_1":
                stage["step"] = "logged_in"
                return "https://accounts.youtube.com/accounts/SetSID?ssdc=1"
            return stage_urls[str(stage["step"])]

        session = MagicMock()
        session.navigate = AsyncMock()
        session.close = AsyncMock()
        session.press_enter = AsyncMock()
        session.click_selector = AsyncMock(return_value=False)
        session.focus_and_type = AsyncMock(side_effect=fake_focus_and_type)
        session.get_element_center = AsyncMock(side_effect=fake_center)
        session.get_all_cookies = AsyncMock(
            side_effect=lambda: fresh_cookies if stage["step"] == "logged_in" else stale_cookies
        )
        session.evaluate = AsyncMock(side_effect=fake_eval)
        return session

    @pytest.mark.asyncio
    async def test_auto_login_waits_past_continue_url_and_stale_cookies_until_setsid_finishes(
        self, tmp_path: Path
    ) -> None:
        """Stale pre-login cookies and ?continue=youtube.com URL do not skip TOTP or SetSID."""
        cookie_out = tmp_path / "youtube.txt"
        stale_cookies = [
            {**c, "value": f"stale-{c['value']}"} for c in self._authenticated_cookies()
        ]
        typed_inputs: list[tuple[str, str]] = []
        session = self._build_setsid_login_session(
            stale_cookies, self._authenticated_cookies(), typed_inputs
        )

        cfg = RefresherConfig(
            cookie_path=str(cookie_out),
            google_email="bot@example.com",
            google_password="test-password",
            google_totp_secret="JBSWY3DPEHPK3PXP",
            api_reload_url=None,
            min_force_interval_seconds=0,
        )

        async def factory():
            return session

        refresher = BrowserCookieRefresher(cfg, session_factory=factory)
        with patch("cookie_refresher.refresher.asyncio.sleep", new=AsyncMock()):
            result = await refresher.refresh_once(force=True)

        assert result["refreshed"] is True
        assert any("totp" in sel for sel, _ in typed_inputs)
        written = cookie_out.read_text()
        assert "psid-ok" in written
        assert "stale-psid-ok" not in written
