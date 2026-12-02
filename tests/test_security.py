import io
import logging
import zipfile
from pathlib import Path

from app.domain import chromium_args, is_new_telegram, is_new_whatsapp, redact
from app.logging_setup import setup_logging
from app.media_server import MediaServer, MediaStore
from app.security import hash_password, verify_password
from app.backup import create_backup, extract_backup


def test_password_hash_and_redaction():
    stored = hash_password("correct horse battery")
    assert verify_password("correct horse battery", stored)
    assert not verify_password("nope", stored)
    assert stored not in "correct horse battery"
    text = redact("api_hash=abc123secret password=hunter2 socks5://user:pass@1.2.3.4:1080")
    assert "abc123secret" not in text
    assert "hunter2" not in text
    assert "user:pass" not in text
    assert "[redacted]" in text


def test_log_filter_hides_secrets(caplog):
    setup_logging("INFO")
    caplog.set_level(logging.INFO)
    logging.getLogger("copier.test").info("phone_code=12345 api_hash=deadbeefcafe")
    assert "12345" not in caplog.text
    assert "deadbeefcafe" not in caplog.text


def test_whatsapp_user_agent_is_not_headless():
    from app.whatsapp.wajs import WHATSAPP_USER_AGENT

    assert "HeadlessChrome" not in WHATSAPP_USER_AGENT
    assert "Chrome/" in WHATSAPP_USER_AGENT


def test_chromium_is_low_memory():
    joined = " ".join(chromium_args())
    for flag in (
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--renderer-process-limit=1",
        "--js-flags=--max-old-space-size=256",
        "--disable-extensions",
    ):
        assert flag in joined
    assert "--single-process" not in joined


def test_cursor_rules():
    assert not is_new_telegram("10", None, False)
    assert is_new_telegram("10", "9", True)
    assert not is_new_telegram("9", "9", True)
    assert is_new_whatsapp("b", 20, cursor_id="a", cursor_ts=10, seen_ids={"a"}, cursor_ready=True)
    assert not is_new_whatsapp("a", 10, cursor_id="a", cursor_ts=10, seen_ids={"a"}, cursor_ready=True)
    assert not is_new_whatsapp("z", 5, cursor_id="a", cursor_ts=10, seen_ids={"a"}, cursor_ready=True)


def test_zip_slip_and_roundtrip(repo, tmp_path):
    repo.set_setting("poll_interval_seconds", "40")
    dest = tmp_path / "bak.zip"
    create_backup(repo, tmp_path, dest)
    extracted = extract_backup(dest, tmp_path / "out")
    assert (extracted["copier.db"]).is_file()
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as archive:
        archive.writestr("../evil.txt", "nope")
    try:
        extract_backup(evil, tmp_path / "bad")
    except ValueError as exc:
        assert "غیرمجاز" in str(exc) or "ناامن" in str(exc)
    else:
        raise AssertionError("zip slip was accepted")
    assert not (tmp_path / "evil.txt").exists()


def test_media_token_is_single_use_and_rooted(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    payload = root / "a.bin"
    payload.write_bytes(b"hello-media")
    outside = tmp_path / "secret.bin"
    outside.write_bytes(b"no")
    store = MediaStore(root)
    try:
        store.issue(outside)
        raise AssertionError("escaped path was issued")
    except ValueError:
        pass
    server = MediaServer(store)
    server.start()
    try:
        token = store.issue(payload)
        import urllib.request

        with urllib.request.urlopen(f"http://127.0.0.1:{server.port}/m/{token}") as response:
            assert response.read() == b"hello-media"
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{server.port}/m/{token}")
            raise AssertionError("token reused")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        server.stop()


def test_options_does_not_consume_token(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    payload = root / "a.bin"
    payload.write_bytes(b"xyz")
    store = MediaStore(root)
    server = MediaServer(store)
    server.start()
    try:
        token = store.issue(payload)
        import urllib.request

        request = urllib.request.Request(f"http://127.0.0.1:{server.port}/m/{token}", method="OPTIONS")
        with urllib.request.urlopen(request) as response:
            assert response.status == 204
        with urllib.request.urlopen(f"http://127.0.0.1:{server.port}/m/{token}") as response:
            assert response.read() == b"xyz"
    finally:
        server.stop()
