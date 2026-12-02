"""Store the Telegram api_id / api_hash in SQLite (used by the install menu).

Values come from the environment (TELEGRAM_API_ID, TELEGRAM_API_HASH), never
from argv, so they do not show up in the process list. Nothing is printed
except a short confirmation.
"""

from __future__ import annotations

import os
import re
import sys

from app.config import load_boot
from app.db import Repository

_HASH = re.compile(r"^[0-9a-fA-F]{32}$")


def validate(api_id: str, api_hash: str) -> str | None:
    if not api_id.isdigit() or not (3 <= len(api_id) <= 12):
        return "api_id باید فقط عدد باشد."
    if not _HASH.fullmatch(api_hash):
        return "api_hash باید ۳۲ نویسهٔ هگزادسیمال باشد."
    return None


def main() -> int:
    api_id = os.environ.get("TELEGRAM_API_ID", "").strip()
    api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()
    problem = validate(api_id, api_hash)
    if problem:
        print(problem, file=sys.stderr)
        return 2
    boot = load_boot()
    repo = Repository(boot.data_dir / "copier.db")
    try:
        repo.set_setting("telegram_api_id", api_id)
        repo.set_setting("telegram_api_hash", api_hash)
    finally:
        repo.close()
    print("telegram api saved")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
