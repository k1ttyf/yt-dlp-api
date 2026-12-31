"""Minimal async Chrome DevTools Protocol driver for real headed Chromium."""

import asyncio
import contextlib
import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
import structlog
from websockets.asyncio.client import ClientConnection, connect

logger = structlog.get_logger(__name__)

_SINGLETON_LOCK_FILES = ("SingletonLock", "SingletonCookie", "SingletonSocket")


def cleanup_profile_locks(profile_dir: str) -> None:
    """Remove stale Chromium Singleton* lock files left by previous container runs."""
    os.makedirs(profile_dir, exist_ok=True)
    for filename in _SINGLETON_LOCK_FILES:
        target = os.path.join(profile_dir, filename)
        if os.path.lexists(target):
            with contextlib.suppress(OSError):
                os.unlink(target)


def build_chromium_args(
    chromium_bin: str,
    profile_dir: str,
    cdp_port: int,
    proxy_url: Optional[str] = None,
) -> List[str]:
    """Build Chromium launch arguments without headless or WebDriver flags."""
    args = [
        chromium_bin,
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={cdp_port}",
        "--remote-debugging-address=127.0.0.1",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-blink-features=AutomationControlled",
        "--disable-features=IsolateOrigins,site-per-process",
        "--no-first-run",
        "--no-default-browser-check",
        "--password-store=basic",
        "--lang=en-US",
        "--window-size=1280,800",
        "--window-position=0,0",
    ]
    if proxy_url and proxy_url.strip():
        args.append(f"--proxy-server={proxy_url.strip()}")
    args.append("about:blank")
    return args


async def _discover_page_ws_url(cdp_port: int, timeout: float = 15.0) -> str:
    """Poll the local CDP HTTP endpoint until a page target WebSocket URL appears."""
    deadline = time.monotonic() + timeout
    list_url = f"http://127.0.0.1:{cdp_port}/json/list"

    async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            with contextlib.suppress(httpx.HTTPError, ValueError):
                resp = await client.get(list_url)
                if resp.status_code == 200:
                    for item in resp.json():
                        ws_url = item.get("webSocketDebuggerUrl")
                        if item.get("type") == "page" and isinstance(ws_url, str) and ws_url:
                            return ws_url
            await asyncio.sleep(0.25)

    raise TimeoutError(f"Timed out waiting for Chromium CDP endpoint on port {cdp_port}")


