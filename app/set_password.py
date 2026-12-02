"""Hash PANEL_PASSWORD into SQLite. The plaintext is not written to disk or logged."""

from __future__ import annotations

import os
import sys

from app.config import load_boot
from app.db import Repository
from app.security import password_ok


def main() -> int:
    password = os.environ.get("PANEL_PASSWORD", "")
    problem = password_ok(password)
    if problem:
        print(problem, file=sys.stderr)
        return 2
    boot = load_boot()
    repo = Repository(boot.data_dir / "copier.db")
    try:
        repo.set_password(password)
    finally:
        repo.close()
    print("panel password stored")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
