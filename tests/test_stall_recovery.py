"""Stall protection: no Telegram or WhatsApp call may hang the copier, and a
"connected" link that moves nothing is detected, shown in red and repaired."""

import asyncio
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from telethon.tl.types import Channel, ChatPhotoEmpty

import app.engine as engine_mod
import app.telegram_link as tl
from app.domain import PRIORITY_LIVE
from app.engine import Engine
from app.telegram_link import (
    TelegramBusy,
    TelegramCallAborted,
    TelegramLink,
    TelegramOffline,
    TelegramTimeout,
    is_network_error,
    media_timeout,
)

from tests.conftest import add_pair, text_post

SOURCE = "-1001234"


class Net:
    def __init__(self) -> None:
        self.hang_history = False
        self.hang_download = False
        self.clients: list["HangClient"] = []


class HangClient:
    """A Telethon look-alike whose requests can hang the way a dead socket does.

    disconnect() cancels pending requests exactly like Telethon's MTProtoSender."""

    def __init__(self, net: Net) -> None:
        self.net = net
        self.connected = False
        self.disconnects = 0
        self.pending: set[asyncio.Future] = set()
        net.clients.append(self)

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False
        self.disconnects += 1
        for fut in list(self.pending):
            fut.cancel()

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return True

    async def get_me(self):
        return object()

    def on(self, _event):
        return lambda handler: handler

    async def _request(self, hang: bool):
        if not hang:
            return None
        fut = asyncio.get_running_loop().create_future()
        self.pending.add(fut)
        try:
            return await fut
        finally:
            self.pending.discard(fut)

    async def get_entity(self, _lookup):
        return Channel(id=1234, title="src", photo=ChatPhotoEmpty(), date=None, broadcast=True, access_hash=1)

    def iter_messages(self, _entity, **_kwargs):
        async def gen():
            await self._request(self.net.hang_history)
            for item in []:
                yield item

        return gen()

    async def get_messages(self, _entity, ids):
        class Msg:
            id = ids
            noforwards = False
            file = None

        return Msg()

    async def download_media(self, _message, file):
        await self._request(self.net.hang_download)
        Path(file).write_bytes(b"data")
        return file


class Clock:
    def __init__(self) -> None:
        self.t = 2_000_000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def make_link(tmp_path, net, clock=None):
    return TelegramLink(
        tmp_path / "telegram.session",
        client_factory=lambda *_args: HangClient(net),
        clock=clock or time.time,
    )


async def opened(link):
    await link.open(12345, "0" * 32, use_ipv6=False, proxy_url="")
    assert link.state == "connected"
    return link


@pytest.fixture
def fast_media(monkeypatch):
    monkeypatch.setattr(tl, "MEDIA_MIN_SECONDS", 0.3)
    monkeypatch.setattr(tl, "MEDIA_BYTES_PER_SECOND", 1e12)


def test_media_timeout_is_sized_by_file():
    assert media_timeout(0) > 90
    assert media_timeout(50 * 1024 * 1024) > media_timeout(1024 * 1024)
    assert media_timeout(10**12) == tl.MEDIA_MAX_SECONDS


def test_hung_download_times_out_and_never_blocks_polling(tmp_path, fast_media):
    async def main():
        net = Net()
        link = await opened(make_link(tmp_path, net))
        net.hang_download = True
        download = asyncio.create_task(link.download({"channel_id": SOURCE, "message_id": 5}, tmp_path / "m" / "p.bin"))
        await asyncio.sleep(0.05)
        # the transfer runs outside the API lock: a poll goes through immediately
        assert await asyncio.wait_for(link.catchup(SOURCE, 0), timeout=1) == []
        with pytest.raises(TelegramTimeout):
            await asyncio.wait_for(download, timeout=3)
        assert not link._api_lock.locked() and link.inflight_count() == 0
        assert is_network_error(TelegramTimeout("x"))

    asyncio.run(main())


def test_request_cancelled_by_a_disconnect_is_an_error_not_a_silent_cancel(tmp_path):
    async def main():
        net = Net()
        link = await opened(make_link(tmp_path, net))
        net.hang_history = True
        poll = asyncio.create_task(link.catchup(SOURCE, 0))
        await asyncio.sleep(0.05)
        await net.clients[-1].disconnect()  # what Telethon does to pending requests
        with pytest.raises(TelegramCallAborted) as info:
            await poll
        assert isinstance(info.value, ConnectionError)  # the poller logs it and keeps going
        assert not poll.cancelled()
        assert not link._api_lock.locked()

    asyncio.run(main())


