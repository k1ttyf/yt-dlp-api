"""Browser-backed YouTube cookie refresher with Google Authenticator TOTP & noVNC."""

import asyncio
import contextlib
import inspect
import json
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Coroutine, Dict, Optional, Tuple
from urllib.parse import urlparse

import httpx
import structlog

from cookie_refresher.cdp import CDPSession
from cookie_refresher.netscape import (
    atomic_write_netscape_file,
    format_netscape_cookies,
    has_youtube_auth_cookies,
)
from cookie_refresher.totp import generate_totp_code, seconds_remaining_in_window

logger = structlog.get_logger(__name__)

YOUTUBE_HOME_URL = "https://www.youtube.com/?hl=en"
YOUTUBE_ROBOTS_URL = "https://www.youtube.com/robots.txt"
GOOGLE_YOUTUBE_LOGIN_URL = (
    "https://accounts.google.com/ServiceLogin"
    "?service=youtube&uilel=3&passive=true"
    "&continue=https%3A%2F%2Fwww.youtube.com%2F%3Fhl%3Den&hl=en"
)
TOTP_INPUT_SELECTOR = (
    'input[name="totpPin"], input#totpPin, input[autocomplete="one-time-code"], '
    'input[type="tel"][id*="totp"]'
)


def parse_first_api_key(raw_value: Optional[str]) -> Optional[str]:
    """Extract the first API key from a JSON array string or plain key value."""
    if not raw_value:
        return None
    cleaned = raw_value.strip()
    if not cleaned:
        return None
    if cleaned.startswith("["):
        with contextlib.suppress(ValueError, TypeError):
            parsed = json.loads(cleaned)
            if isinstance(parsed, list) and parsed:
                first = str(parsed[0]).strip()
                return first or None
    return cleaned


@dataclass
class RefresherConfig:
    """Configuration for the Chromium cookie refresher sidecar."""

    cookie_path: str = "/cookies/youtube.txt"
    profile_dir: str = "/data/chrome-profile"
    chromium_bin: str = "/usr/bin/chromium"
    cdp_port: int = 9222
    refresh_interval_seconds: int = 1200
    min_force_interval_seconds: int = 30
    login_cooldown_seconds: int = 900
    google_email: Optional[str] = None
    google_password: Optional[str] = None
    google_totp_secret: Optional[str] = None
    proxy_url: Optional[str] = None
    api_reload_url: Optional[str] = "http://ytdlp-api:8000/api/v1/admin/reload-cookie"
    api_key: Optional[str] = None

    @classmethod
    def from_env(cls) -> "RefresherConfig":
        """Build configuration from container environment variables."""
        raw_api_key = os.environ.get("API_KEY") or os.environ.get("APP_SECURITY_API_KEYS")
        return cls(
            cookie_path=os.environ.get("COOKIE_PATH", "/cookies/youtube.txt"),
            profile_dir=os.environ.get("CHROME_PROFILE_DIR", "/data/chrome-profile"),
            chromium_bin=os.environ.get("CHROMIUM_BIN", "/usr/bin/chromium"),
            cdp_port=int(os.environ.get("CDP_PORT", "9222")),
            refresh_interval_seconds=int(os.environ.get("REFRESH_INTERVAL_SECONDS", "1200")),
            min_force_interval_seconds=int(os.environ.get("MIN_FORCE_INTERVAL_SECONDS", "30")),
            login_cooldown_seconds=int(os.environ.get("LOGIN_COOLDOWN_SECONDS", "900")),
            google_email=os.environ.get("GOOGLE_EMAIL", "").strip() or None,
            google_password=os.environ.get("GOOGLE_PASSWORD", "").strip() or None,
            google_totp_secret=os.environ.get("GOOGLE_TOTP_SECRET", "").strip() or None,
            proxy_url=os.environ.get("YTDLP_PROXY", "").strip() or None,
            api_reload_url=os.environ.get(
                "API_RELOAD_URL",
                "http://ytdlp-api:8000/api/v1/admin/reload-cookie",
            ).strip()
            or None,
            api_key=parse_first_api_key(raw_api_key),
        )


SessionFactory = Callable[[], Coroutine[Any, Any, CDPSession]]