class CDPSession:
    """Manages a single real Chromium process and its page CDP WebSocket connection."""

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        ws: ClientConnection,
    ) -> None:
        """Initialize session with running Chromium subprocess and active WebSocket."""
        self._process = process
        self._ws = ws
        self._msg_id = 0
        self._closed = False

    @classmethod
    async def launch(
        cls,
        chromium_bin: str = "/usr/bin/chromium",
        profile_dir: str = "/data/chrome-profile",
        cdp_port: int = 9222,
        proxy_url: Optional[str] = None,
    ) -> "CDPSession":
        """Launch headed Chromium on DISPLAY and attach via raw CDP WebSocket."""
        cleanup_profile_locks(profile_dir)
        args = build_chromium_args(chromium_bin, profile_dir, cdp_port, proxy_url)

        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            ws_url = await _discover_page_ws_url(cdp_port=cdp_port, timeout=15.0)
            ws = await connect(ws_url, max_size=16 * 1024 * 1024)
            session = cls(process=process, ws=ws)
            await session.call("Page.enable")
            return session
        except Exception:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            with contextlib.suppress(Exception):
                await process.wait()
            raise

    async def call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        """Send a CDP command and return its result payload."""
        self._msg_id += 1
        target_id = self._msg_id
        payload = json.dumps({"id": target_id, "method": method, "params": params or {}})
        await self._ws.send(payload)

        deadline = time.monotonic() + timeout
        while True:
            remaining = max(0.1, deadline - time.monotonic())
            raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
            data = json.loads(raw)
            if data.get("id") != target_id:
                continue
            if "error" in data:
                raise RuntimeError(f"CDP {method} failed: {data['error']}")
            result = data.get("result")
            return result if isinstance(result, dict) else {}

    async def evaluate(self, expression: str) -> Any:
        """Evaluate JavaScript without calling Runtime.enable."""
        res = await self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        inner = res.get("result")
        return inner.get("value") if isinstance(inner, dict) else None

    async def navigate(self, url: str, settle_seconds: float = 2.5) -> None:
        """Navigate current page to url and wait for document load plus settle delay."""
        await self.call("Page.navigate", {"url": url})
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.35)
            with contextlib.suppress(Exception):
                state = await self.evaluate("document.readyState")
                if state in ("complete", "interactive"):
                    break
        if settle_seconds > 0:
            await asyncio.sleep(settle_seconds)

    async def get_element_center(self, selector: str) -> Optional[Tuple[float, float]]:
        """Return viewport (x, y) center of the first visible element matching selector."""
        js_selector = json.dumps(selector)
        script = f"""
        (() => {{
            const nodes = document.querySelectorAll({js_selector});
            for (const el of nodes) {{
                const rect = el.getBoundingClientRect();
                const style = window.getComputedStyle(el);
                if (rect.width > 0 && rect.height > 0 &&
                    style.visibility !== 'hidden' && style.display !== 'none') {{
                    el.scrollIntoView({{block: 'center', inline: 'center'}});
                    const r2 = el.getBoundingClientRect();
                    return [r2.left + r2.width / 2, r2.top + r2.height / 2];
                }}
            }}
            return null;
        }})()
        """
        coords = await self.evaluate(script)
        if isinstance(coords, list) and len(coords) == 2:
            return float(coords[0]), float(coords[1])
        return None

    async def click_selector(self, selector: str) -> bool:
        """Dispatch trusted mouse move/press/release events on a visible CSS selector."""
        center = await self.get_element_center(selector)
        if center is None:
            return False
        x, y = center
        await self.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": x, "y": y},
        )
        await asyncio.sleep(0.06)
        await self.call(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
        )
        await asyncio.sleep(0.05)
        await self.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
        )
        return True

    async def focus_and_type(self, selector: str, text: str) -> bool:
        """Click an input element, clear existing text, and type at human-like speed."""
        if not await self.click_selector(selector):
            return False
        await asyncio.sleep(0.15)
        js_selector = json.dumps(selector)
        await self.evaluate(f"""
            (() => {{
                const nodes = document.querySelectorAll({js_selector});
                for (const el of nodes) {{
                    if (el.offsetWidth > 0 && el.offsetHeight > 0) {{
                        el.focus();
                        if (typeof el.select === 'function') el.select();
                        break;
                    }}
                }}
            }})()
            """)
        await self.call(
            "Input.dispatchKeyEvent",
            {
                "type": "keyDown",
                "key": "Backspace",
                "code": "Backspace",
                "windowsVirtualKeyCode": 8,
            },
        )
        await self.call(
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8},
        )
        for ch in text:
            await self.call("Input.insertText", {"text": ch})
            await asyncio.sleep(0.045)
        return True

    async def press_enter(self) -> None:
        """Dispatch a trusted Enter keypress."""
        for event_type in ("keyDown", "keyUp"):
            await self.call(
                "Input.dispatchKeyEvent",
                {
                    "type": event_type,
                    "key": "Enter",
                    "code": "Enter",
                    "windowsVirtualKeyCode": 13,
                    "nativeVirtualKeyCode": 13,
                },
            )
            await asyncio.sleep(0.04)

    async def get_all_cookies(self) -> List[Dict[str, Any]]:
        """Return all browser cookies across domains via Storage.getCookies."""
        res = await self.call("Storage.getCookies")
        cookies = res.get("cookies")
        return [c for c in cookies if isinstance(c, dict)] if isinstance(cookies, list) else []

    async def delete_cookies_for_domains(self, domain_suffixes: Tuple[str, ...]) -> int:
        """Delete browser cookies matching any given domain suffix via Network.deleteCookies."""
        cookies = await self.get_all_cookies()
        removed = 0
        for cookie in cookies:
            if await self._delete_cookie_if_matching(cookie, domain_suffixes):
                removed += 1
        return removed

    async def _delete_cookie_if_matching(
        self,
        cookie: Dict[str, Any],
        domain_suffixes: Tuple[str, ...],
    ) -> bool:
        """Delete a single CDP cookie entry if its domain matches domain_suffixes."""
        raw_domain = str(cookie.get("domain", ""))
        name = str(cookie.get("name", ""))
        if not name or not raw_domain:
            return False
        norm = raw_domain.lstrip(".").lower()
        if not any(norm == s or norm.endswith(f".{s}") for s in domain_suffixes):
            return False
        params: Dict[str, Any] = {"name": name, "domain": raw_domain}
        path = cookie.get("path")
        if isinstance(path, str) and path:
            params["path"] = path
        await self.call("Network.deleteCookies", params)
        return True

    async def close(self) -> None:
        """Gracefully close Chromium so SQLite cookie storage flushes cleanly to disk."""
        if self._closed:
            return
        self._closed = True

        with contextlib.suppress(Exception):
            await self.call("Browser.close", timeout=3.0)
        with contextlib.suppress(Exception):
            await self._ws.close()

        try:
            await asyncio.wait_for(self._process.wait(), timeout=8.0)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self._process.kill()
                with contextlib.suppress(Exception):
                    await self._process.wait()
