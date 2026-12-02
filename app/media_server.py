"""Localhost-only media handoff so Chromium can read a file without a base64 copy.

The asyncio server cannot serve the file while Playwright is inside ``page.evaluate``
waiting on ``fetch``. A short-lived thread server avoids that deadlock and streams
from disk. Tokens are single-use. Paths outside the media root are rejected.
"""

from __future__ import annotations

import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class MediaStore:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._items: dict[str, tuple[Path, float]] = {}

    def issue(self, path: Path, ttl: float = 90) -> str:
        resolved = path.resolve()
        if self.root != resolved and self.root not in resolved.parents:
            raise ValueError("media path is outside the media root")
        if not resolved.is_file():
            raise ValueError("media file is missing")
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._purge(time.time())
            self._items[token] = (resolved, time.time() + ttl)
        return token

    def peek_valid(self, token: str) -> bool:
        with self._lock:
            item = self._items.get(token)
            return bool(item and item[1] >= time.time())

    def take(self, token: str) -> Path | None:
        now = time.time()
        with self._lock:
            self._purge(now)
            item = self._items.pop(token, None)
        if not item:
            return None
        path, expires = item
        if expires < now:
            return None
        if self.root != path and self.root not in path.parents:
            return None
        if not path.is_file():
            return None
        return path

    def _purge(self, now: float) -> None:
        stale = [token for token, (_, exp) in self._items.items() if exp < now]
        for token in stale:
            self._items.pop(token, None)


class _Handler(BaseHTTPRequestHandler):
    store: MediaStore

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _send_cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._send_cors()
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        token = self.path.rsplit("/", 1)[-1].split("?", 1)[0]
        path = self.store.take(token)
        if path is None:
            self.send_response(404)
            self._send_cors()
            self.end_headers()
            return
        length = path.stat().st_size
        self.send_response(200)
        self._send_cors()
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(64 * 1024)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break


class MediaServer:
    def __init__(self, store: MediaStore) -> None:
        self.store = store
        handler = type("BoundHandler", (_Handler,), {"store": store})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = int(self.httpd.server_address[1])
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="media-handoff", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
