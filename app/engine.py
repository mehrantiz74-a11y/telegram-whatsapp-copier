"""Background workers: live ingest, backfill, one rate-limited sender, browser recycle.

Delivery is at-least-once. A crash after WhatsApp accepts a post but before the
commit can send a duplicate later. A missing confirmation is an error, not a success.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import time
from pathlib import Path

from app.config import effective_settings
from app.db import Repository
from app.domain import (
    PRIORITY_BACKFILL,
    PRIORITY_LIVE,
    SUPPORTED_KINDS,
    WA_FILE_TYPES,
    NormalizedPost,
    Part,
    backfill_note,
    clean_copied_text,
    is_new_telegram,
    is_new_whatsapp,
    safe_filename,
    sort_oldest,
    source_usernames_for_cleanup,
)
from app.media_server import MediaServer, MediaStore
from app.rss import rss_report
from app.telegram_link import (
    ProtectedContent,
    RetryLater,
    TelegramCallAborted,
    TelegramLink,
    TelegramOffline,
    TelegramTimeout,
    is_auth_lost,
    is_network_error,
    media_timeout,
)
from app.whatsapp.sidecar import SidecarWhatsApp
from app.whatsapp.wajs import WaJsAdapter

log = logging.getLogger("copier.engine")

# -- stall protection ----------------------------------------------------------
GUARD_INTERVAL = 30.0  # the guardian checks everything this often
ORPHAN_SENDING_SECONDS = 60.0  # a "sending" job the sender is not working on is put back
WA_LIVE_CHECK_SECONDS = 60.0  # re-check the WhatsApp page before a send when older than this
WA_DOWN_BANNER_SECONDS = 300.0
SEND_STALL_SECONDS = 600.0  # ready backlog but nothing finished for this long = stalled sender
POLL_STALL_MIN_SECONDS = 300.0  # no successful Telegram poll for this long = stalled poller
SELF_RESTART_MIN_GAP = 1800.0  # never self-restart more often than this
WA_BROKEN_RESTART_SECONDS = 600.0  # a disconnected (not QR) WhatsApp page this long gets a fresh browser
WA_RESTART_MIN_GAP = 900.0
WA_TEXT_TIMEOUT = 120.0
MEDIA_ORPHAN_SECONDS = 7200.0  # temp media left this long (crash, kill) is swept away
WA_NOT_READY_ERRORS = {
    "whatsapp_not_connected",
    "browser_not_running",
    "bridge_missing",
    "wa-js ready timeout",
    "wa-js is not loaded",
}
# errors that mean the page is logged in but wa-js itself is broken: a fresh browser fixes it
WAJS_BROKEN_ERRORS = ("wa-js ready timeout", "wa-js is not loaded", "bridge_missing")
WAJS_BROKEN_RESTART_STREAK = 3  # this many in a row restart the browser without waiting 10 minutes


def is_wa_not_ready(error: str) -> bool:
    """WhatsApp (not the job) is the problem: defer without using a retry."""
    error = str(error or "").strip()
    if not error:
        return False
    if error in WA_NOT_READY_ERRORS:
        return True
    return any(marker in error for marker in WAJS_BROKEN_ERRORS)


def is_wajs_broken(error: str) -> bool:
    error = str(error or "")
    return any(marker in error for marker in WAJS_BROKEN_ERRORS)


def wa_file_timeout(size: int | None) -> float:
    """Deadline for one WhatsApp file send, sized by the file."""
    size = int(size) if size else 0
    return min(900.0, 240.0 + size / (64 * 1024))

WA_KIND = {
    "chat": "text",
    "image": "image",
    "video": "video",
    "audio": "audio",
    "ptt": "voice",
    "sticker": "sticker",
    "gif": "gif",
    "document": "document",
    "vcard": "contact",
    "location": "location",
    "poll_creation": "poll",
}


class Engine:
    def __init__(self, repo: Repository, data_dir: Path, root: Path, *, headless: bool, no_sandbox: bool) -> None:
        self.repo = repo
        self.data_dir = data_dir
        self.root = root
        self.headless = headless
        self.no_sandbox = no_sandbox
        self.tg = TelegramLink(data_dir / "telegram.session")
        self.tg.on_post = self._on_live_post
        self.wa = None
        self.media = MediaStore(data_dir / "media")
        self.media_server = MediaServer(self.media)
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._buffer: list[NormalizedPost] = []
        self._next_send_at = 0.0
        self._download = asyncio.Semaphore(1)
        self._backfill_active: int | None = None
        self.started_at = time.time()
        # stall protection state
        self._factories = {
            "sender": self._sender,
            "poller": self._poller,
            "backfill": self._backfill,
            "maintainer": self._maintainer,
            "telegram-supervisor": self._telegram_supervisor,
        }
        self._named: dict[str, asyncio.Task] = {}
        self._current_job: dict | None = None
        self._last_progress = time.time()
        self._wa_checked_at = 0.0
        self._wa_down_since: float | None = None
        self._wa_restarted_at = 0.0
        self._wajs_broken_streak = 0
        self._sender_cancel_reason = ""
        self._poll_recovery_at: float | None = None
        self._send_recovery_at: float | None = None
        self._exit = os._exit
        self._exit_task: asyncio.Task | None = None
        self.self_restart_marker = data_dir / "self-restart.json"

    def settings(self) -> dict:
        return effective_settings(self.repo.all_settings())

    def limit_bytes(self) -> int:
        return int(float(self.settings()["media_size_limit_mb"]) * 1024 * 1024)

    async def start(self) -> None:
        self.media_server.start()
        swept = self.sweep_media(0)  # nothing is being sent yet: every temp file is an orphan
        if swept:
            self.repo.health("info", "media", f"{swept} فایل/پوشه موقت رسانه پاک شد")
        recovered = self.repo.reset_sending()
        if recovered:
            self.repo.health("warning", "queue", f"{recovered} ارسال ناتمام بعد از ری‌استارت به صف برگشت")
        await self.reload_telegram()
        for name in self._factories:
            self._spawn(name)
        self._tasks.append(asyncio.create_task(self._boot_whatsapp(), name="wa-boot"))
        self._tasks.append(asyncio.create_task(self._guardian(), name="guardian"))
        self.repo.health("info", "engine", "موتور کپی شروع شد")

    def _spawn(self, name: str) -> asyncio.Task:
        task = asyncio.create_task(self._factories[name](), name=name)
        old = self._named.get(name)
        if old is not None and old in self._tasks:
            self._tasks.remove(old)
        self._named[name] = task
        self._tasks.append(task)
        return task

    async def _restart_task(self, name: str, reason: str = "") -> None:
        """Cancel one worker (bounded wait) and start a fresh one."""
        old = self._named.get(name)
        if old is not None and not old.done():
            if name == "sender":
                self._sender_cancel_reason = reason or "restart"
            old.cancel()
            await asyncio.wait({old}, timeout=15)
        self._spawn(name)

    async def _boot_whatsapp(self) -> None:
        try:
            await self._ensure_whatsapp(auto=True)
        except Exception as exc:
            self.repo.health("error", "whatsapp", f"شروع مرورگر ناموفق: {exc}")

    async def stop(self) -> None:
        self._stop.set()
        current = asyncio.current_task()
        tasks = [task for task in self._tasks if task is not current]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=30)
        if self.wa is not None:
            await self.wa.stop()
        await self.tg.close()
        self.media_server.stop()
        self.repo.health("info", "engine", "موتور کپی متوقف شد")

    async def reload_telegram(self) -> None:
        stored = self.repo.all_settings()
        settings = effective_settings(stored)
        api_id = stored.get("telegram_api_id")
        api_hash = stored.get("telegram_api_hash")
        try:
            api_id_int = int(api_id) if api_id else None
        except ValueError:
            api_id_int = None
        await self.tg.open(
            api_id_int,
            api_hash,
            use_ipv6=bool(settings.get("telegram_use_ipv6")),
            proxy_url=str(settings.get("telegram_proxy") or ""),
        )
        self.repo.health("info", "telegram", f"وضعیت تلگرام: {self.tg.state}")

    async def _ensure_whatsapp(self, auto: bool) -> None:
        settings = self.settings()
        backend = str(settings.get("whatsapp_backend") or "wajs")
        if self.wa is not None and getattr(self.wa, "name", "") != backend:
            await self.wa.stop()
            self.wa = None
        if self.wa is None:
            if backend == "sidecar":
                self.wa = SidecarWhatsApp(str(settings.get("sidecar_url") or "http://127.0.0.1:3100"))
            else:
                self.wa = WaJsAdapter(
                    self.data_dir / "wa-profile",
                    self.root / "third_party" / "wppconnect-wa.js",
                    self.root / "app" / "whatsapp" / "bridge.js",
                    headless=self.headless,
                    no_sandbox=self.no_sandbox,
                    proxy_url=str(settings.get("whatsapp_proxy") or ""),
                )
        if auto and backend == "wajs" and not self.wa.profile_likely():
            self.wa.state = "stopped"
            self.repo.health("info", "whatsapp", "مرورگر منتظر دکمه اتصال و QR است")
            return
        await self.wa.start()
        self.repo.health("info", "whatsapp", f"وضعیت واتساپ: {self.wa.state} {self.wa.detail}".strip())

    async def whatsapp_start(self) -> None:
        if self.wa is not None:
            await self.wa.stop()
            self.wa = None
        await self._ensure_whatsapp(auto=False)

    async def whatsapp_restart(self) -> None:
        if self.wa is None:
            await self.whatsapp_start()
            return
        await self.wa.restart()

    async def discover(self) -> dict:
        added = 0
        errors = []
        if self.tg.state == "connected":
            try:
                for item in await self.tg.list_channels():
                    self.repo.upsert_channel(item)
                    added += 1
            except Exception as exc:
                errors.append(f"telegram: {exc}")
                self.repo.health("error", "discover", f"تلگرام: {exc}")
        else:
            errors.append("تلگرام متصل نیست")
        if self.wa is not None and self.wa.state == "connected":
            try:
                result = await self.wa.list_channels()
                if not result.get("ok"):
                    errors.append(result.get("error") or "whatsapp list failed")
                    self.repo.health("error", "discover", str(result.get("error")))
                else:
                    for item in result.get("channels") or []:
                        membership = str(item.get("membership") or "unknown")
                        role = "unknown"
                        lowered = membership.lower()
                        if "owner" in lowered or "admin" in lowered:
                            role = "destination"
                        elif "subscriber" in lowered or "guest" in lowered:
                            role = "source"
                        self.repo.upsert_channel(
                            {
                                "platform": "whatsapp",
                                "external_id": item.get("id"),
                                "title": item.get("title"),
                                "username": item.get("username"),
                                "role": role,
                                "membership": membership,
                                "can_read": True,
                                "can_post": bool(item.get("canPost")),
                            }
                        )
                        added += 1
            except Exception as exc:
                errors.append(f"whatsapp: {exc}")
                self.repo.health("error", "discover", f"واتساپ: {exc}")
        else:
            errors.append("واتساپ متصل نیست")
        return {"added": added, "errors": errors}

    async def _on_live_post(self, post: NormalizedPost) -> None:
        self._accept_live(post)

    def _accept_live(self, post: NormalizedPost) -> None:
        channel = self.repo.get_channel_by_external(post.platform, post.channel_external_id)
        if channel is None or not channel.get("cursor_ready"):
            self._buffer.append(post)
            if len(self._buffer) > 500:
                self._buffer = self._buffer[-500:]
            return
        if not _is_new(post, channel):
            return
        self.repo.ingest(post, priority=PRIORITY_LIVE, limit_bytes=self.limit_bytes(), origin="live")

    def _flush(self, platform: str, external_id: str) -> None:
        channel = self.repo.get_channel_by_external(platform, external_id)
        if channel is None or not channel.get("cursor_ready"):
            return
        kept = []
        for post in self._buffer:
            if post.platform == platform and post.channel_external_id == external_id:
                channel = self.repo.get_channel_by_external(platform, external_id)
                if channel and _is_new(post, channel):
                    self.repo.ingest(post, priority=PRIORITY_LIVE, limit_bytes=self.limit_bytes(), origin="live")
            else:
                kept.append(post)
        self._buffer = kept

    async def _poller(self) -> None:
        while not self._stop.is_set():
            interval = int(self.settings()["poll_interval_seconds"])
            try:
                await self._sync_sources()
            except asyncio.CancelledError:
                if self._stop.is_set() or _being_cancelled():
                    raise
                # A cancelled Telethon request must never end the poller (it used to, silently).
                self.repo.health("warning", "poll", "یک دور پایش ناگهان لغو شد؛ پایش ادامه دارد")
            except Exception as exc:
                self.repo.health("error", "poll", f"{type(exc).__name__}: {exc}")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def _telegram_supervisor(self) -> None:
        def needs_poll() -> bool:
            return any(c["platform"] == "telegram" for c in self.repo.source_channels_for_routes())

        def stale_after() -> float:
            return max(180.0, 6.0 * float(self.settings()["poll_interval_seconds"]))

        await self.tg.supervise(
            self._stop,
            needs_poll=needs_poll,
            report=lambda level, message: self.repo.health(level, "telegram", message),
            stale_after=stale_after,
        )

    async def _sync_sources(self) -> None:
        for channel in self.repo.source_channels_for_routes():
            try:
                await self._sync_channel(channel)
                if channel["platform"] == "telegram" and self.tg.state == "connected":
                    self.tg.mark_poll_ok()
            except TelegramOffline:
                continue  # the panel banner and the supervisor already report this
            except RetryLater as exc:
                if channel["platform"] == "telegram":
                    self.tg.mark_poll_ok()  # Telegram answered (flood wait); the link is alive
                self.repo.health("warning", channel["platform"], str(exc))
            except Exception as exc:
                if channel["platform"] == "telegram":
                    if is_auth_lost(exc):
                        self.tg.note_auth_lost(exc, lambda level, message: self.repo.health(level, "telegram", message))
                        continue
                    if not is_network_error(exc):
                        self.tg.mark_poll_ok()  # an RPC error is still an answer
                self.repo.health("error", channel["platform"], f"{channel['external_id']}: {exc}")

    async def _resolved_telegram_id(self, channel: dict) -> str:
        info = await self.tg.resolve_entity(channel["external_id"])
        peer_id = str(info["peer_id"])
        if peer_id != channel["external_id"] or info.get("username") or info.get("title"):
            self.repo.remember_channel_external_id(
                channel["id"],
                peer_id,
                username=info.get("username"),
                title=info.get("title") or None,
            )
            channel["external_id"] = peer_id
            if info.get("username"):
                channel["username"] = info["username"]
            if info.get("title"):
                channel["title"] = info["title"]
        return peer_id

    async def _resolved_whatsapp_jid(self, channel: dict) -> str:
        if self.wa is None or self.wa.state != "connected":
            raise RuntimeError("واتساپ متصل نیست")
        result = await self.wa.resolve_channel(channel["external_id"])
        if not result.get("ok") or not result.get("jid"):
            raise RuntimeError(result.get("error") or "کانال واتساپ در حساب متصل پیدا نشد. ابتدا کانال را در واتساپ باز کنید یا از کشف کانال‌ها استفاده کنید.")
        jid = str(result["jid"])
        if jid != channel["external_id"] or result.get("title"):
            self.repo.remember_channel_external_id(
                channel["id"],
                jid,
                username=result.get("invite") or result.get("username"),
                title=result.get("title") or None,
            )
            channel["external_id"] = jid
            if result.get("title"):
                channel["title"] = result["title"]
        return jid

    async def _sync_channel(self, channel: dict) -> None:
        platform = channel["platform"]
        external_id = channel["external_id"]
        if platform == "telegram":
            if self.tg.state != "connected":
                return
            external_id = await self._resolved_telegram_id(channel)
            if not channel["cursor_ready"]:
                latest = await self.tg.latest(external_id)
                if latest is None:
                    self.repo.set_cursor_if_empty(channel["id"], "0", 0)
                else:
                    self.repo.set_cursor_if_empty(channel["id"], latest["message_id"], latest["timestamp"])
                self._flush(platform, external_id)
                return
            posts = await self.tg.catchup(external_id, int(channel["last_seen_id"] or 0))
            for post in posts:
                self._accept_live(post)
            return
        if self.wa is None or self.wa.state != "connected":
            return
        external_id = await self._resolved_whatsapp_jid(channel)
        drained = await self.wa.drain()
        if not drained.get("ok") and drained.get("error"):
            self.repo.health("warning", "whatsapp", f"صف رویداد: {drained.get('error')}")
        for item in drained.get("messages") or []:
            post = whatsapp_post(item)
            if post and post.channel_external_id == external_id:
                self._accept_live(post)
        if not channel["cursor_ready"]:
            latest = await self.wa.latest(external_id)
            if not latest.get("ok"):
                raise RuntimeError(latest.get("error") or "whatsapp history failed")
            message = latest.get("message")
            if message is None:
                self.repo.set_cursor_if_empty(channel["id"], "", 0)
            else:
                self.repo.set_cursor_if_empty(channel["id"], str(message.get("id") or ""), float(message.get("timestamp") or 0))
            self._flush(platform, external_id)
            return
        recent = await self.wa.recent(external_id, 40)
        if not recent.get("ok"):
            raise RuntimeError(recent.get("error") or "whatsapp history failed")
        if recent.get("warning"):
            self.repo.health("warning", "whatsapp", f"{external_id}: {recent['warning']}")
        posts = [whatsapp_post(item) for item in recent.get("messages") or []]
        posts = [post for post in posts if post is not None]
        for post in sort_oldest(posts):
            if post.channel_external_id != external_id:
                post = NormalizedPost(
                    platform="whatsapp",
                    channel_external_id=external_id,
                    message_id=post.message_id,
                    timestamp=post.timestamp,
                    parts=post.parts,
                    protected=post.protected,
                    group_id=post.group_id,
                )
            self._accept_live(post)

    async def _backfill(self) -> None:
        while not self._stop.is_set():
            route = self.repo.next_backfill_route()
            if route is None or self._backfill_active == route["id"]:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=2)
                except asyncio.TimeoutError:
                    continue
                continue
            self._backfill_active = route["id"]
            try:
                await self._run_backfill(route)
            except Exception as exc:
                self.repo.finish_backfill(route["id"], "error", None, f"{type(exc).__name__}: {exc}")
                self.repo.health("error", "backfill", f"مسیر {route['id']}: {exc}")
            finally:
                self._backfill_active = None

    async def _run_backfill(self, route: dict) -> None:
        source = self.repo.get_channel(route["source_channel_id"])
        if source is None:
            self.repo.finish_backfill(route["id"], "error", 0, "کانال مبدأ حذف شده است")
            return
        ready = (source["platform"] == "telegram" and self.tg.state == "connected") or (
            source["platform"] == "whatsapp" and self.wa is not None and self.wa.state == "connected"
        )
        if not ready:
            await asyncio.sleep(2)
            return
        self.repo.mark_backfill_running(route["id"])
        requested = int(route["backfill_count"])
        if source["platform"] == "telegram":
            await self._resolved_telegram_id(source)
            posts, reason = await self.tg.fetch_recent(source["external_id"], requested)
        else:
            await self._resolved_whatsapp_jid(source)
            result = await self.wa.recent(source["external_id"], requested)
            if not result.get("ok"):
                self.repo.finish_backfill(route["id"], "error", 0, str(result.get("error")))
                return
            posts = []
            for item in result.get("messages") or []:
                post = whatsapp_post(item)
                if post:
                    post.channel_external_id = source["external_id"]
                    posts.append(post)
            posts = sort_oldest(posts)[-requested:]
            reason = "history_window" if len(posts) < requested else None
        for post in sort_oldest(posts):
            self.repo.ingest(post, priority=PRIORITY_BACKFILL, limit_bytes=self.limit_bytes(), origin="backfill")
        fetched = len(posts)
        note = backfill_note(fetched, requested, source["platform"])
        if reason == "short_channel" and note is None and fetched < requested:
            note = backfill_note(fetched, requested, "telegram")
        status = "partial" if fetched < requested else "done"
        self.repo.finish_backfill(route["id"], status, fetched, note)
        self.repo.health("info", "backfill", f"مسیر {route['id']}: {fetched} از {requested}")

    async def _pause(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _sender(self) -> None:
        while not self._stop.is_set():
            try:
                await self._sender_step()
            except asyncio.CancelledError:
                if self._stop.is_set() or _being_cancelled():
                    raise
                self.repo.health("warning", "sender", "یک ارسال ناگهان لغو شد؛ ارسال ادامه دارد")
                await asyncio.sleep(1)
            except Exception as exc:
                self.repo.health("error", "sender", f"{type(exc).__name__}: {exc}")
                await asyncio.sleep(2)

    async def _sender_step(self) -> None:
        wa = self.wa
        if wa is None or wa.state != "connected":
            # Wait for WhatsApp instead of burning retries on jobs that cannot be sent.
            self._last_progress = time.time()
            await self._pause(3)
            return
        job = self.repo.claim_next()
        if job is None:
            self._last_progress = time.time()
            await self._pause(0.4)
            return
        started = time.time()
        self._current_job = {"id": int(job["id"]), "started": started, "deadline": started + self._job_budget(job)}
        self._sender_cancel_reason = ""
        finished = False
        try:
            wait = self._next_send_at - time.time()
            if wait > 0:
                await asyncio.sleep(min(wait, 180.0))
            if not await self._whatsapp_live():
                self.repo.defer_job(job["id"], 15)
                detail = str(getattr(self.wa, "detail", "") or "") if self.wa is not None else ""
                if is_wajs_broken(detail):
                    self._note_wa_not_ready(detail)
                finished = True
                return
            try:
                outcome = await self._deliver(job)
            except RetryLater as exc:
                outcome = {"ok": False, "error": str(exc), "retry_after": exc.seconds}
            except (TelegramOffline, TelegramCallAborted):
                self.repo.defer_job(job["id"], 30)
                self._next_send_at = time.time() + 1.0
                finished = True
                return
            except TelegramTimeout as exc:
                outcome = {"ok": False, "error": f"telegram_timeout: {exc}"}
            except Exception as exc:
                if is_network_error(exc):
                    # Telegram dropped under the download: the source is offline, not the job's fault.
                    self.repo.defer_job(job["id"], 30)
                    self._next_send_at = time.time() + 1.0
                    finished = True
                    return
                outcome = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            error = str(outcome.get("error") or "")
            if not outcome.get("ok") and is_wa_not_ready(error):
                # WhatsApp is not ready: the job keeps its retries and the outage is tracked
                self._wa_checked_at = 0.0
                self.repo.defer_job(job["id"], 15)
                self._note_wa_not_ready(error)
                finished = True
                return
            if outcome.get("ok") and outcome.get("id"):
                self.repo.mark_sent(job["id"], str(outcome["id"]))
                self._wajs_broken_streak = 0
                self._last_progress = time.time()
            elif outcome.get("permanent"):
                # cleanly resolved (unsupported, too large, ...): the queue moved on
                self._mark_failed(job["id"], outcome)
                self._last_progress = time.time()
            else:
                if "timeout" in error.lower():
                    self._wa_checked_at = 0.0
                self._mark_failed(job["id"], outcome)
            self._next_send_at = time.time() + float(self.settings()["send_interval_seconds"])
            finished = True
        finally:
            if not finished:
                try:
                    if self._sender_cancel_reason == "watchdog":
                        self._mark_failed(job["id"], {"ok": False, "error": "sender_stalled"})
                    else:
                        self.repo.defer_job(job["id"], 5)
                except Exception:
                    pass
            self._current_job = None

    def _note_wa_not_ready(self, error: str) -> None:
        """A send found WhatsApp unusable: stop trusting the "connected" flag."""
        wa = self.wa
        if is_wajs_broken(error):
            self._wajs_broken_streak += 1
        if wa is not None and wa.state == "connected":
            wa.state = "disconnected"
            try:
                wa.detail = error
            except Exception:
                pass
        if self._wa_down_since is None:
            self._wa_down_since = time.time()
        if self._wajs_broken_streak in (1, WAJS_BROKEN_RESTART_STREAK):
            self.repo.health("warning", "whatsapp", f"واتساپ آماده ارسال نیست ({error})؛ پست در صف می‌ماند")

    def _mark_failed(self, job_id: int, outcome: dict) -> None:
        settings = self.settings()
        self.repo.mark_failed(
            job_id,
            str(outcome.get("error") or "send_failed"),
            permanent=bool(outcome.get("permanent")),
            permanent_status=str(outcome.get("status") or "rejected"),
            max_retries=int(settings["max_retries"]),
            base=float(settings["retry_base_seconds"]),
            maximum=float(settings["retry_max_seconds"]),
            retry_after=outcome.get("retry_after"),
        )

    def _job_budget(self, job: dict) -> float:
        """The longest one job may legitimately take (download + send + lookups)."""
        if job.get("kind") == "text":
            return WA_TEXT_TIMEOUT + 180.0
        try:
            size = json.loads(job.get("payload_json") or "{}").get("size")
        except (TypeError, ValueError):
            size = None
        return media_timeout(size) + wa_file_timeout(size) + 240.0

    async def _whatsapp_live(self) -> bool:
        """Check the WhatsApp page itself (not only the stored flag) at most once a minute."""
        wa = self.wa
        if wa is None or wa.state != "connected":
            return False
        if time.time() - self._wa_checked_at < WA_LIVE_CHECK_SECONDS:
            return True
        refresh = getattr(wa, "refresh", None)
        self._wa_checked_at = time.time()
        if refresh is not None:
            try:
                await asyncio.wait_for(refresh(), timeout=60)
            except Exception as exc:
                self.repo.health("warning", "whatsapp", f"بررسی زنده واتساپ ناموفق: {type(exc).__name__}")
                return False
        return wa.state == "connected"

    async def _wa_call(self, coro, timeout: float, what: str) -> dict:
        try:
            return await asyncio.wait_for(coro, timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            self._wa_checked_at = 0.0
            return {"ok": False, "error": f"whatsapp_{what}_timeout"}

    def _clean_send_payload(self, job: dict, route: dict, payload: dict) -> dict:
        source = self.repo.get_channel(route["source_channel_id"])
        names = source_usernames_for_cleanup(source)
        remove_links = bool(int((route.get("cleanup_enabled") if "cleanup_enabled" in route else 1) or 0))
        opts = dict(
            usernames=names,
            extra_patterns=route.get("cleanup_patterns") or "",
            signature=route.get("cleanup_replacement") or "",
            remove_links=remove_links,
            cut_from=route.get("cleanup_cut_from") or "",
        )
        if job.get("kind") == "text":
            payload["text"] = clean_copied_text(payload.get("text") or "", **opts)
        else:
            payload["caption"] = clean_copied_text(payload.get("caption") or "", **opts)
        return payload

    async def _deliver(self, job: dict) -> dict:
        if self.wa is None or self.wa.state != "connected":
            return {"ok": False, "error": "whatsapp_not_connected"}
        route = self.repo.get_route(job["route_id"])
        if route is None or route["deleted"]:
            return {"ok": False, "error": "route_gone", "permanent": True, "status": "cancelled"}
        dest = self.repo.get_channel(route["dest_channel_id"])
        if dest is None:
            return {"ok": False, "error": "destination_missing", "permanent": True, "status": "rejected"}
        dest_jid = await asyncio.wait_for(self._resolved_whatsapp_jid(dest), timeout=90)
        payload = self._clean_send_payload(job, route, json.loads(job["payload_json"]))
        kind = job["kind"]
        if kind == "text":
            text = payload.get("text") or ""
            if not text.strip():
                return {"ok": False, "error": "empty_text", "permanent": True, "status": "rejected"}
            return await self._wa_call(self.wa.send_text(dest_jid, text), WA_TEXT_TIMEOUT, "send")
        if kind not in SUPPORTED_KINDS:
            return {"ok": False, "error": "unsupported_type", "permanent": True, "status": "unsupported"}
        path = self.data_dir / "media" / str(job["id"]) / "part.bin"
        try:
            async with self._download:
                await self._materialize(job, payload, path)
            size = path.stat().st_size
            if size > self.limit_bytes():
                return {"ok": False, "error": "media_too_large", "permanent": True, "status": "rejected"}
            send_payload = {
                "filename": safe_filename(payload.get("filename")),
                "mime": payload.get("mime") or "application/octet-stream",
                "caption": payload.get("caption") or "",
                "wa_type": WA_FILE_TYPES.get(kind, "image"),
                "path": str(path),
            }
            if getattr(self.wa, "name", "") != "wajs":
                token = self.media.issue(path)
                send_payload["url"] = f"http://127.0.0.1:{self.media_server.port}/m/{token}"
            send_timeout = wa_file_timeout(size)
            result = await self._wa_call(self.wa.send_file(dest_jid, send_payload), send_timeout, "send")
            error = str(result.get("error") or "")
            if (
                not result.get("ok")
                and send_payload.get("url")
                and ("media_fetch" in error or "Failed to fetch" in error)
                and size <= 8 * 1024 * 1024
            ):
                send_payload["data_base64"] = base64.b64encode(path.read_bytes()).decode("ascii")
                send_payload["url"] = None
                result = await self._wa_call(self.wa.send_file(dest_jid, send_payload), send_timeout, "send")
            return result
        except ProtectedContent:
            return {"ok": False, "error": "protected_noforwards", "permanent": True, "status": "rejected"}
        finally:
            # sent, failed or timed out: the downloaded file never stays on disk
            _remove_job_media(path)

    def sweep_media(self, max_age: float = MEDIA_ORPHAN_SECONDS) -> int:
        """Delete temp media (and empty job folders) the sender is not working on."""
        root = self.data_dir / "media"
        if not root.is_dir():
            return 0
        current = self._current_job
        busy = str(current["id"]) if current else None
        cutoff = time.time() - max_age
        removed = 0
        for entry in list(root.iterdir()):
            if busy is not None and entry.name == busy:
                continue
            try:
                if max_age > 0 and entry.lstat().st_mtime > cutoff:
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
                if not entry.exists():
                    removed += 1
            except OSError:
                continue
        return removed

    async def _materialize(self, job: dict, payload: dict, dest: Path) -> None:
        locator = payload.get("locator") or {}
        platform = locator.get("platform")
        if platform == "telegram":
            if self.tg.state != "connected":
                raise TelegramOffline()
            await self.tg.download(locator, dest, size=payload.get("size"))
            return
        if platform == "whatsapp":
            await asyncio.wait_for(
                self.wa.download(str(locator.get("message_id") or job["source_message_id"]), dest),
                timeout=media_timeout(payload.get("size")),
            )
            return
        raise RuntimeError("unknown media source")

    async def _maintainer(self) -> None:
        while not self._stop.is_set():
            try:
                await self._maybe_restart_browser()
            except Exception as exc:
                self.repo.health("error", "browser", str(exc))
            try:
                self.sweep_media()
            except Exception as exc:
                self.repo.health("warning", "media", f"پاک‌سازی رسانه موقت: {type(exc).__name__}")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=60)
            except asyncio.TimeoutError:
                continue

    async def _maybe_restart_browser(self) -> None:
        if self.wa is None or getattr(self.wa, "name", "") != "wajs":
            return
        if self.wa.state in {"stopped", "starting"}:
            return
        if self.repo.has_sending():
            return
        settings = self.settings()
        uptime_min = self.wa.uptime() / 60
        rss = rss_report()
        too_long = uptime_min >= float(settings["browser_restart_minutes"])
        too_heavy = rss["total_kb"] / 1024 >= float(settings["memory_restart_mb"])
        if not too_long and not too_heavy:
            return
        if not too_heavy and self.repo.backlog()["pending"] > 0:
            return  # an idle restart waits until the queue is empty
        reason = "حافظه" if too_heavy else "زمان بیکاری"
        self.repo.health("info", "browser", f"ری‌استارت مرورگر به‌خاطر {reason}")
        await self.wa.restart()

    # -- guardian: recovery + stall watchdog -----------------------------------
    def _needs_telegram_poll(self) -> bool:
        try:
            return any(c["platform"] == "telegram" for c in self.repo.source_channels_for_routes())
        except Exception:
            return False

    def poll_stall_after(self) -> float:
        return max(POLL_STALL_MIN_SECONDS, 10.0 * float(self.settings()["poll_interval_seconds"]))

    def health_report(self) -> dict:
        """Is work actually flowing? Not just "is a socket open"."""
        now = time.time()
        problems: list[dict] = []
        tg_state = self.tg.state
        poll_age = None
        if self._needs_telegram_poll() and tg_state in {"connected", "reconnecting", "error"}:
            poll_age = now - max(self.tg.last_poll_ok, self.started_at)
            if poll_age > self.poll_stall_after():
                problems.append({"code": "poll_stalled", "seconds": int(poll_age), "telegram": tg_state})
        backlog = self.repo.backlog()
        wa_state = self.wa.state if self.wa is not None else "stopped"
        if wa_state == "connected":
            self._wa_down_since = None
        elif self._wa_down_since is None:
            self._wa_down_since = now
        if wa_state != "connected" and backlog["pending"] and now - (self._wa_down_since or now) > WA_DOWN_BANNER_SECONDS:
            problems.append({"code": "whatsapp_down", "pending": backlog["pending"], "whatsapp": wa_state})
        current = self._current_job
        idle_for = now - self._last_progress
        if (
            wa_state == "connected"
            and backlog["ready"]
            and idle_for > SEND_STALL_SECONDS
            and (current is None or now > current["deadline"])
        ):
            problems.append({"code": "send_stalled", "seconds": int(idle_for), "pending": backlog["pending"]})
        return {
            "ok": not problems,
            "problems": problems,
            "last_poll_age_seconds": int(poll_age) if poll_age is not None else None,
            "backlog": backlog,
            "sender_idle_seconds": int(idle_for),
            "current_job": dict(current) if current else None,
            "telegram_inflight": self.tg.inflight_count(),
            "tasks": {name: (not task.done()) for name, task in self._named.items()},
        }

    def banner(self, report: dict | None = None) -> dict | None:
        tg = self.tg.banner()
        if tg and tg["kind"] == "revoked":
            return tg
        report = report or self.health_report()
        for problem in report["problems"]:
            if problem["code"] == "poll_stalled":
                minutes = max(1, problem["seconds"] // 60)
                return {
                    "kind": "stall",
                    "text": f"هشدار: {minutes} دقیقه است که هیچ پستی از تلگرام خوانده نشده است. برنامه خودکار در حال بازیابی است؛ اگر برطرف نشد، سرویس را ری‌استارت کنید.",
                    "href": "/health",
                    "link": "گزارش سلامت",
                }
            if problem["code"] == "send_stalled":
                minutes = max(1, problem["seconds"] // 60)
                return {
                    "kind": "stall",
                    "text": f"هشدار: {problem['pending']} پست در صف است ولی {minutes} دقیقه است که چیزی ارسال نشده. برنامه خودکار در حال بازیابی است.",
                    "href": "/health",
                    "link": "گزارش سلامت",
                }
            if problem["code"] == "whatsapp_down":
                return {
                    "kind": "stall",
                    "text": f"واتساپ وصل نیست و {problem['pending']} پست در صف ارسال مانده است. اگر QR نمایش داده می‌شود، آن را اسکن کنید.",
                    "href": "/settings",
                    "link": "تنظیمات و اتصال",
                }
        return tg

    async def _guardian(self) -> None:
        while not self._stop.is_set():
            try:
                await self.guard_once()
            except asyncio.CancelledError:
                if self._stop.is_set() or _being_cancelled():
                    raise
            except Exception as exc:
                self.repo.health("error", "watchdog", f"{type(exc).__name__}: {exc}")
            await self._pause(GUARD_INTERVAL)

    async def guard_once(self) -> None:
        now = time.time()
        # 1. sending jobs nobody works on go back to the queue (independent of the poller)
        current = self._current_job
        released = self.repo.release_stuck_sending(
            self.repo.now() - ORPHAN_SENDING_SECONDS, exclude_id=current["id"] if current else None
        )
        if released:
            self.repo.health("warning", "queue", f"{released} ارسال گیرکرده به صف برگشت")
        # 2. WhatsApp waiting for QR or reconnect: look again (the sender waits meanwhile)
        if self.wa is not None and self.wa.state in {"qr", "disconnected"}:
            try:
                await asyncio.wait_for(self.wa.refresh(), timeout=60)
            except Exception:
                pass
        # 2b. a WhatsApp page that stays broken (not waiting for a QR) gets a fresh browser;
        #     the idle restart no longer does it while posts are waiting
        wa = self.wa
        if (
            wa is not None
            and getattr(wa, "name", "") == "wajs"
            and wa.state in {"disconnected", "error"}
            and (
                (self._wa_down_since is not None and now - self._wa_down_since > WA_BROKEN_RESTART_SECONDS)
                or self._wajs_broken_streak >= WAJS_BROKEN_RESTART_STREAK
            )
            and now - self._wa_restarted_at > WA_RESTART_MIN_GAP
        ):
            self._wa_restarted_at = now
            self._wajs_broken_streak = 0
            self.repo.health("warning", "whatsapp", "واتساپ مدتی قطع ماند؛ مرورگر از نو راه‌اندازی شد (پروفایل حفظ می‌شود)")
            try:
                await asyncio.wait_for(wa.restart(), timeout=180)
            except Exception as exc:
                self.repo.health("error", "whatsapp", f"راه‌اندازی دوباره مرورگر ناموفق: {type(exc).__name__}: {exc}")
        # 3. a worker that died is started again
        for name, task in list(self._named.items()):
            if task.done() and not self._stop.is_set():
                reason = "cancelled" if task.cancelled() else repr(task.exception())[:200]
                self.repo.health("error", "watchdog", f"کار پس‌زمینه {name} متوقف شده بود ({reason})؛ دوباره راه‌اندازی شد")
                self._spawn(name)
        # 4. stall watchdog: "connected" but nothing moves
        report = self.health_report()
        codes = {problem["code"]: problem for problem in report["problems"]}
        stall_after = self.poll_stall_after()
        poll = codes.get("poll_stalled")
        # (a client that has just been rebuilt gets two minutes to answer first)
        settled = time.time() - float(getattr(self.tg, "_connected_at", 0) or 0) > 120
        if poll and self.tg.state == "connected" and settled:
            if self._poll_recovery_at is None:
                self._poll_recovery_at = now
                self.repo.health("error", "watchdog", f"{poll['seconds'] // 60} دقیقه پستی از تلگرام خوانده نشده؛ پایش و اتصال تلگرام از نو راه‌اندازی شد")
                await self.tg.abort_inflight()
                await self._restart_task("poller", "watchdog")
            elif now - self._poll_recovery_at > stall_after:
                await self._self_restart("پایش تلگرام بعد از بازیابی هم راه نیفتاد")
        elif not poll:
            self._poll_recovery_at = None
        send = codes.get("send_stalled")
        if send:
            if self._send_recovery_at is None:
                self._send_recovery_at = now
                self.repo.health("error", "watchdog", f"{send['seconds'] // 60} دقیقه چیزی ارسال نشده با اینکه {send['pending']} پست در صف است؛ ارسال‌کننده از نو راه‌اندازی شد")
                await self._restart_task("sender", "watchdog")
            elif now - self._send_recovery_at > SEND_STALL_SECONDS:
                await self._self_restart("ارسال بعد از بازیابی هم راه نیفتاد")
        else:
            self._send_recovery_at = None

    async def _self_restart(self, reason: str) -> None:
        """Last resort: exit so systemd (Restart=always) starts a clean process."""
        if self._exit_task is not None:
            return
        now = time.time()
        last = 0.0
        try:
            last = float(json.loads(self.self_restart_marker.read_text()).get("at") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            last = 0.0
        if now - last < SELF_RESTART_MIN_GAP:
            self.repo.health("error", "watchdog", f"{reason}؛ ری‌استارت خودکار اخیراً انجام شده، سرویس را دستی ری‌استارت کنید")
            return
        try:
            self.self_restart_marker.write_text(json.dumps({"at": now, "reason": reason}, ensure_ascii=False))
        except OSError:
            pass
        self.repo.health("error", "watchdog", f"{reason}؛ برنامه خودش را ری‌استارت می‌کند")
        self._exit_task = asyncio.get_running_loop().create_task(self._exit_for_restart())

    async def _exit_for_restart(self) -> None:
        try:
            await asyncio.wait_for(self.stop(), timeout=60)
        except BaseException:
            pass
        finally:
            self._exit(75)

    def status(self) -> dict:
        rss = rss_report()
        report = self.health_report()
        wa_state = self.wa.state if self.wa is not None else "stopped"
        wa_detail = self.wa.detail if self.wa is not None else ""
        return {
            "telegram": self.tg.state,
            "telegram_detail": self.tg.detail,
            "telegram_connection": self.tg.connection_info(),
            "banner": self.banner(report),
            "health": report,
            "telegram_phone": self.tg.phone_masked,
            "telegram_ipv6": bool(self.settings().get("telegram_use_ipv6")),
            "whatsapp": wa_state,
            "whatsapp_detail": wa_detail,
            "whatsapp_backend": getattr(self.wa, "name", self.settings().get("whatsapp_backend")),
            "queue": self.repo.queue_counts(),
            "rss_python_mb": round(rss["python_kb"] / 1024, 1),
            "rss_browser_mb": round(rss["browser_kb"] / 1024, 1),
            "rss_total_mb": round(rss["total_kb"] / 1024, 1),
            "uptime_seconds": int(time.time() - self.started_at),
        }


def _remove_job_media(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        path.parent.rmdir()  # only when empty
    except OSError:
        pass


def _being_cancelled() -> bool:
    """True when the current task itself was asked to stop (not a cancelled inner request)."""
    task = asyncio.current_task()
    return bool(task is not None and task.cancelling())


def _is_new(post: NormalizedPost, channel: dict) -> bool:
    if post.platform == "telegram":
        return is_new_telegram(post.message_id, channel.get("last_seen_id"), bool(channel.get("cursor_ready")))
    seen = set()
    try:
        import json as _json

        seen = {str(item) for item in _json.loads(channel.get("seen_ids_json") or "[]")}
    except json.JSONDecodeError:
        seen = set()
    return is_new_whatsapp(
        post.message_id,
        float(post.timestamp or 0),
        cursor_id=channel.get("last_seen_id"),
        cursor_ts=channel.get("last_seen_ts"),
        seen_ids=seen,
        cursor_ready=bool(channel.get("cursor_ready")),
    )


def whatsapp_post(item: dict | None) -> NormalizedPost | None:
    if not item or not item.get("id"):
        return None
    kind = WA_KIND.get(str(item.get("type") or "chat"), "other")
    text = item.get("body") or ""
    caption = item.get("caption") or ""
    remote = str(item.get("remote") or "")
    if "@newsletter" in str(item.get("id")) and not remote:
        remote = str(item.get("id")).split("_")[-1] if False else remote
    locator = {
        "platform": "whatsapp",
        "channel_id": remote,
        "message_id": str(item["id"]),
        "part_index": 0,
    }
    if kind == "text":
        if not text:
            return None
        part = Part(index=0, kind="text", text=text, locator=locator)
    else:
        part = Part(
            index=0,
            kind=kind,
            caption=caption or text or None,
            mime=item.get("mimetype") or None,
            filename=item.get("filename") or None,
            size=item.get("size") if isinstance(item.get("size"), int) else None,
            locator=locator,
        )
    channel_id = remote if remote.endswith("@newsletter") else remote
    return NormalizedPost(
        platform="whatsapp",
        channel_external_id=channel_id or str(item["id"]),
        message_id=str(item["id"]),
        timestamp=float(item.get("timestamp") or 0),
        parts=[part],
    )
