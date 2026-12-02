"""Optional HTTP sidecar. A down sidecar is an error, never a successful send."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

from app.domain import parse_whatsapp_input


class SidecarWhatsApp:
    name = "sidecar"

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.state = "stopped"
        self.detail = ""
        self.qr_png: bytes | None = None

    async def start(self) -> None:
        self.state = "unknown"
        probe = await self._post("/health", {})
        if probe.get("ok"):
            self.state = "connected"
            self.detail = ""
        else:
            self.state = "error"
            self.detail = probe.get("error") or "sidecar_unreachable"

    async def stop(self) -> None:
        self.state = "stopped"

    async def restart(self) -> None:
        await self.start()

    def uptime(self) -> float:
        return 0

    def profile_likely(self) -> bool:
        return False

    async def snapshot(self) -> dict:
        return {"state": self.state, "detail": self.detail, "backend": self.name}

    async def list_channels(self) -> dict:
        return await self._post("/channels", {})

    async def resolve_channel(self, ref: str) -> dict:
        try:
            parsed = parse_whatsapp_input(ref)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if parsed.kind == "jid":
            return {"ok": True, "jid": parsed.value}
        result = await self._post("/resolve", {"invite": parsed.value})
        if result.get("ok") and result.get("jid"):
            return result
        return {
            "ok": False,
            "error": result.get("error")
            or "کانال واتساپ در حساب متصل پیدا نشد. ابتدا کانال را در واتساپ باز کنید یا از کشف کانال‌ها استفاده کنید.",
        }

    async def recent(self, jid: str, count: int = 40) -> dict:
        return await self._post("/history", {"jid": jid, "count": count})

    async def latest(self, jid: str) -> dict:
        result = await self.recent(jid, 1)
        if not result.get("ok"):
            return result
        messages = result.get("messages") or []
        return {"ok": True, "message": messages[0] if messages else None}

    async def drain(self) -> dict:
        return await self._post("/drain", {})

    async def download(self, message_id: str, dest: Path) -> None:
        result = await self._post("/download", {"id": message_id})
        if not result.get("ok"):
            raise RuntimeError(result.get("error") or "sidecar download failed")
        data = result.get("data_base64")
        if not data:
            raise RuntimeError("sidecar returned no media bytes")
        import base64

        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(base64.b64decode(data))

    async def send_text(self, jid: str, text: str) -> dict:
        result = await self._post("/send", {"kind": "text", "jid": jid, "text": text})
        return _confirm(result)

    async def send_file(self, jid: str, payload: dict) -> dict:
        body = {
            "kind": "file",
            "jid": jid,
            "media_path": payload.get("path"),
            "caption": payload.get("caption") or "",
            "mime": payload.get("mime"),
            "filename": payload.get("filename"),
            "wa_type": payload.get("wa_type"),
        }
        return _confirm(await self._post("/send", body))

    async def _post(self, path: str, payload: dict) -> dict:
        url = self.base_url + path
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.URLError as exc:
            return {"ok": False, "error": f"sidecar_unreachable: {exc.reason}"}
        except TimeoutError:
            return {"ok": False, "error": "sidecar_timeout"}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {"ok": False, "error": "sidecar_bad_json"}
        if not isinstance(parsed, dict):
            return {"ok": False, "error": "sidecar_bad_json"}
        return parsed


def _confirm(result: dict) -> dict:
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error") or "sidecar_send_failed"}
    dest_id = result.get("id")
    if not dest_id:
        return {"ok": False, "error": "send_unconfirmed: sidecar returned no message id"}
    return {"ok": True, "id": str(dest_id)}
