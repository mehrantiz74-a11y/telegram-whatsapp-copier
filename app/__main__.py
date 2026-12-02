"""One uvicorn worker. More workers would fork a second Chromium and a second SQLite writer."""

from __future__ import annotations

import uvicorn

from app.config import load_boot
from app.logging_setup import setup_logging


def main() -> None:
    boot = load_boot()
    setup_logging(boot.log_level)
    uvicorn.run(
        "app.main:app",
        host=boot.host,
        port=boot.port,
        workers=1,
        log_config=None,
        proxy_headers=False,
        server_header=False,
        access_log=True,
    )


if __name__ == "__main__":
    main()
