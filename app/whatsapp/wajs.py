"""One persistent Chromium, one WhatsApp Web page, wa-js injected locally.

The script is vendored. Sends are successful only when wa-js returns a message id.
"""

from __future__ import annotations

import asyncio
import base64
import shutil
import time
from pathlib import Path
from urllib.parse import urlparse

from app.domain import chromium_args, parse_proxy, parse_whatsapp_input

# WhatsApp Web refuses the HeadlessChrome token and never draws a QR.
# The version token is only a label; the binary is still Playwright's Chromium.
WHATSAPP_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.8154.6 Safari/537.36"
)

WA_HOST_SUFFIXES = (
    "whatsapp.com",
    "whatsapp.net",
    "wa.me",
    "facebook.com",
    "facebook.net",
    "fbcdn.net",
    "fbsbx.com",
)


# Chromium caches that are safe to drop: they are rebuilt on the next load.
# Login/session data (IndexedDB, Local Storage, Cookies, Session Storage,
# Preferences, Web Storage, Service Worker registrations/Database, ...) is never touched.
SAFE_PROFILE_CACHE_DIRS = (
    "Default/Cache",
    "Default/Code Cache",
    "Default/GPUCache",
    "Default/Service Worker/CacheStorage",
    "Default/Service Worker/ScriptCache",
    "Default/GrShaderCache",
    "Default/ShaderCache",
    "Default/DawnCache",
    "Default/DawnGraphiteCache",
    "Default/DawnWebGPUCache",
    "GrShaderCache",
    "ShaderCache",
    "GraphiteDawnCache",
)


def prune_profile_caches(profile_dir: Path) -> int:
    """Delete only rebuildable Chromium caches inside the profile. Returns bytes freed.

    Must only run while the browser is not using the profile.
    """
    profile_dir = Path(profile_dir)
    if not profile_dir.is_dir():
        return 0
    base = profile_dir.resolve()
    freed = 0
    for rel in SAFE_PROFILE_CACHE_DIRS:
        target = profile_dir / rel
        if target.is_symlink() or not target.is_dir():
            continue
        try:
            resolved = target.resolve()
            resolved.relative_to(base)
        except (OSError, ValueError):
            continue
        size = 0
        for item in resolved.rglob("*"):
            try:
                if item.is_file() and not item.is_symlink():
                    size += item.stat().st_size
            except OSError:
                continue
        shutil.rmtree(resolved, ignore_errors=True)
        if not resolved.exists():
            freed += size
    return freed


