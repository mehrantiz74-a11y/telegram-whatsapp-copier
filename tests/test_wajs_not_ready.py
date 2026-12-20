"""wa-js stuck after a browser restart: never "connected", never burns retries, never green."""

import asyncio
import time

from fastapi.testclient import TestClient

from app.whatsapp.wajs import WaJsAdapter, prune_profile_caches
from tests.test_stall_recovery import FakeWA, StubTG, job_row, make_engine, one_job


def make_adapter(tmp_path, install_result):
    adapter = WaJsAdapter(tmp_path / "wa-profile", tmp_path / "wa.js", tmp_path / "bridge.js")
    adapter._page = object()  # a page exists; every bridge call is faked below
    calls = []

    async def fake_call(method, payload, timeout=50):
        calls.append(method)
        if method == "auth":
            return {"ok": True, "authenticated": True, "hasWpp": True, "wppReady": False}
        if method == "installEvents":
            return install_result
        return {"ok": True}

    adapter._call_unlocked = fake_call
    return adapter, calls


def test_logged_in_page_with_wajs_not_ready_is_not_connected(tmp_path):
    adapter, calls = make_adapter(tmp_path, {"ok": False, "error": "wa-js ready timeout"})
    asyncio.run(adapter.refresh())
    assert "installEvents" in calls
    assert adapter.state == "disconnected"
    assert adapter.detail == "wa-js ready timeout"
    adapter2, _ = make_adapter(tmp_path, {"ok": True})
    asyncio.run(adapter2.refresh())
    assert adapter2.state == "connected" and adapter2.detail == ""


def test_wajs_ready_timeout_defers_without_burning_retries(repo, tmp_path, monkeypatch):
    engine = make_engine(repo, tmp_path, monkeypatch)
    engine.tg = StubTG()
    job_id = one_job(repo)
    engine.wa = FakeWA()
    engine.wa.send_result = {"ok": False, "error": "wa-js ready timeout"}

    async def main():
        for _ in range(6):
            engine.wa.state = "connected"  # the page claims to be logged in again
            engine._wa_checked_at = time.time()
            with repo._tx() as conn:
                conn.execute("UPDATE jobs SET next_attempt_at=0 WHERE id=?", (job_id,))
            await engine._sender_step()
            row = job_row(repo, job_id)
            assert row["status"] == "retry" and int(row["attempts"]) == 0
            assert engine.wa.state == "disconnected"
            assert engine._wa_down_since is not None
        # repeated wa-js failures get a fresh browser without waiting 10 minutes
        await engine.guard_once()
        assert engine.wa.restarts == 1

    asyncio.run(main())
    assert job_row(repo, job_id)["status"] != "dead"