class BrowserCookieRefresher:
    """Serializes real-Chromium YouTube session refreshes and exports cookies.txt."""

    def __init__(
        self,
        config: RefresherConfig,
        session_factory: Optional[SessionFactory] = None,
    ) -> None:
        """Initialize refresher state and concurrency lock."""
        self.config = config
        self._session_factory = session_factory or self._default_session_factory
        self._lock = asyncio.Lock()
        self.last_refresh_epoch: Optional[float] = None
        self._last_refresh_mono: Optional[float] = None
        self._last_login_block_mono: Optional[float] = None
        self.manual_login_required: bool = False
        self.last_error: Optional[str] = None
        self.interactive_active: bool = False

    async def _default_session_factory(self) -> CDPSession:
        """Launch a real Chromium CDP session using configured paths and proxy."""
        return await CDPSession.launch(
            chromium_bin=self.config.chromium_bin,
            profile_dir=self.config.profile_dir,
            cdp_port=self.config.cdp_port,
            proxy_url=self.config.proxy_url,
        )

    def get_status(self) -> Dict[str, Any]:
        """Return health and session status metadata (never includes secrets)."""
        return {
            "status": "degraded" if self.manual_login_required else "ok",
            "cookie_file_exists": os.path.isfile(self.config.cookie_path),
            "last_refresh_epoch": self.last_refresh_epoch,
            "manual_login_required": self.manual_login_required,
            "interactive_active": self.interactive_active,
            "auto_login_configured": bool(self.config.google_email and self.config.google_password),
            "totp_configured": bool(self.config.google_totp_secret),
            "last_error": self.last_error,
        }

    def _is_within_force_cooldown(self) -> bool:
        """Return True if a forced refresh already succeeded seconds ago."""
        if self._last_refresh_mono is None or not os.path.isfile(self.config.cookie_path):
            return False
        elapsed = time.monotonic() - self._last_refresh_mono
        return elapsed < float(self.config.min_force_interval_seconds)

    def _is_login_on_cooldown(self) -> bool:
        """Return True if automated sign-in is paused after a manual challenge block."""
        if self._last_login_block_mono is None:
            return False
        elapsed = time.monotonic() - self._last_login_block_mono
        return elapsed < float(self.config.login_cooldown_seconds)

    async def _is_youtube_logged_in(self, session: CDPSession) -> bool:
        """Check both YouTube's ytcfg.LOGGED_IN state and browser auth cookies."""
        cookies = await session.get_all_cookies()
        if not has_youtube_auth_cookies(cookies):
            return False
        logged_in = await session.evaluate("""
            (() => {
                if (window.ytcfg && typeof window.ytcfg.get === 'function') {
                    if (window.ytcfg.get('LOGGED_IN') === true) return true;
                }
                if (window.ytcfg && window.ytcfg.data_ && window.ytcfg.data_.LOGGED_IN === true) {
                    return true;
                }
                return Boolean(document.querySelector('button#avatar-btn'));
            })()
            """)
        return bool(logged_in)

    async def _get_safe_page_location(self, session: CDPSession) -> str:
        """Return current page origin + path without query parameters for safe logging."""
        raw_url = str(await session.evaluate("location.href") or "")
        if not raw_url:
            return ""
        parsed = urlparse(raw_url)
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

    async def _handle_youtube_consent_if_needed(self, session: CDPSession) -> None:
        """Accept or dismiss consent.youtube.com interstitials common on European VPS IPs."""
        current_url = str(await session.evaluate("location.href") or "")
        if "consent.youtube.com" not in current_url and "consent.google.com" not in current_url:
            return
        clicked = await session.click_selector(
            'form[action*="save"] button, button[jsname="b3VHJd"], button[jsname="tWT92d"]'
        )
        if clicked:
            await asyncio.sleep(3.0)

    async def _detect_manual_gate(self, session: CDPSession) -> Optional[str]:
        """Detect visible CAPTCHA challenges or security blocks without interacting with them.

        Google's standard sign-in HTML always embeds a hidden 0x0 ``img#captchaimg``,
        ``input[type="hidden"][name="ca"]``, and an invisible reCAPTCHA Enterprise
        anchor badge. Only visible challenges blocking login are treated as gates.
        """
        gate = await session.evaluate("""
            (() => {
                const isVisible = (el) => {
                    if (!el) return false;
                    const rect = el.getBoundingClientRect();
                    if (rect.width < 25 || rect.height < 25) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' ||
                        style.visibility === 'hidden' ||
                        parseFloat(style.opacity || '1') === 0) {
                        return false;
                    }
                    return el.offsetParent !== null;
                };
                const captchaImg = document.querySelector('img#captchaimg');
                const captchaInput = document.querySelector(
                    'input#ca:not([type="hidden"]), input[name="ca"]:not([type="hidden"])'
                );
                if (isVisible(captchaImg) && isVisible(captchaInput)) {
                    return 'captcha_challenge';
                }
                const bframes = document.querySelectorAll(
                    'iframe[src*="recaptcha"][src*="bframe"]'
                );
                for (const frame of bframes) {
                    const rect = frame.getBoundingClientRect();
                    const style = window.getComputedStyle(frame);
                    if (rect.width > 150 && rect.height > 150 &&
                        style.display !== 'none' &&
                        style.visibility !== 'hidden' &&
                        parseFloat(style.opacity || '1') > 0 &&
                        rect.bottom > 0 && rect.right > 0) {
                        return 'captcha_challenge';
                    }
                }
                const bodyText = (document.body && document.body.innerText) || '';
                if (bodyText.includes('This browser or app may not be secure') ||
                    bodyText.includes("Couldn't sign you in")) {
                    return 'google_browser_security_block';
                }
                return null;
            })()
            """)
        return str(gate) if isinstance(gate, str) and gate else None

    def _mark_manual_login_needed(self, reason: str) -> Dict[str, Any]:
        """Record that user interaction via noVNC is required and pause auto-login."""
        self.manual_login_required = True
        self.last_error = reason
        self._last_login_block_mono = time.monotonic()
        logger.warning(
            "manual_login_required_via_novnc",
            reason=reason,
            hint="Forward port 6080 via SSH and call POST /interactive/start to sign in once",
        )
        return {"refreshed": False, "reason": reason}

    async def _submit_email_step(self, session: CDPSession, email: str) -> bool:
        """Select existing account tile or type email address on Google sign-in."""
        escaped_email = json.dumps(email)
        chooser_selector = f"[data-identifier={escaped_email}]"
        if await session.click_selector(chooser_selector):
            await asyncio.sleep(2.0)
            return True

        for _ in range(15):
            if await self._detect_manual_gate(session):
                return False
            if await session.focus_and_type('input[type="email"], input#identifierId', email):
                await asyncio.sleep(0.4)
                if not await session.click_selector("#identifierNext button, #identifierNext"):
                    await session.press_enter()
                return True
            await asyncio.sleep(0.6)
        return False

    async def _submit_password_step(self, session: CDPSession, password: str) -> bool:
        """Wait for Google password field, type password, and submit."""
        for _ in range(20):
            if await self._detect_manual_gate(session):
                return False
            center = await session.get_element_center(
                'input[type="password"], input[name="Passwd"]'
            )
            if center is not None:
                await asyncio.sleep(0.8)
                typed = await session.focus_and_type(
                    'input[type="password"], input[name="Passwd"]',
                    password,
                )
                if typed:
                    await asyncio.sleep(0.4)
                    if not await session.click_selector("#passwordNext button, #passwordNext"):
                        await session.press_enter()
                    return True
            await asyncio.sleep(0.75)
        return False

    async def _try_switch_to_authenticator(self, session: CDPSession) -> bool:
        """Select Google Authenticator option (challenge type 6) if challenge menu shown."""
        if await session.click_selector('[data-challengetype="6"]'):
            await asyncio.sleep(1.5)
            return True

        switched = await session.evaluate("""
            (() => {
                const buttons = Array.from(document.querySelectorAll('button, [role="button"]'));
                for (const btn of buttons) {
                    const txt = (btn.innerText || '').toLowerCase();
                    if (txt.includes('try another way') || txt.includes('другой способ')) {
                        btn.click();
                        return true;
                    }
                }
                return false;
            })()
            """)
        if switched:
            await asyncio.sleep(1.8)
            if await session.click_selector('[data-challengetype="6"]'):
                await asyncio.sleep(1.5)
                return True
        return False

    @staticmethod
    def _is_youtube_host(url: str) -> bool:
        """Return True if URL points to a main YouTube web page (excluding accounts.youtube.com)."""
        host = (urlparse(url).hostname or "").lower()
        return host in ("www.youtube.com", "youtube.com", "m.youtube.com")

    @staticmethod
    def _is_post_login_redirect(url: str) -> bool:
        """Return True if Google has redirected past the password/2FA stage.

        Inspects parsed hostname and path only so ``?continue=https://www.youtube.com``
        query parameters on ``accounts.google.com`` never trigger a false match.
        """
        if not url:
            return False
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if host in ("www.youtube.com", "youtube.com", "m.youtube.com", "myaccount.google.com"):
            return True
        if host == "accounts.google.com" and "/speedbump" in path:
            return True
        return False

    @staticmethod
    def _youtube_cookie_fingerprint(cookies: list[Dict[str, Any]]) -> frozenset[tuple[str, str]]:
        """Build a snapshot of YouTube cookie (name, value) pairs to detect fresh auth cookies."""
        pairs: set[tuple[str, str]] = set()
        for cookie in cookies:
            domain = str(cookie.get("domain", "")).lstrip(".").lower()
            if domain == "youtube.com" or domain.endswith(".youtube.com"):
                name = str(cookie.get("name", ""))
                value = str(cookie.get("value", ""))
                if name and value:
                    pairs.add((name, value))
        return frozenset(pairs)

    async def _submit_totp_code(self, session: CDPSession) -> Optional[str]:
        """Compute and enter the 6-digit Google Authenticator code."""
        if not self.config.google_totp_secret:
            return "totp_required_but_secret_not_configured"
        if seconds_remaining_in_window() < 4.0:
            await asyncio.sleep(4.2)
        code = generate_totp_code(self.config.google_totp_secret)
        await session.focus_and_type(TOTP_INPUT_SELECTOR, code)
        await asyncio.sleep(0.4)
        if not await session.click_selector("#totpNext button, #totpNext"):
            await session.press_enter()
        await asyncio.sleep(2.0)
        return None

    async def _has_fresh_youtube_cookies(
        self,
        session: CDPSession,
        initial_yt_fingerprint: frozenset[tuple[str, str]],
    ) -> bool:
        """Return True if browser now holds YouTube auth cookies different from pre-login ones."""
        cookies = await session.get_all_cookies()
        if not has_youtube_auth_cookies(cookies):
            return False
        return self._youtube_cookie_fingerprint(cookies) != initial_yt_fingerprint

    async def _maybe_switch_challenge_to_totp(
        self,
        session: CDPSession,
        current_url: str,
        already_tried: bool,
    ) -> bool:
        """Try switching a generic Google 2FA challenge screen to Authenticator once."""
        if already_tried or "challenge" not in current_url or not self.config.google_totp_secret:
            return already_tried
        return await self._try_switch_to_authenticator(session)

    async def _complete_post_password_step(
        self,
        session: CDPSession,
        initial_yt_fingerprint: frozenset[tuple[str, str]],
    ) -> Optional[str]:
        """Handle 2-Step Verification TOTP prompt or redirect after password submission.

        Returns:
            None on success, or an error/gate reason string on failure.
        """
        tried_switcher = False
        totp_submitted = False
        for _ in range(30):
            await asyncio.sleep(1.0)
            gate = await self._detect_manual_gate(session)
            if gate:
                return gate

            current_url = str(await session.evaluate("location.href") or "")
            if self._is_post_login_redirect(current_url):
                return None

            if not totp_submitted and await session.get_element_center(TOTP_INPUT_SELECTOR):
                totp_err = await self._submit_totp_code(session)
                if totp_err is not None:
                    return totp_err
                totp_submitted = True
                continue

            tried_switcher = await self._maybe_switch_challenge_to_totp(
                session, current_url, tried_switcher
            )
            if await self._has_fresh_youtube_cookies(session, initial_yt_fingerprint):
                return None

        return "post_login_verification_timeout"

    async def _clear_youtube_cookies(self, session: CDPSession) -> None:
        """Remove stale YouTube cookies from Chromium while keeping Google device-trust cookies."""
        delete_fn = getattr(session, "delete_cookies_for_domains", None)
        if not callable(delete_fn):
            return
        maybe_coro = delete_fn(("youtube.com",))
        if inspect.isawaitable(maybe_coro):
            removed = await maybe_coro
            logger.info("cleared_stale_youtube_cookies", removed=removed)

    async def _check_passive_sso_completed(
        self,
        session: CDPSession,
        initial_yt_fingerprint: frozenset[tuple[str, str]],
    ) -> bool:
        """Return True if Google passive=true SSO already redirected back to YouTube logged in."""
        for _ in range(4):
            current_url = str(await session.evaluate("location.href") or "")
            if "accounts.youtube.com" in current_url:
                await asyncio.sleep(1.5)
                continue
            if not self._is_youtube_host(current_url):
                return False
            await self._handle_youtube_consent_if_needed(session)
            if await self._has_fresh_youtube_cookies(
                session, initial_yt_fingerprint
            ) and await self._is_youtube_logged_in(session):
                logger.info("chromium_google_passive_sso_succeeded")
                return True
            return False
        return False

    async def _ensure_on_youtube_home(self, session: CDPSession) -> None:
        """Settle on YouTube home page and dismiss any consent interstitial."""
        current_url = str(await session.evaluate("location.href") or "")
        if self._is_youtube_host(current_url):
            await asyncio.sleep(2.5)
        else:
            await session.navigate(YOUTUBE_HOME_URL, settle_seconds=4.0)
        await self._handle_youtube_consent_if_needed(session)

    async def _execute_credential_login(
        self,
        session: CDPSession,
        initial_yt_fingerprint: frozenset[tuple[str, str]],
    ) -> Optional[str]:
        """Submit configured Google credentials and verify authenticated YouTube session."""
        gate = await self._detect_manual_gate(session)
        if gate:
            return gate

        if not await self._submit_email_step(session, self.config.google_email or ""):
            return await self._detect_manual_gate(session) or "email_step_failed"

        if not await self._submit_password_step(session, self.config.google_password or ""):
            return await self._detect_manual_gate(session) or "password_step_failed"

        post_err = await self._complete_post_password_step(session, initial_yt_fingerprint)
        if post_err:
            return post_err

        await self._ensure_on_youtube_home(session)
        if await self._is_youtube_logged_in(session):
            logger.info("chromium_google_login_succeeded")
            return None
        return "youtube_session_not_authenticated_after_login"

    async def _perform_google_login(self, session: CDPSession) -> Optional[str]:
        """Run Google passive SSO or email -> password -> TOTP login on accounts.google.com.

        Returns:
            None if login succeeded, otherwise a reason string.
        """
        if self._is_login_on_cooldown():
            return "login_cooldown_active_manual_login_recommended"

        initial_yt_fingerprint = self._youtube_cookie_fingerprint(await session.get_all_cookies())

        logger.info("chromium_google_login_starting")
        await session.navigate(GOOGLE_YOUTUBE_LOGIN_URL, settle_seconds=2.5)

        if await self._check_passive_sso_completed(session, initial_yt_fingerprint):
            return None

        if not self.config.google_email or not self.config.google_password:
            return "credentials_not_configured"

        return await self._execute_credential_login(session, initial_yt_fingerprint)

    async def _notify_api_reload(self) -> str:
        """Notify ytdlp-api to hot-reload and validate the newly written youtube.txt file.

        Returns:
            'ok' when validated (or unconfigured/mocked), 'rejected' when ytdlp-api
            rejects the cookie file with HTTP 400, or 'unreachable'/'error' on
            transient transport or server errors.
        """
        if not self.config.api_reload_url:
            return "skipped"
        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["X-API-Key"] = self.config.api_key
        try:
            async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
                resp = await client.post(
                    self.config.api_reload_url,
                    json={"provider": "youtube"},
                    headers=headers,
                )
        except Exception as e:
            logger.warning("api_cookie_reload_unreachable", error=str(e))
            return "unreachable"

        status_code = getattr(resp, "status_code", None)
        if isinstance(status_code, int):
            if status_code == 400:
                logger.warning("api_cookie_reload_rejected", status_code=status_code)
                return "rejected"
            if status_code >= 400:
                logger.warning("api_cookie_reload_http_error", status_code=status_code)
                return "error"
        return "ok"

    def _read_existing_cookie_file(self) -> Optional[str]:
        """Read current cookie file text for rollback if API validation rejects new export."""
        if not os.path.isfile(self.config.cookie_path):
            return None
        with (
            contextlib.suppress(OSError),
            open(self.config.cookie_path, "r", encoding="utf-8") as handle,
        ):
            return handle.read()
        return None

    def _rollback_cookie_file(self, previous_content: Optional[str]) -> None:
        """Restore previous cookie file contents after a rejected export."""
        if previous_content is not None:
            with contextlib.suppress(OSError):
                atomic_write_netscape_file(self.config.cookie_path, previous_content)
        else:
            with contextlib.suppress(OSError):
                os.unlink(self.config.cookie_path)

    async def _freeze_export_and_close(self, session: CDPSession) -> Dict[str, Any]:
        """Park browser on static robots.txt, dump cookies, close Chromium, and validate."""
        await session.navigate(YOUTUBE_ROBOTS_URL, settle_seconds=1.5)
        cookies = await session.get_all_cookies()
        await session.close()

        if not has_youtube_auth_cookies(cookies):
            self.last_error = "missing_youtube_auth_cookies"
            return {"refreshed": False, "reason": "missing_youtube_auth_cookies"}

        previous_content = self._read_existing_cookie_file()
        netscape_text = format_netscape_cookies(cookies)
        atomic_write_netscape_file(self.config.cookie_path, netscape_text)

        reload_status = await self._notify_api_reload()
        if reload_status == "rejected":
            self._rollback_cookie_file(previous_content)
            self._last_refresh_mono = None
            self.last_error = "api_cookie_validation_failed"
            return {"refreshed": False, "reason": "api_cookie_validation_failed"}

        self.last_refresh_epoch = time.time()
        self._last_refresh_mono = time.monotonic()
        self.manual_login_required = False
        self._last_login_block_mono = None
        self.last_error = None

        logger.info("youtube_cookies_exported_from_chromium", cookie_count=len(cookies))
        return {
            "refreshed": True,
            "cookie_count": len(cookies),
            "last_refresh_epoch": self.last_refresh_epoch,
        }

    def _handle_login_failure(self, login_err: str, page_loc: str) -> Dict[str, Any]:
        """Record login error state and classify whether manual noVNC action is required."""
        logger.warning("chromium_login_stopped", reason=login_err, page=page_loc)
        if login_err in (
            "captcha_challenge",
            "google_browser_security_block",
            "post_login_verification_timeout",
            "totp_required_but_secret_not_configured",
        ):
            return self._mark_manual_login_needed(login_err)
        self.last_error = login_err
        return {"refreshed": False, "reason": login_err}

    async def _run_refresh_attempt(self, force_relogin: bool) -> Tuple[Dict[str, Any], bool]:
        """Execute one Chromium session refresh or forced re-login pass.

        Returns:
            Tuple of (result dict, whether Google login was performed in this pass).
        """
        session: Optional[CDPSession] = None
        did_login = False
        try:
            session = await self._session_factory()
            if force_relogin:
                await self._clear_youtube_cookies(session)
                need_login = True
            else:
                await session.navigate(YOUTUBE_HOME_URL, settle_seconds=4.0)
                await self._handle_youtube_consent_if_needed(session)
                need_login = not await self._is_youtube_logged_in(session)

            if need_login:
                did_login = True
                login_err = await self._perform_google_login(session)
                if login_err is not None:
                    page_loc = await self._get_safe_page_location(session)
                    await session.close()
                    return self._handle_login_failure(login_err, page_loc), did_login

            return await self._freeze_export_and_close(session), did_login
        finally:
            if session is not None:
                await session.close()

    async def refresh_once(self, force: bool = False) -> Dict[str, Any]:
        """Open Chromium, refresh YouTube session (or log in), export cookies, and close."""
        async with self._lock:
            if force and self._is_within_force_cooldown():
                return {
                    "refreshed": True,
                    "cached": True,
                    "last_refresh_epoch": self.last_refresh_epoch,
                }

            try:
                result, did_login = await self._run_refresh_attempt(force_relogin=False)
                if (
                    not result.get("refreshed")
                    and result.get("reason") == "api_cookie_validation_failed"
                    and not did_login
                ):
                    logger.warning("youtube_session_cookies_rejected_by_api_forcing_relogin")
                    result, _ = await self._run_refresh_attempt(force_relogin=True)
                return result
            except Exception as e:
                self.last_error = str(e)
                logger.error("chromium_cookie_refresh_error", error=str(e))
                return {"refreshed": False, "reason": f"error: {e}"}

    async def run_interactive_login(self, timeout_seconds: int = 600) -> Dict[str, Any]:
        """Open Chromium on noVNC display for one-time manual login, then auto-export."""
        async with self._lock:
            self.interactive_active = True
            session: Optional[CDPSession] = None
            try:
                session = await self._session_factory()
                await session.navigate(GOOGLE_YOUTUBE_LOGIN_URL, settle_seconds=1.5)
                logger.info(
                    "interactive_novnc_login_ready",
                    timeout_seconds=timeout_seconds,
                    novnc_url="http://127.0.0.1:6080/vnc.html?autoconnect=true",
                )

                deadline = time.monotonic() + float(timeout_seconds)
                while time.monotonic() < deadline:
                    await asyncio.sleep(3.0)
                    current_url = str(await session.evaluate("location.href") or "")
                    if "youtube.com" in current_url and await self._is_youtube_logged_in(session):
                        await asyncio.sleep(2.0)
                        return await self._freeze_export_and_close(session)

                self.last_error = "interactive_login_timeout"
                return {"refreshed": False, "reason": "interactive_login_timeout"}
            finally:
                self.interactive_active = False
                if session is not None:
                    await session.close()