def test_watchdog_cancels_the_inflight_call_before_rebuilding(tmp_path):
    async def main():
        net, clock = Net(), Clock()
        link = await opened(make_link(tmp_path, net, clock))
        old = net.clients[-1]
        net.hang_history = True
        poll = asyncio.create_task(link.catchup(SOURCE, 0))
        await asyncio.sleep(0.05)
        assert link._api_lock.locked()
        net.hang_history = False
        clock.advance(500)
        reports = []
        await asyncio.wait_for(
            link.supervise_once(report=lambda lvl, msg: reports.append(msg), stale_after=180), timeout=5
        )
        with pytest.raises(TelegramCallAborted):
            await poll
        assert net.clients[-1] is not old and old.disconnects >= 1
        assert link.state == "connected" and not link._api_lock.locked()
        assert await link.catchup(SOURCE, 0) == []  # the fresh client answers

    asyncio.run(main())


def test_no_new_call_can_jump_ahead_of_a_rebuild(tmp_path):
    async def main():
        net = Net()
        link = await opened(make_link(tmp_path, net))
        link._rebuilding = True
        with pytest.raises(TelegramBusy):
            await asyncio.wait_for(link.catchup(SOURCE, 0), timeout=1)
        link._rebuilding = False
        assert await link.catchup(SOURCE, 0) == []

    asyncio.run(main())


def test_waiting_for_the_api_lock_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(tl, "LOCK_TIMEOUT", 0.1)

    async def main():
        net = Net()
        link = await opened(make_link(tmp_path, net))
        await link._api_lock.acquire()
        with pytest.raises(TelegramBusy):
            await asyncio.wait_for(link.catchup(SOURCE, 0), timeout=2)
        assert issubclass(TelegramBusy, TelegramOffline)
        link._api_lock.release()
        assert await link.catchup(SOURCE, 0) == []

    asyncio.run(main())


# -- engine ---------------------------------------------------------------------


class FakeWA:
    name = "wajs"

    def __init__(self, state="connected"):
        self.state = state
        self.detail = ""
        self.sent: list = []
        self.refreshes = 0
        self.restarts = 0
        self.send_result = None
        self.hang = False

    async def refresh(self):
        self.refreshes += 1

    async def resolve_channel(self, ref):
        return {"ok": True, "jid": ref}

    async def send_text(self, jid, text):
        if self.hang:
            await asyncio.sleep(3600)
        self.sent.append((jid, text))
        return self.send_result or {"ok": True, "id": f"wa-{len(self.sent)}"}

    async def send_file(self, jid, payload):
        return await self.send_text(jid, payload.get("caption"))

    def uptime(self):
        return 10**6

    async def restart(self):
        self.restarts += 1

    async def stop(self):
        return None


class StubTG:
    def __init__(self, state="connected"):
        self.state = state
        self.detail = ""
        self.last_poll_ok = 0.0
        self.aborts = 0
        self.download_error = None

    def banner(self):
        return None

    def connection_info(self):
        return {"down_seconds": 0}

    def inflight_count(self):
        return 0

    async def abort_inflight(self, wait=10.0):
        self.aborts += 1
        return 0

    async def download(self, locator, dest, size=None):
        raise self.download_error

    async def close(self):
        return None

    def mark_poll_ok(self):
        self.last_poll_ok = time.time()


def make_engine(repo, tmp_path, monkeypatch):
    engine = Engine(repo, tmp_path, tmp_path, headless=True, no_sandbox=True)
    monkeypatch.setattr(engine.media_server, "stop", lambda: None)

    async def fast_pause(_seconds):
        await asyncio.sleep(0)

    engine._pause = fast_pause
    engine._next_send_at = 0.0
    return engine


