"""Create a backup zip from cron without opening the panel."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from app.backup import create_backup
from app.config import load_boot
from app.db import Repository


def main() -> int:
    parser = argparse.ArgumentParser(description="Backup the copier database and Telegram session")
    parser.add_argument("output", type=Path, nargs="?", help="zip path (default: data/backups/...)")
    args = parser.parse_args()
    boot = load_boot()
    repo = Repository(boot.data_dir / "copier.db")
    try:
        if args.output:
            dest = args.output
        else:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            dest = boot.data_dir / "backups" / f"channel-copier-{stamp}.zip"
        create_backup(repo, boot.data_dir, dest)
    finally:
        repo.close()
    print(dest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
