"""Telethon user session. IPv4 is the default. ``use_ipv6`` is an explicit panel toggle.

Event handlers only normalize messages. They do not call the client again, so a
catch-up that holds the API lock cannot deadlock on an incoming update.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.domain import NormalizedPost, Part, parse_proxy, parse_telegram_input


class ProtectedContent(Exception):
    pass


class RetryLater(Exception):
    def __init__(self, seconds: float, message: str) -> None:
        super().__init__(message)
        self.seconds = seconds


class TelegramLink:
    def __init__(self, session_path: Path) -> None:
        self.session_path = session_path
        self.state = "unconfigured"
        self.detail = ""
        self.phone_masked = ""
        self.on_post = None
        self._client = None
        self._phone = ""
        self._hash = ""
        self._api_lock = asyncio.Lock()
        self._flood_until: dict[str, float] = {}
        self._id_cache: dict[str, str] = {}
        self._entity_cache: dict[str, object] = {}
        self.use_ipv6 = False

    def configured(self) -> bool:
        return self._client is not None or self.state not in {"unconfigured"}

    async def open(self, api_id: int | None, api_hash: str | None, *, use_ipv6: bool, proxy_url: str) -> None:
        if not api_id or not api_hash:
            self.state = "unconfigured"
            self.detail = "api_id و api_hash ذخیره نشده است"
            return
        self.use_ipv6 = bool(use_ipv6)
        async with self._api_lock:
            await self._close_unlocked()
            self._id_cache.clear()
            self._entity_cache.clear()
            from telethon import TelegramClient

            proxy = _telethon_proxy(proxy_url)
            self.session_path.parent.mkdir(parents=True, exist_ok=True)
            self._client = TelegramClient(
                str(self.session_path),
                int(api_id),
                api_hash,
                proxy=proxy,
                use_ipv6=self.use_ipv6,
                connection_retries=3,
                retry_delay=2,
                auto_reconnect=True,
                flood_sleep_threshold=0,
            )
            self._bind_events()
            try:
                await self._client.connect()
            except Exception as exc:
                self.state = "error"
                self.detail = f"telegram_connect_failed: {type(exc).__name__}: {exc}"
                return
            try:
                authorized = await self._client.is_user_authorized()
            except Exception as exc:
                self.state = "error"
                self.detail = f"telegram_auth_check_failed: {exc}"
                return
            if authorized:
                self.state = "connected"
                self.detail = ""
            else:
                self.state = "needs_login"
                self.detail = "نشست تلگرام هنوز وارد نشده است"

    async def close(self) -> None:
        async with self._api_lock:
            await self._close_unlocked()

    async def _close_unlocked(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass

    def _bind_events(self) -> None:
        from telethon import events

        client = self._client

        @client.on(events.Album)
        async def on_album(event):
            if not getattr(event, "is_channel", False):
                return
            messages = sorted(event.messages, key=lambda item: item.id)
            for message in messages:
                post = normalize_message(message, group_id=str(event.grouped_id))
                if post and self.on_post:
                    await self.on_post(post)

        @client.on(events.NewMessage)
        async def on_message(event):
            message = event.message
            if getattr(message, "grouped_id", None):
                return
            if not event.is_channel:
                return
            post = normalize_message(message, group_id=None)
            if post and self.on_post:
                await self.on_post(post)

    async def request_code(self, phone: str) -> None:
        if self._client is None:
            raise RuntimeError("تلگرام پیکربندی نشده است")
        async with self._api_lock:
            sent = await self._client.send_code_request(phone)
        self._phone = phone
        self._hash = sent.phone_code_hash
        self.phone_masked = _mask_phone(phone)
        self.state = "code_required"
        self.detail = ""

    async def sign_in(self, code: str) -> str:
        from telethon.errors import SessionPasswordNeededError

        if self._client is None or not self._hash:
            raise RuntimeError("اول درخواست کد بدهید")
        try:
            async with self._api_lock:
                await self._client.sign_in(self._phone, code.strip(), phone_code_hash=self._hash)
        except SessionPasswordNeededError:
            self.state = "password_required"
            self.detail = "رمز دو مرحله‌ای لازم است"
            return "password"
        self.state = "connected"
        self.detail = ""
        self._hash = ""
        return "ok"

    async def sign_in_password(self, password: str) -> None:
        if self._client is None:
            raise RuntimeError("تلگرام پیکربندی نشده است")
        async with self._api_lock:
            await self._client.sign_in(password=password)
        self.state = "connected"
        self.detail = ""

    async def logout(self) -> None:
        if self._client is None:
            self.state = "unconfigured"
            return
        async with self._api_lock:
            try:
                await self._client.log_out()
            except Exception:
                await self._close_unlocked()
        self.state = "needs_login"
        self.detail = "از تلگرام خارج شدید"
        self._phone = ""
        self._hash = ""
        self.phone_masked = ""

    async def list_channels(self) -> list[dict]:
        from telethon.tl.types import Channel
        from telethon.utils import get_peer_id

        if self.state != "connected" or self._client is None:
            raise RuntimeError("تلگرام متصل نیست")
        found = []
        async with self._api_lock:
            async for dialog in self._client.iter_dialogs():
                entity = dialog.entity
                if not isinstance(entity, Channel) or not entity.broadcast:
                    continue
                found.append(
                    {
                        "platform": "telegram",
                        "external_id": str(get_peer_id(entity)),
                        "title": entity.title,
                        "username": entity.username,
                        "role": "source",
                        "membership": "member",
                        "can_read": not bool(getattr(entity, "left", False)),
                        "can_post": False,
                        "protected": bool(getattr(entity, "noforwards", False)),
                    }
                )
        return found


    async def resolve_entity(self, external_id: str) -> dict:
        if self._client is None or self.state != "connected":
            raise RuntimeError("تلگرام متصل نیست")
        async with self._api_lock:
            return await self._resolve_unlocked(external_id)

    async def _resolve_unlocked(self, external_id: str) -> dict:
        from telethon.errors import (
            ChannelInvalidError,
            ChannelPrivateError,
            PeerIdInvalidError,
            UsernameInvalidError,
            UsernameNotOccupiedError,
        )
        from telethon.utils import get_peer_id

        ref = parse_telegram_input(external_id)
        cache_key = f"{ref.kind}:{(ref.value.lower() if ref.kind == 'username' else ref.value)}"
        cached = self._id_cache.get(cache_key) or self._id_cache.get(f"id:{external_id}")
        if cached and cached in self._entity_cache:
            entity = self._entity_cache[cached]
            return {
                "peer_id": cached,
                "username": getattr(entity, "username", None),
                "title": getattr(entity, "title", None),
                "protected": bool(getattr(entity, "noforwards", False)),
            }
        if ref.kind == "id":
            lookup: int | str = int(ref.value)
        else:
            lookup = ref.value
        try:
            entity = await self._client.get_entity(lookup)
        except (PeerIdInvalidError, ValueError, TypeError):
            if ref.kind == "id" and not ref.value.startswith("-100") and ref.value.lstrip("-").isdigit():
                try:
                    entity = await self._client.get_entity(int(f"-100{ref.value.lstrip('-')}"))
                except Exception as exc:
                    raise RuntimeError("کانال تلگرام پیدا نشد، خصوصی است، یا شناسه نامعتبر است.") from exc
            else:
                raise RuntimeError("کانال تلگرام پیدا نشد، خصوصی است، یا شناسه نامعتبر است.")
        except (UsernameNotOccupiedError, UsernameInvalidError, ChannelPrivateError, ChannelInvalidError) as exc:
            raise RuntimeError("کانال تلگرام پیدا نشد، خصوصی است، یا شناسه نامعتبر است.") from exc
        if not _entity_is_channel(entity):
            raise RuntimeError("این شناسه به یک کانال تلگرام اشاره نمی‌کند.")
        peer_id = str(get_peer_id(entity))
        self._id_cache[cache_key] = peer_id
        self._id_cache[f"id:{peer_id}"] = peer_id
        self._entity_cache[peer_id] = entity
        return {
            "peer_id": peer_id,
            "username": getattr(entity, "username", None),
            "title": getattr(entity, "title", None),
            "protected": bool(getattr(entity, "noforwards", False)),
        }

    async def _entity_unlocked(self, external_id: str):
        info = await self._resolve_unlocked(external_id)
        return self._entity_cache[info["peer_id"]]

    async def latest(self, external_id: str) -> dict | None:
        if self._client is None or self.state != "connected":
            raise RuntimeError("تلگرام متصل نیست")
        async with self._api_lock:
            entity = await self._entity_unlocked(external_id)
            async for message in self._client.iter_messages(entity, limit=1):
                if message.action or not message.id:
                    continue
                return {"message_id": str(message.id), "timestamp": _ts(message)}
        return None

    async def catchup(self, external_id: str, min_id: int, limit: int = 400) -> list[NormalizedPost]:
        if self._client is None or self.state != "connected":
            raise RuntimeError("تلگرام متصل نیست")
        key = f"tg:{external_id}"
        if self._flood_active(key):
            return []
        posts: list[NormalizedPost] = []
        try:
            async with self._api_lock:
                entity = await self._entity_unlocked(external_id)
                async for message in self._client.iter_messages(entity, min_id=min_id, reverse=True):
                    post = normalize_message(message, group_id=_group(message))
                    if post:
                        posts.append(post)
                    if len(posts) >= limit:
                        break
        except Exception as exc:
            self._remember_flood(key, exc)
            raise
        return posts

    async def fetch_recent(self, external_id: str, limit: int) -> tuple[list[NormalizedPost], str | None]:
        if self._client is None or self.state != "connected":
            raise RuntimeError("تلگرام متصل نیست")
        posts: list[NormalizedPost] = []
        async with self._api_lock:
            entity = await self._entity_unlocked(external_id)
            scanned = 0
            async for message in self._client.iter_messages(entity, limit=max(limit * 3, limit)):
                scanned += 1
                post = normalize_message(message, group_id=_group(message))
                if post:
                    posts.append(post)
                if len(posts) >= limit:
                    break
        posts.reverse()
        reason = "short_channel" if len(posts) < limit else None
        return posts, reason

    async def download(self, locator: dict, dest: Path) -> None:
        if self._client is None or self.state != "connected":
            raise RuntimeError("تلگرام متصل نیست")
        dest.parent.mkdir(parents=True, exist_ok=True)
        async with self._api_lock:
            entity = await self._entity_unlocked(str(locator["channel_id"]))
            message = await self._client.get_messages(entity, ids=int(locator["message_id"]))
            if message is None:
                raise RuntimeError("message_not_found")
            if getattr(message, "noforwards", False) or getattr(entity, "noforwards", False):
                raise ProtectedContent("protected_noforwards")
            written = await self._client.download_media(message, file=str(dest))
        if not written:
            raise RuntimeError("telegram_download_empty")

    def _flood_active(self, key: str) -> bool:
        import time

        return self._flood_until.get(key, 0) > time.time()

    def _remember_flood(self, key: str, exc: Exception) -> None:
        name = type(exc).__name__
        if name != "FloodWaitError":
            return
        seconds = float(getattr(exc, "seconds", 30))
        import time

        self._flood_until[key] = time.time() + seconds
        raise RetryLater(seconds, f"FloodWait {int(seconds)}s") from exc


def _telethon_proxy(url: str):
    parsed = parse_proxy(url)
    if not parsed:
        return None
    import socks

    kinds = {"socks5": socks.SOCKS5, "socks4": socks.SOCKS4, "http": socks.HTTP, "https": socks.HTTP}
    return (kinds[parsed["scheme"]], parsed["host"], parsed["port"], True, parsed.get("username"), parsed.get("password"))


def _mask_phone(phone: str) -> str:
    digits = phone.strip()
    if len(digits) <= 4:
        return "••••"
    return digits[:4] + "…" + digits[-2:]


def _ts(message) -> float:
    date = getattr(message, "date", None)
    if date is None:
        return 0
    return float(date.timestamp())


def _group(message) -> str | None:
    grouped = getattr(message, "grouped_id", None)
    return str(grouped) if grouped else None


def normalize_message(message, group_id: str | None) -> NormalizedPost | None:
    if message is None or getattr(message, "action", None) or not getattr(message, "id", None):
        return None
    from telethon.tl.types import (
        DocumentAttributeAnimated,
        DocumentAttributeAudio,
        DocumentAttributeFilename,
        DocumentAttributeSticker,
        DocumentAttributeVideo,
        MessageMediaContact,
        MessageMediaDocument,
        MessageMediaGeo,
        MessageMediaPhoto,
        MessageMediaPoll,
        MessageMediaVenue,
        MessageMediaWebPage,
    )
    from telethon.utils import get_peer_id

    peer = getattr(message, "peer_id", None)
    if peer is None:
        return None
    channel_id = str(get_peer_id(peer))
    text = message.message or ""
    protected = bool(getattr(message, "noforwards", False))
    media = message.media
    locator = {
        "platform": "telegram",
        "channel_id": channel_id,
        "message_id": str(message.id),
        "part_index": 0,
    }
    parts: list[Part] = []
    if media is None or isinstance(media, MessageMediaWebPage):
        if text:
            parts.append(Part(index=0, kind="text", text=text, locator=locator))
    elif isinstance(media, MessageMediaPhoto):
        parts.append(Part(index=0, kind="image", caption=text or None, mime="image/jpeg", locator=locator))
    elif isinstance(media, MessageMediaPoll):
        parts.append(Part(index=0, kind="poll", text=text or None, locator=locator))
    elif isinstance(media, (MessageMediaGeo, MessageMediaVenue)):
        parts.append(Part(index=0, kind="location", text=text or None, locator=locator))
    elif isinstance(media, MessageMediaContact):
        parts.append(Part(index=0, kind="contact", text=text or None, locator=locator))
    elif isinstance(media, MessageMediaDocument):
        document = media.document
        mime = getattr(document, "mime_type", "") or ""
        size = getattr(document, "size", None)
        filename = None
        kind = "document"
        for attr in getattr(document, "attributes", []) or []:
            if isinstance(attr, DocumentAttributeFilename):
                filename = attr.file_name
            elif isinstance(attr, DocumentAttributeSticker):
                kind = "sticker"
            elif isinstance(attr, DocumentAttributeAnimated):
                kind = "gif"
            elif isinstance(attr, DocumentAttributeAudio):
                kind = "voice" if attr.voice else "audio"
            elif isinstance(attr, DocumentAttributeVideo):
                kind = "video"
        if kind == "document":
            if mime.startswith("video/"):
                kind = "video"
            elif mime.startswith("image/"):
                kind = "image"
            elif mime.startswith("audio/"):
                kind = "audio"
        parts.append(
            Part(
                index=0,
                kind=kind,
                caption=text or None,
                mime=mime or None,
                filename=filename,
                size=size,
                locator=locator,
            )
        )
    else:
        parts.append(Part(index=0, kind="other", text=text or None, locator=locator))
    if not parts:
        return None
    return NormalizedPost(
        platform="telegram",
        channel_external_id=channel_id,
        message_id=str(message.id),
        timestamp=_ts(message),
        parts=parts,
        protected=protected,
        group_id=group_id,
    )


def _entity_is_channel(entity) -> bool:
    name = type(entity).__name__
    if name in {"User", "PeerUser"}:
        return False
    if name in {"Channel", "PeerChannel"}:
        return True
    return bool(getattr(entity, "broadcast", False) or getattr(entity, "megagroup", False))