def test_failed_sends_do_not_count_as_progress(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PANEL_PASSWORD", "test-password-123")
    monkeypatch.setenv("COPIER_DISABLE_ENGINE", "1")
    monkeypatch.setenv("PANEL_HOST", "127.0.0.1")
    engine = make_engine(repo, tmp_path, monkeypatch)
    engine.tg = StubTG()
    engine.tg.mark_poll_ok()
    job_id = one_job(repo)
    engine.wa = FakeWA()
    engine.wa.send_result = {"ok": False, "error": "send_unconfirmed: WhatsApp returned no message id"}
    stale = time.time() - 700
    engine._last_progress = stale
    engine._wa_checked_at = time.time()

    async def fail_a_few():
        for _ in range(3):
            with repo._tx() as conn:
                conn.execute("UPDATE jobs SET next_attempt_at=0 WHERE id=?", (job_id,))
            await engine._sender_step()

    asyncio.run(fail_a_few())
    assert engine._last_progress == stale
    with repo._tx() as conn:
        conn.execute("UPDATE jobs SET next_attempt_at=0 WHERE id=?", (job_id,))
    report = engine.health_report()
    assert "send_stalled" in [p["code"] for p in report["problems"]]

    from app.main import create_app

    app = create_app(start_engine=False)
    with TestClient(app) as client:
        app.state.engine = engine
        bad = client.get("/healthz")
        assert bad.status_code == 503 and "send_stalled" in bad.json()["problems"]

    # a real send is progress again
    engine.wa.send_result = None
    asyncio.run(engine._sender_step())
    assert job_row(repo, job_id)["status"] == "sent"
    assert engine._last_progress > stale


def test_prune_profile_caches_keeps_the_login(tmp_path):
    profile = tmp_path / "wa-profile"
    keep = [
        "Default/IndexedDB/https_web.whatsapp.com_0.indexeddb.leveldb/000003.log",
        "Default/Local Storage/leveldb/CURRENT",
        "Default/Cookies",
        "Default/Session Storage/MANIFEST-000001",
        "Default/Preferences",
        "Default/Service Worker/Database/CURRENT",
        "Local State",
    ]
    drop = [
        "Default/Cache/Cache_Data/data_0",
        "Default/Code Cache/js/index",
        "Default/GPUCache/data_1",
        "Default/Service Worker/CacheStorage/abc/index",
        "Default/Service Worker/ScriptCache/0001",
        "GrShaderCache/data_0",
        "ShaderCache/data_0",
        "GraphiteDawnCache/data_0",
    ]
    for rel in keep + drop:
        path = profile / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 100)
    freed = prune_profile_caches(profile)
    assert freed == 100 * len(drop)
    for rel in keep:
        assert (profile / rel).exists(), rel
    assert not (profile / "Default/Cache").exists()
    assert not (profile / "Default/Service Worker/CacheStorage").exists()
    assert (profile / "Default/IndexedDB").is_dir()
    assert (profile / "Default/Local Storage").is_dir()
    assert (profile / "Default/Cookies").is_file()
    assert prune_profile_caches(tmp_path / "missing") == 0



class WritingTG(StubTG):
    async def download(self, locator, dest, size=None):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"x" * 1000)


def _media_left(tmp_path):
    root = tmp_path / "media"
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")) if root.exists() else []


def test_media_is_deleted_after_upload_success_failure_and_timeout(repo, tmp_path, monkeypatch):
    import app.engine as engine_mod

    engine = make_engine(repo, tmp_path, monkeypatch)
    engine.tg = WritingTG()
    job_id = one_job(repo, kind="image")
    engine.wa = FakeWA()
    engine._wa_checked_at = time.time()
    engine.wa.send_result = {"ok": False, "error": "send_unconfirmed: no id"}
    asyncio.run(engine._sender_step())
    assert job_row(repo, job_id)["status"] == "retry"
    assert _media_left(tmp_path) == []  # failed upload: file and job folder gone
    monkeypatch.setattr(engine_mod, "wa_file_timeout", lambda size: 0.1)
    engine.wa.send_result = None
    engine.wa.hang = True
    with repo._tx() as conn:
        conn.execute("UPDATE jobs SET next_attempt_at=0 WHERE id=?", (job_id,))
    engine._next_send_at = 0.0
    asyncio.run(asyncio.wait_for(engine._sender_step(), timeout=5))
    assert _media_left(tmp_path) == []  # timed out upload: gone too
    engine.wa.hang = False
    with repo._tx() as conn:
        conn.execute("UPDATE jobs SET next_attempt_at=0 WHERE id=?", (job_id,))
    engine._next_send_at = 0.0
    asyncio.run(engine._sender_step())
    assert job_row(repo, job_id)["status"] == "sent"
    assert _media_left(tmp_path) == []  # sent: gone


def test_orphaned_media_is_swept_but_not_the_job_in_progress(repo, tmp_path, monkeypatch):
    import os

    engine = make_engine(repo, tmp_path, monkeypatch)
    root = tmp_path / "media"
    for name in ("11", "12", "13"):
        (root / name).mkdir(parents=True)
        (root / name / "part.bin").write_bytes(b"x")
    (root / "14").mkdir()  # empty leftover folder
    old = time.time() - 3 * 3600
    for name in ("11", "12", "14"):
        os.utime(root / name, (old, old))
    engine._current_job = {"id": 12, "started": time.time(), "deadline": time.time() + 60}
    assert engine.sweep_media() == 2  # 11 and 14: old; 12 busy; 13 recent
    assert sorted(p.name for p in root.iterdir()) == ["12", "13"]
    engine._current_job = None
    assert engine.sweep_media(0) == 2  # startup sweep: everything
    assert list(root.iterdir()) == []