def _host_allowed(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    return any(host == suffix or host.endswith("." + suffix) for suffix in WA_HOST_SUFFIXES)


class WaJsAdapter:
    name = "wajs"

    def __init__(
        self,
        profile_dir: Path,
        wajs_path: Path,
        bridge_path: Path,
        *,
        headless: bool = True,
        no_sandbox: bool = False,
        proxy_url: str = "",
    ) -> None:
        self.profile_dir = profile_dir
        self.wajs_path = wajs_path
        self.bridge_path = bridge_path
        self.headless = headless
        self.no_sandbox = no_sandbox
        self.proxy_url = proxy_url
        self.state = "stopped"
        self.detail = ""
        self.qr_png: bytes | None = None
        self._started = 0.0
        self._playwright = None
        self._context = None
        self._page = None
        self._lock = asyncio.Lock()

    def profile_likely(self) -> bool:
        return (self.profile_dir / "Local State").exists() or (self.profile_dir / "Default").exists()

    def uptime(self) -> float:
        if not self._started:
            return 0
        return time.time() - self._started

    async def start(self) -> None:
        async with self._lock:
            await self._start_unlocked()

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_unlocked()

    async def restart(self) -> None:
        async with self._lock:
            await self._stop_unlocked()
            await self._start_unlocked()

    async def _start_unlocked(self) -> None:
        if self._context is not None:
            return
        self.state = "starting"
        self.detail = ""
        self.qr_png = None
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            self.state = "error"
            self.detail = f"playwright_missing: {exc}"
            return
        if not self.wajs_path.is_file():
            self.state = "error"
            self.detail = "wa-js bundle is missing from third_party/wppconnect-wa.js"
            return
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            # the browser is not running here (no context), so the caches are free to drop
            prune_profile_caches(self.profile_dir)
        except Exception:
            pass
        args = list(chromium_args())
        if self.no_sandbox:
            args.append("--no-sandbox")
        proxy = None
        if self.proxy_url:
            parsed = parse_proxy(self.proxy_url)
            proxy = {"server": parsed["server"]}
            if parsed.get("username"):
                proxy["username"] = parsed["username"]
                proxy["password"] = parsed.get("password") or ""
        self._playwright = await async_playwright().start()
        try:
            self._context = await self._playwright.chromium.launch_persistent_context(
                str(self.profile_dir),
                headless=self.headless,
                args=args + ["--disable-blink-features=AutomationControlled"],
                proxy=proxy,
                viewport={"width": 1100, "height": 800},
                locale="en-US",
                user_agent=WHATSAPP_USER_AGENT,
                bypass_csp=True,
                accept_downloads=False,
                service_workers="block",
            )
            await self._context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
        except Exception as exc:
            self.state = "error"
            self.detail = f"browser_launch_failed: {exc}"
            await self._stop_unlocked()
            return
        pages = self._context.pages
        self._page = pages[0] if pages else await self._context.new_page()
        for extra in list(self._context.pages)[1:]:
            await extra.close()
        self._page.set_default_timeout(45_000)
        await self._page.route("**/*", self._route)
        self._context.on("page", lambda page: asyncio.create_task(self._close_extra(page)))
        try:
            await self._page.goto("https://web.whatsapp.com/", wait_until="domcontentloaded", timeout=60_000)
        except Exception as exc:
            self.state = "error"
            self.detail = f"whatsapp_web_load_failed: {exc}"
            return
        await self._inject()
        self._started = time.time()
        deadline = time.monotonic() + 120
        while True:
            await self._refresh_state()
            if self.state in {"qr", "connected"} or time.monotonic() >= deadline:
                break
            await asyncio.sleep(1)
        if self.state not in {"qr", "connected"} and self._page is not None and not self.detail.startswith("wa-js"):
            try:
                title = await self._page.title()
                url = self._page.url
                shot = self.profile_dir.parent / "wa-debug.png"
                await self._page.screenshot(path=str(shot), type="png")
                self.detail = f"qr_not_found title={title!r} url={url}"
            except Exception as exc:
                self.detail = f"qr_not_found: {exc}"

    async def _close_extra(self, page) -> None:
        if self._page is not None and page != self._page:
            try:
                await page.close()
            except Exception:
                return

    async def _route(self, route) -> None:
        url = route.request.url
        if url.startswith("blob:") or url.startswith("data:"):
            await route.continue_()
            return
        if _host_allowed(url):
            await route.continue_()
            return
        await route.abort()

    async def _inject(self) -> None:
        if self._page is None:
            return
        await self._page.add_script_tag(path=str(self.wajs_path))
        await self._page.add_script_tag(path=str(self.bridge_path))

    async def _stop_unlocked(self) -> None:
        context, playwright = self._context, self._playwright
        self._context = None
        self._page = None
        self._playwright = None
        self._started = 0
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                pass
        if self.state != "error":
            self.state = "stopped"

    async def refresh(self) -> None:
        async with self._lock:
            await self._refresh_state()

    async def _refresh_state(self) -> None:
        if self._page is None:
            return
        auth = await self._call_unlocked("auth", {})
        if auth.get("authenticated"):
            self.qr_png = None
            # Logged in is not enough: sends need wa-js itself to be ready.
            install_res = await self._call_unlocked("installEvents", {})
            if install_res.get("ok"):
                self.state = "connected"
                self.detail = ""
            else:
                self.state = "disconnected"
                self.detail = str(install_res.get("error") or "wa-js not ready")
            return
        qr = await self._call_unlocked("qr", {})
        data_url = qr.get("dataUrl")
        png = _decode_data_url(data_url) if data_url else None
        if png is None:
            try:
                canvas = self._page.locator("canvas").first
                if await canvas.count():
                    png = await canvas.screenshot(type="png")
            except Exception:
                png = None
        if png and len(png) > 800:
            self.qr_png = png
            self.state = "qr"
            self.detail = ""
            return
        self.state = "disconnected"
        if not self.detail:
            self.detail = auth.get("error") or ""

    async def resolve_channel(self, ref: str) -> dict:
        try:
            parsed = parse_whatsapp_input(ref)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        async with self._lock:
            if self.state != "connected" or self._page is None:
                return {"ok": False, "error": "واتساپ متصل نیست"}
            payload = {"jid": parsed.value if parsed.kind == "jid" else "", "invite": parsed.value if parsed.kind == "invite" else ""}
            result = await self._call_unlocked("resolve", payload)
        if result.get("ok") and result.get("jid"):
            return result
        if parsed.kind == "jid":
            return {"ok": True, "jid": parsed.value, "title": result.get("title")}
        return {
            "ok": False,
            "error": result.get("error")
            or "کانال واتساپ در حساب متصل پیدا نشد. ابتدا کانال را در واتساپ باز کنید یا از کشف کانال‌ها استفاده کنید.",
        }

    async def list_channels(self) -> dict:
        async with self._lock:
            if self.state != "connected":
                await self._refresh_state()
            if self.state != "connected":
                return {"ok": False, "error": "whatsapp_not_connected"}
            return await self._call_unlocked("list", {})

    async def recent(self, jid: str, count: int = 40) -> dict:
        async with self._lock:
            return await self._recent_unlocked(jid, count)

    async def _recent_unlocked(self, jid: str, count: int) -> dict:
        if self._page is None:
            return {"ok": False, "error": "whatsapp_not_connected"}
        collected: list[dict] = []
        anchor = None
        pages = 0
        while len(collected) < count and pages < 8:
            result = await self._call_unlocked(
                "history",
                {"jid": jid, "count": min(50, count), "anchor": anchor, "direction": "before"},
            )
            if not result.get("ok"):
                if collected:
                    return {"ok": True, "messages": collected, "warning": result.get("error")}
                return result
            batch = result.get("messages") or []
            if not batch:
                break
            collected.extend(batch)
            oldest = min(batch, key=lambda item: float(item.get("timestamp") or 0))
            if oldest.get("id") == anchor:
                break
            anchor = oldest.get("id")
            pages += 1
            if len(batch) < 10:
                break
        return {"ok": True, "messages": collected}

    async def latest(self, jid: str) -> dict:
        result = await self.recent(jid, 5)
        if not result.get("ok"):
            return result
        messages = result.get("messages") or []
        if not messages:
            return {"ok": True, "message": None}
        newest = max(messages, key=lambda item: float(item.get("timestamp") or 0))
        return {"ok": True, "message": newest}

    async def drain(self) -> dict:
        async with self._lock:
            if self._page is None:
                return {"ok": True, "messages": []}
            return await self._call_unlocked("drain", {})

    async def download(self, message_id: str, dest: Path) -> None:
        async with self._lock:
            result = await self._call_unlocked("download", {"id": message_id})
        if not result.get("ok"):
            raise RuntimeError(result.get("error") or "download_failed")
        raw = _decode_data_url(result.get("dataUrl") or "")
        if not raw:
            raise RuntimeError("empty_media")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)

    async def send_text(self, jid: str, text: str) -> dict:
        async with self._lock:
            if self.state != "connected":
                return {"ok": False, "error": "whatsapp_not_connected"}
            return await self._call_unlocked("sendText", {"jid": jid, "text": text})

    async def send_file(self, jid: str, payload: dict) -> dict:
        # WhatsApp Web cannot fetch http://127.0.0.1 (mixed content / CORS).
        # Always hand the file to the page as base64 when a local path exists.
        data_b64 = payload.get("data_base64")
        path = payload.get("path")
        if not data_b64 and path:
            file_path = Path(path)
            if file_path.is_file():
                data_b64 = base64.b64encode(file_path.read_bytes()).decode("ascii")
        if not data_b64 and not payload.get("url"):
            return {"ok": False, "error": "media_missing"}
        async with self._lock:
            if self.state != "connected":
                return {"ok": False, "error": "whatsapp_not_connected"}
            body = {
                "jid": jid,
                "dataBase64": data_b64,
                "filename": payload.get("filename"),
                "mime": payload.get("mime"),
                "caption": payload.get("caption") or "",
                "waType": payload.get("wa_type") or "image",
            }
            if not data_b64:
                body["url"] = payload.get("url")
            return await self._call_unlocked("sendFile", body, timeout=180)

    async def _call_unlocked(self, method: str, payload: dict, timeout: float = 50) -> dict:
        if self._page is None:
            return {"ok": False, "error": "browser_not_running"}
        try:
            result = await asyncio.wait_for(
                self._page.evaluate(
                    """async ({method, payload}) => {
                        if (!window.__copier) return {ok: false, error: 'bridge_missing'};
                        return await window.__copier.call(method, payload);
                    }""",
                    {"method": method, "payload": payload},
                ),
                timeout=timeout,
            )
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if not isinstance(result, dict):
            return {"ok": False, "error": "bridge_bad_result"}
        return result

    async def snapshot(self) -> dict:
        return {"state": self.state, "detail": self.detail, "backend": self.name, "uptime": self.uptime()}


def _decode_data_url(value: str) -> bytes | None:
    if not value or not isinstance(value, str):
        return None
    if value.startswith("data:"):
        try:
            value = value.split(",", 1)[1]
        except IndexError:
            return None
    try:
        return base64.b64decode(value, validate=False)
    except Exception:
        return None
