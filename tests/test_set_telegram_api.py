import subprocess
import sys
from pathlib import Path

from app.db import Repository
from app.set_telegram_api import validate

ROOT = Path(__file__).resolve().parents[1]


def test_validate_accepts_good_values_and_rejects_bad_ones():
    assert validate("123456", "0123456789abcdef0123456789ABCDEF") is None
    assert validate("12ab", "0123456789abcdef0123456789abcdef")
    assert validate("123456", "short")
    assert validate("123456", "z" * 32)


def test_cli_stores_values_from_env_only(tmp_path):
    env = {
        "DATA_DIR": str(tmp_path),
        "TELEGRAM_API_ID": "424242",
        "TELEGRAM_API_HASH": "0123456789abcdef0123456789abcdef",
        "PATH": "/usr/bin:/bin",
    }
    done = subprocess.run(
        [sys.executable, "-m", "app.set_telegram_api"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert "0123456789abcdef" not in done.stdout + done.stderr
    repo = Repository(tmp_path / "copier.db")
    try:
        assert repo.get_setting("telegram_api_id") == "424242"
        assert repo.get_setting("telegram_api_hash") == "0123456789abcdef0123456789abcdef"
    finally:
        repo.close()


def test_cli_rejects_bad_hash(tmp_path):
    env = {
        "DATA_DIR": str(tmp_path),
        "TELEGRAM_API_ID": "424242",
        "TELEGRAM_API_HASH": "nope",
        "PATH": "/usr/bin:/bin",
    }
    done = subprocess.run(
        [sys.executable, "-m", "app.set_telegram_api"], cwd=ROOT, env=env, capture_output=True, text=True
    )
    assert done.returncode == 2
