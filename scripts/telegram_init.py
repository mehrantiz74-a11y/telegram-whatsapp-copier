#!/usr/bin/env python3
"""Open a real Telethon connection. This does not log in and does not send anything.

Exit 0 only if the TCP session to Telegram reaches is_connected().
use_ipv6 defaults to false (IPv4). Pass --ipv6 to try the optional toggle.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-id", type=int, default=1)
    parser.add_argument("--api-hash", default="0" * 32)
    parser.add_argument("--ipv6", action="store_true")
    args = parser.parse_args()
    from telethon import TelegramClient

    folder = tempfile.mkdtemp(prefix="tg-init-")
    session = str(Path(folder) / "probe")
    client = TelegramClient(session, args.api_id, args.api_hash, use_ipv6=args.ipv6)
    print(f"use_ipv6={args.ipv6}")
    try:
        await client.connect()
    except Exception as exc:
        print(f"connect_failed {type(exc).__name__}: {exc}")
        return 1
    connected = client.is_connected()
    authorized = False
    try:
        authorized = await client.is_user_authorized()
    except Exception as exc:
        print(f"auth_check_failed {type(exc).__name__}: {exc}")
    print(f"connected={connected} authorized={authorized}")
    await client.disconnect()
    return 0 if connected else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
