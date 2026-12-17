"""Telethon user session. IPv4 is the default. ``use_ipv6`` is an explicit panel toggle.

Event handlers only normalize messages. They do not call the client again, so a
catch-up that holds the API lock cannot deadlock on an incoming update.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path

from app.domain import NormalizedPost, Part, parse_proxy, parse_telegram_input


# Telegram answers like these mean the session itself is gone (logged out from
# another device, terminated, account removed). Reconnecting cannot fix them.
AUTH_LOST_NAMES = frozenset(
    {
        "AuthKeyUnregisteredError",
        "AuthKeyInvalidError",
        "AuthKeyDuplicatedError",
        "SessionRevokedError",
        "SessionExpiredError",
        "UserDeactivatedError",
        "UserDeactivatedBanError",
    }
)


def is_auth_lost(exc: BaseException) -> bool:
    """True when ``exc`` says the Telegram session was revoked or is no longer valid."""
    return any(cls.__name__ in AUTH_LOST_NAMES for cls in type(exc).__mro__)


def is_network_error(exc: BaseException) -> bool:
    """True for failures of the connection itself, not of a Telegram answer."""
    return isinstance(exc, (ConnectionError, OSError, TimeoutError, asyncio.TimeoutError, EOFError))


def _client_connected(client) -> bool:
    try:
        return bool(client.is_connected())
    except Exception:
        return False


# Every Telegram call has a deadline. Telethon can wait forever on a request
# whose connection silently died, and one such call used to freeze polling.
CALL_TIMEOUT = 60.0  # one RPC or a short iteration (resolve, latest, get_messages)
CATCHUP_TIMEOUT = 120.0  # one catch-up pass of a channel
LIST_TIMEOUT = 180.0  # dialogs, backfill
LOCK_TIMEOUT = 45.0  # waiting for another call to finish before giving up quietly
MEDIA_MIN_SECONDS = 90.0
MEDIA_BYTES_PER_SECOND = 48 * 1024  # a slow but alive link
MEDIA_MAX_SECONDS = 1800.0


def media_timeout(size: int | None) -> float:
    """Deadline for one media download, sized by the file (unknown size gets the floor plus 10 MB)."""
    size = int(size) if size else 10 * 1024 * 1024
    return min(MEDIA_MAX_SECONDS, MEDIA_MIN_SECONDS + size / MEDIA_BYTES_PER_SECOND)


class ProtectedContent(Exception):
    pass


class TelegramOffline(RuntimeError):
    """Telegram is reconnecting or needs a login; the job should wait, not fail."""


class TelegramBusy(TelegramOffline):
    """Another Telegram call held the API lock for too long; try again later."""


class TelegramCallAborted(ConnectionError):
    """The in-flight call was cancelled because the connection was rebuilt or closed."""


class TelegramTimeout(TimeoutError):
    """A Telegram call did not finish before its deadline and was cancelled."""


class RetryLater(Exception):
    def __init__(self, seconds: float, message: str) -> None:
        super().__init__(message)
        self.seconds = seconds


class TelegramLink:
    """Telethon user session with a self-healing connection.

    ``state`` is *live*: while the stored state says "connected" but the client's
    socket is down it reads "reconnecting". ``supervise`` is the single place that
    reconnects (exponential backoff, never gives up on network errors) and the
    watchdog that notices a connection that looks open but stopped answering.
    Only an explicit session-revoked answer from Telegram stops the retries.
    """

    def __init__(self, session_path: Path, *, client_factory=None, clock=time.time) -> None:
        self.session_path = session_path
        self._state = "unconfigured"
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
        self._client_factory = client_factory
        self._clock = clock
        self._creds: tuple[int, str, str] | None = None
        self._opening = False
        self._connected_at = clock()
        self.last_poll_ok = 0.0
        self._down_since: float | None = None
        self._attempts = 0
        self._next_try_at = 0.0
        self._retry_delay = 0.0
        self._last_error = ""
        self._inflight: set[asyncio.Task] = set()
        self._lock_holder: str = ""
        self._lock_since: float = 0.0
        self._rebuilding = False
        self.calls_timed_out = 0
        self.calls_aborted = 0

    # -- bounded calls ---------------------------------------------------------
    async def _run(self, coro, timeout: float, what: str):
        """Run coro as a tracked task with a hard deadline.

        * Never waits longer than the timeout (+5 s to let the task unwind).
        * abort_inflight can cancel it cleanly; the caller then gets
          TelegramCallAborted instead of a silent CancelledError (Telethon also
          cancels pending requests when its client disconnects; that used to
          kill the poller task without a trace).
        * A cancellation of the caller itself is still propagated as is.
        """
        task = asyncio.ensure_future(coro)
        task.add_done_callback(_consume_result)
        self._inflight.add(task)
        try:
            try:
                done, _ = await asyncio.wait({task}, timeout=timeout)
            except asyncio.CancelledError:
                task.cancel()
                raise
            if not done:
                task.cancel()
                await asyncio.wait({task}, timeout=5)
                self.calls_timed_out += 1
                raise TelegramTimeout(f"{what}: no answer from Telegram in {int(timeout)}s")
            try:
                return task.result()
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
                self.calls_aborted += 1
                raise TelegramCallAborted(f"{what}: call cancelled (connection was rebuilt)") from None
        finally:
            self._inflight.discard(task)

    async def abort_inflight(self, wait: float = 10.0) -> int:
        """Cancel every tracked Telegram call and wait (bounded) for them to unwind."""
        tasks = [task for task in self._inflight if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=wait)
        return len(tasks)

    def inflight_count(self) -> int:
        return sum(1 for task in self._inflight if not task.done())

    @contextlib.asynccontextmanager
    async def _locked(self, what: str, timeout: float | None = None, force: bool = False):
        """The API lock, but never an endless wait: raise TelegramBusy instead.

        While the supervisor rebuilds the client no new call may start (it would
        grab the lock first and delay the rebuild); callers get TelegramBusy at once."""
        if self._rebuilding and not force:
            raise TelegramBusy("اتصال تلگرام در حال بازسازی است")
        limit = LOCK_TIMEOUT if timeout is None else timeout
        try:
            await asyncio.wait_for(self._api_lock.acquire(), timeout=limit)
        except (asyncio.TimeoutError, TimeoutError):
            raise TelegramBusy(f"تلگرام مشغول است ({self._lock_holder or 'نامشخص'})") from None
        self._lock_holder = what
        self._lock_since = self._clock()
        try:
            yield
        finally:
            self._lock_holder = ""
            self._lock_since = 0.0
            self._api_lock.release()

    # -- state ---------------------------------------------------------------
    @property
    def state(self) -> str:
        stored = self._state
        if stored == "connected":
            client = self._client
            if client is None or not _client_connected(client):
                return "reconnecting"
        return stored

    @state.setter
    def state(self, value: str) -> None:
        self._state = value
        if value == "connected":
            self._connected_at = self._clock()

    def configured(self) -> bool:
        return self._client is not None or self._state not in {"unconfigured"}

    def mark_poll_ok(self) -> None:
        """Called after a poll got an answer from Telegram (success or an RPC error)."""
        self.last_poll_ok = self._clock()

    def connection_info(self) -> dict:
        now = self._clock()
        down = int(now - self._down_since) if self._down_since is not None else 0
        return {
            "state": self.state,
            "down_seconds": down,
            "attempts": self._attempts,
            "retry_in": max(0, int(self._next_try_at - now)) if self._down_since is not None else 0,
            "last_error": self._last_error,
        }

    def banner(self) -> dict | None:
        """Persian banner for the panel; ``kind`` tells a temporary drop from a revoked session."""
        state = self.state
        if state == "session_revoked":
            return {
                "kind": "revoked",
                "text": "نشست تلگرام باطل شده است (مثلاً از گوشی یا دستگاه دیگری بسته شده). کپی از تلگرام تا ورود دوباره متوقف است.",
                "href": "/settings",
                "link": "ورود دوباره به تلگرام",
            }
        if state in {"reconnecting", "error"}:
            info = self.connection_info()
            text = "ارتباط تلگرام موقتاً قطع است. برنامه خودش دوباره وصل می‌شود و نیازی به ورود دوباره نیست."
            if info["down_seconds"]:
                text += f" مدت قطع: {_fa_duration(info['down_seconds'])}."
            if info["retry_in"]:
                text += f" تلاش بعدی: {info['retry_in']} ثانیه دیگر."
            return {"kind": "temporary", "text": text, "href": "", "link": ""}
        return None

    # -- connection ----------------------------------------------------------
    def _make_client(self, api_id: int, api_hash: str, proxy_url: str):
        if self._client_factory is not None:
            return self._client_factory(self.session_path, api_id, api_hash, proxy_url, self.use_ipv6)
        from telethon import TelegramClient

        return TelegramClient(
            str(self.session_path),
            int(api_id),
            api_hash,
            proxy=_telethon_proxy(proxy_url),
            use_ipv6=self.use_ipv6,
            connection_retries=3,
            retry_delay=2,
            auto_reconnect=True,
            flood_sleep_threshold=0,
        )

    async def open(self, api_id: int | None, api_hash: str | None, *, use_ipv6: bool, proxy_url: str) -> None:
        if not api_id or not api_hash:
            self.state = "unconfigured"
            self.detail = "api_id و api_hash ذخیره نشده است"
            return
        self.use_ipv6 = bool(use_ipv6)
        self._creds = (int(api_id), api_hash, proxy_url)
        self._opening = True
        try:
            await self.abort_inflight()
            async with self._locked("open", timeout=120, force=True):
                await self._close_unlocked()
                self._id_cache.clear()
                self._entity_cache.clear()
                self._state = "connecting"
                self.session_path.parent.mkdir(parents=True, exist_ok=True)
                self._client = self._make_client(int(api_id), api_hash, proxy_url)
                self._bind_events()
                self._reset_retry()
                try:
                    await asyncio.wait_for(self._client.connect(), timeout=90)
                except Exception as exc:
                    # The supervisor keeps retrying; the session itself is untouched.
                    self.state = "error"
                    self.detail = f"telegram_connect_failed: {type(exc).__name__}: {exc}"
                    self._last_error = type(exc).__name__
                    return
                try:
                    authorized = await asyncio.wait_for(self._client.is_user_authorized(), timeout=45)
                except Exception as exc:
                    self.state = "error"
                    self.detail = f"telegram_auth_check_failed: {exc}"
                    self._last_error = type(exc).__name__
                    return
                if authorized:
                    self.state = "connected"
                    self.detail = ""
                else:
                    self.state = "needs_login"
                    self.detail = "نشست تلگرام هنوز وارد نشده است"
        finally:
            self._opening = False

    async def close(self) -> None:
        await self.abort_inflight(wait=5)
        try:
            async with self._locked("close", timeout=20):
                await self._close_unlocked()
        except TelegramBusy:
            await self._close_unlocked()

    async def _close_unlocked(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=20)
            except Exception:
                pass

    def _bind_events(self, client=None) -> None:
        from telethon import events

        client = client or self._client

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

    # -- supervisor ----------------------------------------------------------
    def _reset_retry(self) -> None:
        self._down_since = None
        self._attempts = 0
        self._next_try_at = 0.0
        self._retry_delay = 0.0

    def note_auth_lost(self, exc: BaseException, report=None) -> None:
        """An API call said the session is gone: stop retrying and ask for a new login."""
        if self._state == "session_revoked":
            return
        self.state = "session_revoked"
        self.detail = f"نشست تلگرام باطل شد ({type(exc).__name__})"
        self._reset_retry()
        if report:
            report("error", f"نشست تلگرام باطل شده است ({type(exc).__name__}). برای ادامه باید دوباره وارد شوید.")

    async def supervise(
        self,
        stop: asyncio.Event,
        *,
        needs_poll=lambda: True,
        report=None,
        stale_after=lambda: 180.0,
        interval: float = 5.0,
        backoff_base: float = 5.0,
        backoff_cap: float = 300.0,
    ) -> None:
        while not stop.is_set():
            try:
                await self.supervise_once(
                    needs_poll=needs_poll,
                    report=report,
                    stale_after=float(stale_after()),
                    backoff_base=backoff_base,
                    backoff_cap=backoff_cap,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the supervisor itself must never die
                if report:
                    report("error", f"نگهبان اتصال تلگرام: {type(exc).__name__}: {exc}")
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def supervise_once(
        self,
        *,
        needs_poll=lambda: True,
        report=None,
        stale_after: float = 180.0,
        backoff_base: float = 5.0,
        backoff_cap: float = 300.0,
    ) -> None:
        client = self._client
        if client is None or self._opening or self._creds is None or self._state not in {"connected", "error"}:
            if self._state not in {"connected", "error"}:
                self._reset_retry()
            return
        now = self._clock()
        live = _client_connected(client)
        if live and self._state == "connected":
            if self._down_since is not None:
                self._reset_retry()
            baseline = max(self.last_poll_ok, self._connected_at)
            if needs_poll() and now - baseline > stale_after:
                if report:
                    report("warning", f"تلگرام {int(now - baseline)} ثانیه جواب نداده است؛ اتصال از نو ساخته می‌شود")
                # The client is rebuilt by _try_reconnect, under the API lock and
                # only after every in-flight call was cancelled cleanly.
                self._down_since = now
                self._attempts = 0
                self._next_try_at = now
            else:
                return
        if self._down_since is None:
            self._down_since = now
            self._attempts = 0
            self._next_try_at = now
            if report:
                report("warning", "ارتباط تلگرام قطع شد؛ تلاش خودکار برای اتصال دوباره شروع شد")
        if now < self._next_try_at:
            return
        await self._try_reconnect(report, backoff_base, backoff_cap)

    async def _drop_client(self, client) -> None:
        try:
            await asyncio.wait_for(client.disconnect(), timeout=20)
        except Exception:
            pass

    async def _try_reconnect(self, report, backoff_base: float, backoff_cap: float) -> None:
        # Never swap the client under a running call: stop new calls, cancel the
        # running ones, then take the lock.
        self._rebuilding = True
        try:
            await self.abort_inflight()
            try:
                await asyncio.wait_for(self._api_lock.acquire(), timeout=30)
            except (asyncio.TimeoutError, TimeoutError):
                self._next_try_at = self._clock() + 10
                if report:
                    report("warning", f"بازسازی اتصال تلگرام عقب افتاد؛ یک فراخوانی هنوز تمام نشده ({self._lock_holder or 'نامشخص'})")
                return
            self._lock_holder = "reconnect"
            try:
                await self._try_reconnect_locked(report, backoff_base, backoff_cap)
            finally:
                self._lock_holder = ""
                self._api_lock.release()
        finally:
            self._rebuilding = False

    async def _try_reconnect_locked(self, report, backoff_base: float, backoff_cap: float) -> None:
        old = self._client
        assert self._creds is not None
        api_id, api_hash, proxy_url = self._creds
        self._attempts += 1
        if old is not None:
            await self._drop_client(old)
        fresh = None
        try:
            fresh = self._make_client(api_id, api_hash, proxy_url)
            await asyncio.wait_for(fresh.connect(), timeout=90)
            me = await asyncio.wait_for(fresh.get_me(), timeout=45)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if fresh is not None:
                await self._drop_client(fresh)
            if is_auth_lost(exc):
                self.note_auth_lost(exc, (lambda lvl, msg: report(lvl, msg)) if report else None)
                return
            delay = min(backoff_cap, backoff_base * (2 ** (self._attempts - 1)))
            self._retry_delay = delay
            self._next_try_at = self._clock() + delay
            self._last_error = type(exc).__name__
            self.detail = f"اتصال دوباره ناموفق: {type(exc).__name__}"
            if report:
                report("warning", f"تلاش برای اتصال دوباره به تلگرام ناموفق بود ({type(exc).__name__})؛ ادامه می‌دهم")
            return
        self._client = fresh
        self._bind_events(fresh)
        if me is None:
            # Connected fine, but Telegram no longer knows this session.
            self.state = "session_revoked"
            self.detail = "نشست تلگرام باطل شده است"
            self._reset_retry()
            if report:
                report("error", "نشست تلگرام باطل شده است؛ برای ادامه باید دوباره وارد شوید")
            return
        down_for = int(self._clock() - (self._down_since or self._clock()))
        self.state = "connected"
        self.detail = ""
        self._last_error = ""
        self._reset_retry()
        if report:
            report("info", f"ارتباط تلگرام دوباره برقرار شد (قطع بود: {_fa_duration(down_for)})")

    # -- login flow ----------------------------------------------------------
    async def request_code(self, phone: str) -> None:
        if self._client is None:
            raise RuntimeError("تلگرام پیکربندی نشده است")
        async with self._locked("send_code"):
            sent = await self._run(self._client.send_code_request(phone), CALL_TIMEOUT, "send_code")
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
            async with self._locked("sign_in"):
                await self._run(
                    self._client.sign_in(self._phone, code.strip(), phone_code_hash=self._hash), CALL_TIMEOUT, "sign_in"
                )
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
        async with self._locked("sign_in"):
            await self._run(self._client.sign_in(password=password), CALL_TIMEOUT, "sign_in")
        self.state = "connected"
        self.detail = ""

    async def logout(self) -> None:
        if self._client is None:
            self.state = "unconfigured"
            return
        async with self._locked("logout"):
            try:
                await self._run(self._client.log_out(), CALL_TIMEOUT, "logout")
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
            raise TelegramOffline("تلگرام متصل نیست")
        found = []
        client = self._client

        async def collect():
            async for dialog in client.iter_dialogs():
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

        async with self._locked("list_channels"):
            await self._run(collect(), LIST_TIMEOUT, "list_channels")
        return found


    async def resolve_entity(self, external_id: str) -> dict:
        if self._client is None or self.state != "connected":
            raise TelegramOffline("تلگرام متصل نیست")
        async with self._locked("resolve"):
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
            entity = await self._run(self._client.get_entity(lookup), CALL_TIMEOUT, "get_entity")
        except (PeerIdInvalidError, ValueError, TypeError):
            if ref.kind == "id" and not ref.value.startswith("-100") and ref.value.lstrip("-").isdigit():
                try:
                    entity = await self._run(
                        self._client.get_entity(int(f"-100{ref.value.lstrip('-')}")), CALL_TIMEOUT, "get_entity"
                    )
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
            raise TelegramOffline("تلگرام متصل نیست")
        client = self._client

        async def newest(entity):
            async for message in client.iter_messages(entity, limit=1):
                if message.action or not message.id:
                    continue
                return {"message_id": str(message.id), "timestamp": _ts(message)}
            return None

        async with self._locked("latest"):
            entity = await self._entity_unlocked(external_id)
            return await self._run(newest(entity), CALL_TIMEOUT, "latest")

    async def catchup(self, external_id: str, min_id: int, limit: int = 400) -> list[NormalizedPost]:
        if self._client is None or self.state != "connected":
            raise TelegramOffline("تلگرام متصل نیست")
        key = f"tg:{external_id}"
        if self._flood_active(key):
            return []
        posts: list[NormalizedPost] = []
        client = self._client

        async def collect(entity):
            async for message in client.iter_messages(entity, min_id=min_id, reverse=True):
                post = normalize_message(message, group_id=_group(message))
                if post:
                    posts.append(post)
                if len(posts) >= limit:
                    break

        try:
            async with self._locked("catchup"):
                entity = await self._entity_unlocked(external_id)
                await self._run(collect(entity), CATCHUP_TIMEOUT, "catchup")
        except Exception as exc:
            self._remember_flood(key, exc)
            raise
        return posts

    async def fetch_recent(self, external_id: str, limit: int) -> tuple[list[NormalizedPost], str | None]:
        if self._client is None or self.state != "connected":
            raise TelegramOffline("تلگرام متصل نیست")
        posts: list[NormalizedPost] = []
        client = self._client

        async def collect(entity):
            async for message in client.iter_messages(entity, limit=max(limit * 3, limit)):
                post = normalize_message(message, group_id=_group(message))
                if post:
                    posts.append(post)
                if len(posts) >= limit:
                    break

        async with self._locked("fetch_recent"):
            entity = await self._entity_unlocked(external_id)
            await self._run(collect(entity), LIST_TIMEOUT, "fetch_recent")
        posts.reverse()
        reason = "short_channel" if len(posts) < limit else None
        return posts, reason

    async def download(self, locator: dict, dest: Path, size: int | None = None) -> None:
        """Download one media part.

        The API lock is held only for the short metadata lookup. The transfer
        itself runs outside the lock with a deadline sized by the file, so a slow
        or dead media connection can neither block polling nor hang forever.
        """
        if self._client is None or self.state != "connected":
            raise TelegramOffline("تلگرام متصل نیست")
        dest.parent.mkdir(parents=True, exist_ok=True)
        async with self._locked("download_lookup"):
            client = self._client
            entity = await self._entity_unlocked(str(locator["channel_id"]))
            message = await self._run(
                client.get_messages(entity, ids=int(locator["message_id"])), CALL_TIMEOUT, "get_messages"
            )
        if message is None:
            raise RuntimeError("message_not_found")
        if getattr(message, "noforwards", False) or getattr(entity, "noforwards", False):
            raise ProtectedContent("protected_noforwards")
        if not size:
            size = getattr(getattr(message, "file", None), "size", None)
        written = await self._run(client.download_media(message, file=str(dest)), media_timeout(size), "download")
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


def _consume_result(task: asyncio.Task) -> None:
    """Retrieve the outcome of an abandoned call so asyncio does not log it as lost."""
    if not task.cancelled():
        task.exception()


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


def _fa_duration(seconds: int) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} ثانیه"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} دقیقه"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ساعت و {minutes} دقیقه" if minutes else f"{hours} ساعت"
