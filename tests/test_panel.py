import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.backup import create_backup


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PANEL_PASSWORD", "test-password-123")
    monkeypatch.setenv("COPIER_DISABLE_ENGINE", "1")
    monkeypatch.setenv("PANEL_HOST", "127.0.0.1")
    from app.main import create_app

    app = create_app(start_engine=False)
    with TestClient(app) as test_client:
        yield test_client


def _login(client):
    response = client.post("/login", data={"password": "test-password-123"}, follow_redirects=False)
    assert response.status_code == 303
    page = client.get("/")
    assert page.status_code == 200
    token = page.text.split('name="csrf-token" content="', 1)[1].split('"', 1)[0]
    assert token
    return token


def test_login_csrf_and_route_crud(client):
    assert client.get("/healthz").json()["ok"] is True
    blocked = client.get("/routes", follow_redirects=False)
    assert blocked.status_code == 303
    assert client.post("/login", data={"password": "wrong"}, follow_redirects=False).status_code == 401
    csrf = _login(client)
    denied = client.post("/channels", data={"platform": "telegram", "external_id": "1", "role": "source"})
    assert denied.status_code == 403
    created = client.post(
        "/channels",
        data={"csrf": csrf, "platform": "telegram", "external_id": "101", "title": "منبع", "role": "source"},
        follow_redirects=False,
    )
    assert created.status_code == 303
    client.post(
        "/channels",
        data={"csrf": csrf, "platform": "whatsapp", "external_id": "abc@newsletter", "title": "مقصد", "role": "destination"},
        follow_redirects=False,
    )
    page = client.get("/routes")
    assert "منبع" in page.text and "مقصد" in page.text
    source = client.app.state.repo.list_channels()
    by_platform = {item["platform"]: item["id"] for item in source}
    made = client.post(
        "/routes",
        data={
            "csrf": csrf,
            "name": "صبح",
            "source_id": by_platform["telegram"],
            "dest_id": by_platform["whatsapp"],
            "backfill_count": "10",
            "enabled": "on",
        },
        follow_redirects=False,
    )
    assert made.status_code == 303
    routes = client.app.state.repo.list_routes()
    assert routes[0]["name"] == "صبح"
    assert routes[0]["backfill_status"] == "pending"
    client.post(f"/routes/{routes[0]['id']}/toggle", data={"csrf": csrf, "enabled": "0"}, follow_redirects=False)
    assert client.app.state.repo.get_route(routes[0]["id"])["enabled"] == 0
    same = client.post(
        "/routes",
        data={
            "csrf": csrf,
            "name": "حلقه",
            "source_id": by_platform["whatsapp"],
            "dest_id": by_platform["whatsapp"],
            "backfill_count": "0",
        },
        follow_redirects=False,
    )
    assert same.status_code == 303
    assert len(client.app.state.repo.list_routes()) == 1


