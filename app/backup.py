"""Zip backup of the database and Telegram session. Paths are checked against zip-slip."""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path

from app import __version__
from app.db import Repository

ALLOWED = {"copier.db", "telegram.session", "manifest.json"}
MAX_DB = 200 * 1024 * 1024
MAX_SESSION = 20 * 1024 * 1024


def create_backup(repo: Repository, data_dir: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    snapshot = dest.with_suffix(".db-snapshot")
    repo.backup_to(snapshot)
    manifest = {
        "app": "channel-copier",
        "version": __version__,
        "includes_whatsapp_profile": False,
        "note": "WhatsApp Chromium profile is not in this zip. Copy data/wa-profile separately if you need the QR session.",
    }
    try:
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(snapshot, "copier.db")
            session = data_dir / "telegram.session"
            if session.is_file():
                archive.write(session, "telegram.session")
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    finally:
        snapshot.unlink(missing_ok=True)
    os.chmod(dest, 0o600)
    return dest


def inspect_zip(path: Path) -> list[zipfile.ZipInfo]:
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        for info in infos:
            name = info.filename
            if name.endswith("/"):
                raise ValueError("پوشه در پشتیبان پذیرفته نیست")
            if name not in ALLOWED:
                raise ValueError(f"عضو غیرمجاز در پشتیبان: {name}")
            limit = MAX_DB if name == "copier.db" else MAX_SESSION
            if info.file_size > limit:
                raise ValueError(f"{name} بزرگ‌تر از حد مجاز است")
        names = {info.filename for info in infos}
        if "copier.db" not in names:
            raise ValueError("فایل پایگاه داده در پشتیبان نیست")
        return infos


def extract_backup(zip_path: Path, dest_dir: Path) -> dict[str, Path]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    root = dest_dir.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        inspect_zip(zip_path)
        for info in archive.infolist():
            target = (dest_dir / info.filename).resolve()
            if target != root and root not in target.parents:
                raise ValueError("مسیر پشتیبان ناامن است")
            with archive.open(info) as source, target.open("wb") as out:
                remaining = info.file_size + 1
                while remaining > 0:
                    chunk = source.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    out.write(chunk)
                    remaining -= len(chunk)
            os.chmod(target, 0o600)
            written[info.filename] = target
    return written


def validate_database(path: Path) -> None:
    import sqlite3

    conn = sqlite3.connect(path)
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='routes'"
        ).fetchone()
        if row is None:
            raise ValueError("پایگاه داده پشتیبان جدول مسیرها را ندارد")
    finally:
        conn.close()
