"""The Telegram link must heal itself after a network drop and must not hide a revoked session."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.domain import PRIORITY_LIVE
from app.telegram_link import TelegramLink, is_auth_lost, is_network_error

from tests.conftest import add_pair, text_post


class Net:
    """A switch for the fake network, shared by every fake client."""

    def __init__(self) -> None:
        self.down = False
        self.revoked = False
        self.clients: list["FakeClient"] = []
        self.connect_calls = 0


class FakeClient:
    def __init__(self, net: Net) -> None:
        self.net = net
        self.connected = False
        self.disconnects = 0
        net.clients.append(self)

    async def connect(self):
        self.net.connect_calls += 1
        if self.net.down:
            raise ConnectionError("Connection to Telegram failed 3 time(s)")
        self.connected = True

    async def disconnect(self):
        self.connected = False
        self.disconnects += 1

    def is_connected(self) -> bool:
        return self.connected

    async def is_user_authorized(self) -> bool:
        return not self.net.revoked

    async def get_me(self):
        return None if self.net.revoked else object()

    def on(self, _event):
        return lambda handler: handler

    def drop(self) -> None:
        """What Telethon does after it gave up reconnecting: socket gone, object alive."""
        self.connected = False


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def make_link(tmp_path, net, clock):
    return TelegramLink(
        tmp_path / "telegram.session",
        client_factory=lambda *_args: FakeClient(net),
        clock=clock,
    )


def open_link(link):
    asyncio.run(link.open(12345, "0" * 32, use_ipv6=False, proxy_url=""))


def step(link, clock, seconds=0.0, reports=None, **kwargs):
    clock.advance(seconds)
    sink = reports if reports is not None else []
    asyncio.run(
        link.supervise_once(report=lambda level, message: sink.append((level, message)), **kwargs)
    )
    return sink


def test_state_is_live_not_a_stale_flag(tmp_path):
    net, clock = Net(), Clock()
    link = make_link(tmp_path, net, clock)
    open_link(link)
    assert link.state == "connected"
    assert link.banner() is None
    net.clients[-1].drop()
    assert link.state == "reconnecting"
    banner = link.banner()
    assert banner["kind"] == "temporary"
    assert "نیازی به ورود دوباره نیست" in banner["text"]


def test_network_drop_recovers_by_itself_with_backoff(tmp_path):
    net, clock = Net(), Clock()
    link = make_link(tmp_path, net, clock)
    open_link(link)
    first = net.clients[-1]
    net.down = True
    first.drop()
    reports: list = []

    step(link, clock, reports=reports)  # attempt 1 fails, next in 5s
    assert net.connect_calls == 2 and link.state == "reconnecting"
    step(link, clock, 2, reports=reports)  # too early: no new attempt
    assert net.connect_calls == 2
    step(link, clock, 3.5, reports=reports)  # attempt 2 fails, next in 10s
    assert net.connect_calls == 3
    step(link, clock, 9, reports=reports)
    assert net.connect_calls == 3
    step(link, clock, 1.5, reports=reports)  # attempt 3 fails, next in 20s
    assert net.connect_calls == 4
    assert link.connection_info()["attempts"] == 3

    net.down = False  # network is back
    step(link, clock, 21, reports=reports)
    assert link.state == "connected"
    assert link.banner() is None
    assert net.clients[-1] is not first and net.clients[-1].connected
    assert link.connection_info()["attempts"] == 0
    levels = [level for level, _ in reports]
    assert levels[0] == "warning" and levels[-1] == "info"
    assert any("دوباره برقرار شد" in message for _, message in reports)
    # once healthy again nothing else happens
    calls = net.connect_calls
    step(link, clock, 60)
    assert net.connect_calls == calls


def test_backoff_is_capped_and_never_gives_up(tmp_path):
    net, clock = Net(), Clock()
    link = make_link(tmp_path, net, clock)
    open_link(link)
    net.down = True
    net.clients[-1].drop()
    delays = []
    for _ in range(12):
        step(link, clock)
        delays.append(link.connection_info()["retry_in"])
        clock.advance(link.connection_info()["retry_in"] + 0.1)
    assert delays[:4] == [5, 10, 20, 40]
    assert max(delays) == 300 and delays[-1] == 300
    assert link.state == "reconnecting"  # still trying, never "gave up"
    net.down = False
    step(link, clock)
    assert link.state == "connected"


def test_first_connect_failure_at_boot_is_retried(tmp_path):
    net, clock = Net(), Clock()
    net.down = True
    link = make_link(tmp_path, net, clock)
    open_link(link)
    assert link.state == "error"
    net.down = False
    step(link, clock)
    assert link.state == "connected"


def test_revoked_session_stops_retrying_and_says_so(tmp_path):
    net, clock = Net(), Clock()
    link = make_link(tmp_path, net, clock)
    open_link(link)
    net.clients[-1].drop()
    net.revoked = True  # Telegram answers, but no longer knows this session
    reports = step(link, clock)
    assert link.state == "session_revoked"
    banner = link.banner()
    assert banner["kind"] == "revoked" and banner["href"] == "/settings"
    assert any(level == "error" and "باطل" in message for level, message in reports)
    calls = net.connect_calls
    step(link, clock, 600)
    step(link, clock, 600)
    assert net.connect_calls == calls  # no retry loop against a dead session


def test_auth_error_from_an_api_call_marks_session_revoked(tmp_path):
    class SessionRevokedError(Exception):
        pass

    net, clock = Net(), Clock()
    link = make_link(tmp_path, net, clock)
    open_link(link)
    assert is_auth_lost(SessionRevokedError())
    assert not is_auth_lost(ConnectionError("x"))
    assert is_network_error(ConnectionError("Cannot send requests while disconnected"))
    link.note_auth_lost(SessionRevokedError())
    assert link.state == "session_revoked"
    assert link.banner()["kind"] == "revoked"


def test_watchdog_rebuilds_a_connection_that_looks_open_but_is_silent(tmp_path):
    net, clock = Net(), Clock()
    link = make_link(tmp_path, net, clock)
    open_link(link)
    old = net.clients[-1]
    link.mark_poll_ok()
    reports = step(link, clock, 100, stale_after=180)  # recent enough
    assert net.clients[-1] is old
    reports = step(link, clock, 200, reports=reports, stale_after=180)  # 300s silent
    assert net.clients[-1] is not old and old.disconnects >= 1
    assert link.state == "connected"
    assert any("جواب نداده" in message for _, message in reports)
    # polls keep arriving: no further rebuilds
    link.mark_poll_ok()
    fresh = net.clients[-1]
    step(link, clock, 100, stale_after=180)
    assert net.clients[-1] is fresh


def test_watchdog_ignores_silence_when_nothing_needs_polling(tmp_path):
    net, clock = Net(), Clock()
    link = make_link(tmp_path, net, clock)
    open_link(link)
    old = net.clients[-1]
    step(link, clock, 1000, needs_poll=lambda: False, stale_after=180)
    assert net.clients[-1] is old


def test_repeated_errors_are_debounced_in_the_health_log(repo, clock):
    for _ in range(5):
        repo.health("error", "telegram", "-100: Cannot send requests while disconnected")
        clock.advance(30)
    assert len(repo.list_health()) == 1
    clock.advance(Repository_window(repo))
    repo.health("error", "telegram", "-100: Cannot send requests while disconnected")
    rows = repo.list_health()
    assert len(rows) == 2
    assert "تکرار شده" in rows[0]["message"]
    # info events and different messages are never swallowed
    repo.health("info", "engine", "start")
    repo.health("info", "engine", "start")
    repo.health("error", "telegram", "another problem")
    assert len(repo.list_health()) == 5


def Repository_window(repo):
    return repo.HEALTH_DEDUPE_SECONDS + 1


def test_deferred_job_keeps_its_retries(repo, clock):
    add_pair(repo)
    repo.ingest(text_post(1, 1), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    job = repo.claim_next()
    assert repo.defer_job(job["id"], 30)
    assert repo.claim_next() is None
    clock.advance(31)
    again = repo.claim_next()
    assert again["id"] == job["id"] and int(again["attempts"]) == 0


class StubEngine:
    def __init__(self, tg):
        self.tg = tg
        self.wa = None

    async def stop(self):
        return None

    def status(self):
        return {
            "telegram": self.tg.state,
            "telegram_detail": self.tg.detail,
            "telegram_connection": self.tg.connection_info(),
            "banner": self.tg.banner(),
            "telegram_phone": "",
            "telegram_ipv6": False,
            "whatsapp": "stopped",
            "whatsapp_detail": "",
            "whatsapp_backend": "wajs",
            "queue": {},
            "rss_python_mb": 0,
            "rss_browser_mb": 0,
            "rss_total_mb": 0,
            "uptime_seconds": 1,
        }


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PANEL_PASSWORD", "test-password-123")
    monkeypatch.setenv("COPIER_DISABLE_ENGINE", "1")
    monkeypatch.setenv("PANEL_HOST", "127.0.0.1")
    from app.main import create_app

    app = create_app(start_engine=False)
    with TestClient(app) as client:
        yield client


def test_panel_shows_live_state_and_the_right_banner(panel, tmp_path):
    net, clock = Net(), Clock()
    link = make_link(tmp_path / "tg", net, clock)
    open_link(link)
    panel.app.state.engine = StubEngine(link)
    assert panel.post("/login", data={"password": "test-password-123"}, follow_redirects=False).status_code == 303

    assert panel.get("/healthz").json()["telegram"] == "connected"
    assert "tg-banner" in panel.get("/").text
    assert panel.get("/api/status").json()["banner"] is None

    net.clients[-1].drop()  # temporary network drop
    assert panel.get("/healthz").json()["telegram"] == "reconnecting"
    page = panel.get("/")
    assert "banner-temporary" in page.text and "نیازی به ورود دوباره نیست" in page.text
    assert "قطع موقت" in page.text
    status = panel.get("/api/status").json()
    assert status["banner"]["kind"] == "temporary" and status["telegram"] == "reconnecting"

    net.revoked = True  # session revoked on the phone
    step(link, clock)
    assert panel.get("/healthz").json()["telegram"] == "session_revoked"
    page = panel.get("/settings")  # persistent: every page shows it
    assert "banner-revoked" in page.text and "ورود دوباره به تلگرام" in page.text
    assert panel.get("/api/status").json()["banner"]["kind"] == "revoked"


def test_api_calls_while_offline_raise_a_quiet_offline_error(tmp_path):
    from app.telegram_link import TelegramOffline

    net, clock = Net(), Clock()
    link = make_link(tmp_path, net, clock)
    open_link(link)
    net.clients[-1].drop()
    with pytest.raises(TelegramOffline):
        asyncio.run(link.latest("-1001"))
    assert issubclass(TelegramOffline, RuntimeError)