def test_create_route_requires_explicit_destination_and_can_change_it(client):
    csrf = _login(client)
    client.post(
        "/channels",
        data={"csrf": csrf, "platform": "telegram", "external_id": "@EcoGoldSrc", "title": "اکوگلد", "role": "source"},
        follow_redirects=False,
    )
    client.post(
        "/channels",
        data={"csrf": csrf, "platform": "whatsapp", "external_id": "first@newsletter", "title": "توییتر فارسی", "role": "destination"},
        follow_redirects=False,
    )
    client.post(
        "/channels",
        data={"csrf": csrf, "platform": "whatsapp", "external_id": "0029Vb9eDkH2kNFxtl6IZp0x", "title": "نرخ لحظه ای طلا و دلار", "role": "destination"},
        follow_redirects=False,
    )
    page = client.get("/routes")
    assert page.status_code == 200
    assert "مقصد واتساپ را انتخاب کنید" in page.text
    assert 'name="dest_id"' in page.text
    channels = {item["title"]: item for item in client.app.state.repo.list_channels()}
    # Missing dest must not silently pick the first WhatsApp channel.
    missing = client.post(
        "/routes",
        data={
            "csrf": csrf,
            "name": "دلار طلا",
            "source_id": channels["اکوگلد"]["id"],
            "dest_id": "",
            "backfill_count": "0",
            "enabled": "on",
        },
        follow_redirects=True,
    )
    assert missing.status_code == 200
    assert "مقصد واتساپ را انتخاب کنید" in missing.text
    assert client.app.state.repo.list_routes() == []
    created = client.post(
        "/routes",
        data={
            "csrf": csrf,
            "name": "دلار طلا",
            "source_id": channels["اکوگلد"]["id"],
            "dest_id": channels["توییتر فارسی"]["id"],
            "backfill_count": "0",
            "enabled": "on",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    route = client.app.state.repo.list_routes()[0]
    assert route["dest_channel_id"] == channels["توییتر فارسی"]["id"]
    updated = client.post(
        f"/routes/{route['id']}/destination",
        data={"csrf": csrf, "dest_id": channels["نرخ لحظه ای طلا و دلار"]["id"]},
        follow_redirects=True,
    )
    assert updated.status_code == 200
    again = client.app.state.repo.get_route(route["id"])
    assert again["dest_channel_id"] == channels["نرخ لحظه ای طلا و دلار"]["id"]
    assert "ذخیره مقصد" in updated.text


def test_settings_ipv4_default_and_backup(client, tmp_path):
    csrf = _login(client)
    saved = client.post(
        "/settings",
        data={
            "csrf": csrf,
            "poll_interval_seconds": "45",
            "max_retries": "4",
            "retry_base_seconds": "5",
            "retry_max_seconds": "300",
            "media_size_limit_mb": "16",
            "send_interval_seconds": "12",
            "browser_restart_minutes": "45",
            "memory_restart_mb": "1400",
            "whatsapp_backend": "wajs",
            "sidecar_url": "http://127.0.0.1:3100",
            "telegram_proxy": "",
            "whatsapp_proxy": "",
            "telegram_api_id": "12345",
            "telegram_api_hash": "hashvalue123",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    settings = client.app.state.repo.all_settings()
    assert settings["poll_interval_seconds"] == "45"
    assert settings["send_interval_seconds"] == "12"
    assert settings.get("telegram_use_ipv6", "0") in {"0", "false", ""}
    page = client.get("/settings")
    assert "hashvalue123" not in page.text
    bad_proxy = client.post(
        "/settings",
        data={"csrf": csrf, "telegram_proxy": "ftp://nope", "poll_interval_seconds": "45",
              "max_retries": "4", "retry_base_seconds": "5", "retry_max_seconds": "300",
              "media_size_limit_mb": "16", "send_interval_seconds": "12",
              "browser_restart_minutes": "45", "memory_restart_mb": "1400",
              "whatsapp_backend": "wajs", "sidecar_url": "http://127.0.0.1:3100"},
        follow_redirects=False,
    )
    assert bad_proxy.status_code == 303
    follow = client.get("/settings")
    assert "socks5" in follow.text or "پروکسی" in follow.text
    response = client.post("/backup", data={"csrf": csrf})
    assert response.status_code == 200
    assert response.content[:2] == b"PK"


def test_login_lockout(client):
    for _ in range(5):
        client.post("/login", data={"password": "nope-nope-nope"}, follow_redirects=False)
    locked = client.post("/login", data={"password": "test-password-123"}, follow_redirects=False)
    assert locked.status_code == 429


def test_ipv6_toggle_can_be_enabled(client):
    csrf = _login(client)
    client.post(
        "/settings",
        data={
            "csrf": csrf,
            "telegram_use_ipv6": "on",
            "poll_interval_seconds": "30",
            "max_retries": "5",
            "retry_base_seconds": "5",
            "retry_max_seconds": "300",
            "media_size_limit_mb": "16",
            "send_interval_seconds": "10",
            "browser_restart_minutes": "45",
            "memory_restart_mb": "1400",
            "whatsapp_backend": "wajs",
            "sidecar_url": "http://127.0.0.1:3100",
        },
        follow_redirects=False,
    )
    assert client.app.state.repo.get_setting("telegram_use_ipv6") == "1"


def test_channel_urls_are_normalized(client):
    csrf = _login(client)
    tg = client.post(
        "/channels",
        data={
            "csrf": csrf,
            "platform": "telegram",
            "external_id": "https://t.me/s/OfficialPersiaTwiter",
            "title": "توییتر",
            "role": "source",
        },
        follow_redirects=False,
    )
    assert tg.status_code == 303
    wa = client.post(
        "/channels",
        data={
            "csrf": csrf,
            "platform": "whatsapp",
            "external_id": "https://whatsapp.com/channel/0029Vawk7VzCsU9LDr4Fpr0m",
            "title": "مقصد",
            "role": "destination",
        },
        follow_redirects=False,
    )
    assert wa.status_code == 303
    channels = {item["platform"]: item for item in client.app.state.repo.list_channels()}
    assert channels["telegram"]["external_id"] == "OfficialPersiaTwiter"
    assert channels["telegram"]["username"] == "OfficialPersiaTwiter"
    assert channels["whatsapp"]["external_id"] == "0029Vawk7VzCsU9LDr4Fpr0m"
    bad = client.post(
        "/channels",
        data={
            "csrf": csrf,
            "platform": "telegram",
            "external_id": "https://t.me/+PrivateInvite",
            "role": "source",
        },
        follow_redirects=True,
    )
    assert bad.status_code == 200
    assert "خصوصی" in bad.text


def test_route_cleanup_settings_roundtrip(client):
    csrf = _login(client)
    client.post(
        "/channels",
        data={"csrf": csrf, "platform": "telegram", "external_id": "@OfficialPersiaTwiter", "title": "منبع", "role": "source"},
        follow_redirects=False,
    )
    client.post(
        "/channels",
        data={"csrf": csrf, "platform": "whatsapp", "external_id": "abc@newsletter", "title": "مقصد", "role": "destination"},
        follow_redirects=False,
    )
    channels = {item["platform"]: item for item in client.app.state.repo.list_channels()}
    created = client.post(
        "/routes",
        data={
            "csrf": csrf,
            "name": "پاکسازی",
            "source_id": channels["telegram"]["id"],
            "dest_id": channels["whatsapp"]["id"],
            "backfill_count": "0",
            "enabled": "on",
            "cleanup_enabled": "on",
            "cleanup_patterns": "》Léo《",
            "cleanup_replacement": "@DestChannel",
            "cleanup_cut_from": "اکوگلد",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    routes = client.app.state.repo.list_routes()
    assert routes[0]["cleanup_enabled"] == 1
    assert "Léo" in (routes[0]["cleanup_patterns"] or "")
    assert routes[0]["cleanup_replacement"] == "@DestChannel"
    assert routes[0]["cleanup_cut_from"] == "اکوگلد"
    page = client.get("/routes")
    assert page.status_code == 200
    assert "حذف همه پیوندها و منشن‌ها" in page.text
    assert "متن‌هایی که باید حذف شوند" in page.text
    assert "از این عبارت تا پایان حذف شود" in page.text
    assert "امضای کانال" in page.text
    assert "پیش‌نمایش" in page.text
    updated = client.post(
        f"/routes/{routes[0]['id']}/cleanup",
        data={
            "csrf": csrf,
            "cleanup_patterns": "re:foo+",
            "cleanup_replacement": "",
            "cleanup_cut_from": "",
        },
        follow_redirects=True,
    )
    assert updated.status_code == 200
    again = client.app.state.repo.get_route(routes[0]["id"])
    assert again["cleanup_enabled"] == 0
    assert again["cleanup_patterns"] == "re:foo+"
    assert again["cleanup_replacement"] == ""
    assert again["cleanup_cut_from"] == ""


def test_cleanup_preview_endpoint_uses_unsaved_settings_and_csrf(client):
    csrf = _login(client)
    sample = (
        "🔺طلای ۱۸ عیار: 25,844,000 تومان\n"
        "🟡نقره: 443,000 تومان\n"
        "🟡سکه بهار آزادی: 253,990,000 تومان\n"
        "🟡سکه امامی: 261,415,000 تومان\n"
        "🟡نیم سکه: 138,650,000 تومان\n"
        "🟡ربع سکه: 75,070,000 تومان\n"
        "🔺اونس طلا: 3,609$\n"
        "\n"
        "ساعت: ۱۱:۰۱\n"
        "تاریخ: ۱۴۰۵/۰۹/۱۱\n"
        "اکوگلد مرجع قیمت طلا\n"
        "⚠️ (قبل ورود به سایت vpn خود را خاموش کنید)"
    )
    denied = client.post("/routes/preview", data={"preview_text": sample})
    assert denied.status_code == 403
    response = client.post(
        "/routes/preview",
        data={
            "csrf": csrf,
            "cleanup_enabled": "on",
            "cleanup_patterns": "اکوگلد مرجع قیمت طلا\n⚠️ (قبل ورود به سایت vpn خود را خاموش کنید)",
            "cleanup_cut_from": "",
            "cleanup_replacement": "@MyChannel\nhttps://t.me/MyChannel",
            "preview_text": sample,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["cleaned"].endswith("@MyChannel\nhttps://t.me/MyChannel")
    assert "تاریخ: ۱۴۰۵/۰۹/۱۱" in body["cleaned"]
    assert body["cleaned"].endswith("تاریخ: ۱۴۰۵/۰۹/۱۱\n\n@MyChannel\nhttps://t.me/MyChannel")
    assert "🔺اونس طلا: 3,609$" in body["cleaned"]
    assert "اکوگلد مرجع" not in body["cleaned"]
    cut = client.post(
        "/routes/preview",
        data={
            "csrf": csrf,
            "cleanup_enabled": "on",
            "cleanup_cut_from": "اکوگلد",
            "preview_text": sample,
        },
    )
    assert cut.status_code == 200
    assert cut.json()["cleaned"].endswith("تاریخ: ۱۴۰۵/۰۹/۱۱")
    assert "3,609$" in cut.json()["cleaned"]