def job_row(repo, job_id):
    with repo._tx() as conn:
        return dict(conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


def one_job(repo, kind="text"):
    add_pair(repo, source=SOURCE)
    repo.ingest(text_post(7, 1, channel=SOURCE, kind=kind), priority=PRIORITY_LIVE, limit_bytes=10**9, origin="live")
    with repo._tx() as conn:
        return int(conn.execute("SELECT id FROM jobs ORDER BY id DESC LIMIT 1").fetchone()["id"])


def test_sender_waits_for_whatsapp_without_burning_retries(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    job_id = one_job(repo)
    engine.wa = FakeWA(state="qr")

    async def main():
        for _ in range(5):
            await engine._sender_step()
        row = job_row(repo, job_id)
        assert row["status"] == "queued" and int(row["attempts"]) == 0
        engine.wa.state = "connected"  # QR scanned
        await engine._sender_step()
        assert job_row(repo, job_id)["status"] == "sent"
        assert engine.wa.refreshes == 1  # the page was checked live before sending

    asyncio.run(main())


def test_whatsapp_dropping_mid_send_defers_the_job(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    job_id = one_job(repo)
    engine.wa = FakeWA()
    engine.wa.send_result = {"ok": False, "error": "whatsapp_not_connected"}
    asyncio.run(engine._sender_step())
    row = job_row(repo, job_id)
    assert row["status"] == "retry" and int(row["attempts"]) == 0


def test_hung_whatsapp_send_times_out_and_the_sender_moves_on(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "WA_TEXT_TIMEOUT", 0.1)
    engine = make_engine(repo, tmp_path, monkeypatch)
    job_id = one_job(repo)
    engine.wa = FakeWA()
    engine.wa.hang = True
    asyncio.run(asyncio.wait_for(engine._sender_step(), timeout=5))
    row = job_row(repo, job_id)
    assert row["status"] == "retry" and int(row["attempts"]) == 1
    assert "timeout" in row["last_error"]
    assert engine._current_job is None


def test_download_aborted_by_a_reconnect_keeps_the_retries(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    job_id = one_job(repo, kind="image")
    engine.wa = FakeWA()
    engine.tg = StubTG()
    engine.tg.download_error = TelegramCallAborted("download: call cancelled")
    asyncio.run(engine._sender_step())
    row = job_row(repo, job_id)
    assert row["status"] == "retry" and int(row["attempts"]) == 0
    engine.tg.download_error = ConnectionError("Cannot send requests while disconnected")
    repo.release_stuck_sending(10**12)  # make it ready again
    with repo._tx() as conn:
        conn.execute("UPDATE jobs SET status='queued', next_attempt_at=0")
    asyncio.run(engine._sender_step())
    assert int(job_row(repo, job_id)["attempts"]) == 0


def test_poller_survives_a_cancelled_request(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    settings = dict(engine.settings())
    settings["poll_interval_seconds"] = 0.01
    engine.settings = lambda: settings
    calls = []

    async def sync():
        calls.append(1)
        if len(calls) == 1:
            raise asyncio.CancelledError()  # what a disconnect did to Telethon requests

    engine._sync_sources = sync

    async def main():
        task = asyncio.create_task(engine._poller())
        await asyncio.sleep(0.2)
        assert not task.done() and len(calls) >= 3
        engine._stop.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(main())


def test_guardian_releases_orphaned_sending_jobs_independently(repo, clock, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    job_id = one_job(repo)
    assert repo.claim_next()["id"] == job_id
    clock.advance(120)
    engine._current_job = {"id": job_id, "started": time.time(), "deadline": time.time() + 100}
    asyncio.run(engine.guard_once())
    assert job_row(repo, job_id)["status"] == "sending"  # the sender is on it
    engine._current_job = None
    asyncio.run(engine.guard_once())
    row = job_row(repo, job_id)
    assert row["status"] == "queued" and int(row["attempts"]) == 0


def test_guardian_restarts_a_dead_worker(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)

    async def main():
        async def died():
            raise RuntimeError("boom")

        dead = asyncio.create_task(died())
        await asyncio.sleep(0)
        engine._named["backfill"] = dead
        engine._tasks.append(dead)
        await engine.guard_once()
        fresh = engine._named["backfill"]
        assert fresh is not dead and not fresh.done()
        assert any("backfill" in row["message"] for row in repo.list_health())
        engine._stop.set()
        fresh.cancel()
        await asyncio.wait({fresh}, timeout=3)

    asyncio.run(main())


def test_poll_stall_shows_red_restarts_poller_then_self_restarts(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    add_pair(repo, source=SOURCE)
    engine.tg = StubTG()
    engine.wa = FakeWA()
    engine.started_at = time.time() - 1000  # nothing polled for 16 minutes
    exits = []
    engine._exit = exits.append

    async def main():
        report = engine.health_report()
        assert not report["ok"] and report["problems"][0]["code"] == "poll_stalled"
        banner = engine.banner()
        assert banner["kind"] == "stall" and "تلگرام" in banner["text"]
        await engine.guard_once()  # step 1: cancel calls, restart the poller
        assert engine.tg.aborts == 1 and "poller" in engine._named
        assert engine._poll_recovery_at is not None and not exits
        engine._poll_recovery_at -= engine.poll_stall_after() + 1
        await engine.guard_once()  # step 2: still stalled -> controlled self-restart
        await asyncio.wait_for(engine._exit_task, timeout=10)
        assert exits == [75]
        assert json.loads(engine.self_restart_marker.read_text())["at"] > 0

    asyncio.run(main())
    # a second stall right after does not loop restarts
    again = make_engine(repo, tmp_path, monkeypatch)
    again.tg = StubTG()
    again.wa = FakeWA()
    again._exit = exits.append
    asyncio.run(again._self_restart("test"))
    assert again._exit_task is None and exits == [75]


def test_poll_recovers_clears_the_banner(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    add_pair(repo, source=SOURCE)
    engine.tg = StubTG()
    engine.wa = FakeWA()
    engine.started_at = time.time() - 1000
    assert not engine.health_report()["ok"]
    engine.tg.mark_poll_ok()
    assert engine.health_report()["ok"] and engine.banner() is None


def test_send_stall_is_detected_and_the_sender_restarted(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    one_job(repo)
    engine.tg = StubTG()
    engine.tg.mark_poll_ok()
    engine.wa = FakeWA()
    engine._last_progress = time.time() - 700

    async def main():
        async def stuck():
            await asyncio.sleep(3600)

        engine._named["sender"] = asyncio.create_task(stuck())
        report = engine.health_report()
        assert [p["code"] for p in report["problems"]] == ["send_stalled"]
        assert engine.banner()["kind"] == "stall"
        old = engine._named["sender"]
        await engine.guard_once()
        assert old.cancelled() and engine._named["sender"] is not old
        engine._stop.set()
        await asyncio.wait({engine._named["sender"]}, timeout=3)

    asyncio.run(main())


def test_long_running_job_within_its_budget_is_not_a_stall(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    one_job(repo)
    engine.tg = StubTG()
    engine.tg.mark_poll_ok()
    engine.wa = FakeWA()
    engine._last_progress = time.time() - 700
    engine._current_job = {"id": 1, "started": time.time() - 700, "deadline": time.time() + 300}
    assert engine.health_report()["ok"]


def test_whatsapp_down_with_backlog_is_red(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    one_job(repo)
    engine.tg = StubTG()
    engine.tg.mark_poll_ok()
    engine.wa = FakeWA(state="qr")
    engine.health_report()
    engine._wa_down_since = time.time() - 400
    banner = engine.banner()
    assert banner["kind"] == "stall" and banner["href"] == "/settings"


def test_browser_is_not_idle_restarted_while_a_backlog_waits(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    job_id = one_job(repo)
    engine.wa = FakeWA()
    asyncio.run(engine._maybe_restart_browser())
    assert engine.wa.restarts == 0
    with repo._tx() as conn:
        conn.execute("UPDATE jobs SET status='sent' WHERE id=?", (job_id,))
    asyncio.run(engine._maybe_restart_browser())
    assert engine.wa.restarts == 1


class ReportEngine:
    def __init__(self, ok):
        self.tg = StubTG()
        self.wa = None
        self.ok = ok

    async def stop(self):
        return None

    def health_report(self):
        problems = [] if self.ok else [{"code": "poll_stalled", "seconds": 900, "telegram": "connected"}]
        return {
            "ok": self.ok,
            "problems": problems,
            "last_poll_age_seconds": 900,
            "backlog": {"pending": 3, "ready": 1},
            "sender_idle_seconds": 1,
        }

    def banner(self, report=None):
        return None if self.ok else {"kind": "stall", "text": "هشدار", "href": "", "link": ""}

    def status(self):
        return {
            "telegram": "connected",
            "telegram_detail": "",
            "telegram_connection": {},
            "banner": self.banner(),
            "telegram_phone": "",
            "telegram_ipv6": False,
            "whatsapp": "connected",
            "whatsapp_detail": "",
            "whatsapp_backend": "wajs",
            "queue": {},
            "rss_python_mb": 0,
            "rss_browser_mb": 0,
            "rss_total_mb": 0,
            "uptime_seconds": 1,
        }


def test_healthz_is_503_when_work_stopped_flowing(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PANEL_PASSWORD", "test-password-123")
    monkeypatch.setenv("COPIER_DISABLE_ENGINE", "1")
    monkeypatch.setenv("PANEL_HOST", "127.0.0.1")
    from app.main import create_app

    app = create_app(start_engine=False)
    with TestClient(app) as client:
        app.state.engine = ReportEngine(ok=True)
        good = client.get("/healthz")
        assert good.status_code == 200 and good.json()["ok"] is True
        app.state.engine = ReportEngine(ok=False)
        bad = client.get("/healthz")
        assert bad.status_code == 503
        body = bad.json()
        assert body["ok"] is False and body["problems"] == ["poll_stalled"] and body["banner"]
        assert client.post("/login", data={"password": "test-password-123"}, follow_redirects=False).status_code == 303
        assert "banner-stall" in client.get("/").text


def test_broken_whatsapp_page_gets_a_fresh_browser_but_qr_waits_for_the_user(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    engine.wa = FakeWA(state="qr")
    engine._wa_down_since = time.time() - 700
    asyncio.run(engine.guard_once())
    assert engine.wa.restarts == 0  # a QR needs the user, not a restart
    engine.wa.state = "disconnected"
    engine._wa_down_since = time.time() - 700
    asyncio.run(engine.guard_once())
    assert engine.wa.restarts == 1
    asyncio.run(engine.guard_once())
    assert engine.wa.restarts == 1  # rate limited
