"""Bootstrap configuration from the environment and the operator-facing settings."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_candidates() -> list[Path]:
    explicit = os.environ.get("COPIER_ENV")
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    candidates.append(Path("/etc/channel-copier.env"))
    candidates.append(Path.cwd() / ".env")
    return candidates


def _load_env_file() -> None:
    for path in _env_candidates():
        if not path.is_file():
            continue
        try:
            raw_text = path.read_text(encoding="utf-8")
        except OSError:
            # Not readable by this user (for example another install's file): try the next one.
            continue
        for line in raw_text.splitlines():
            raw = line.strip()
            if not raw or raw.startswith("#") or "=" not in raw:
                continue
            key, value = raw.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)
        return


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class BootConfig:
    data_dir: Path
    host: str
    port: int
    log_level: str
    secure_cookie: bool
    wa_headless: bool
    wa_no_sandbox: bool


def load_boot() -> BootConfig:
    _load_env_file()
    data_dir = Path(os.environ.get("DATA_DIR", "./data")).expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(data_dir, 0o700)
    except OSError:
        pass
    return BootConfig(
        data_dir=data_dir,
        host=os.environ.get("PANEL_HOST", "127.0.0.1"),
        port=int(os.environ.get("PANEL_PORT", "8787")),
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        secure_cookie=_flag("PANEL_SECURE_COOKIE", False),
        wa_headless=_flag("WA_HEADLESS", True),
        wa_no_sandbox=_flag("WA_NO_SANDBOX", False),
    )


@dataclass(frozen=True)
class SettingSpec:
    key: str
    kind: str
    default: object
    minimum: float | None
    maximum: float | None
    label: str
    choices: tuple[str, ...] = ()


SETTING_SPECS: dict[str, SettingSpec] = {
    spec.key: spec
    for spec in [
        SettingSpec("poll_interval_seconds", "int", 30, 10, 600, "فاصله پایش تاریخچه (ثانیه)"),
        SettingSpec("max_retries", "int", 5, 0, 20, "حداکثر تلاش مجدد برای هر ارسال"),
        SettingSpec("retry_base_seconds", "float", 5, 1, 120, "پایه تأخیر تلاش مجدد (ثانیه)"),
        SettingSpec("retry_max_seconds", "float", 300, 10, 3600, "سقف تأخیر تلاش مجدد (ثانیه)"),
        SettingSpec("media_size_limit_mb", "float", 16, 1, 64, "سقف حجم هر رسانه (مگابایت)"),
        SettingSpec("send_interval_seconds", "float", 10, 3, 180, "فاصله ارسال‌های واتساپ (ثانیه)"),
        SettingSpec("browser_restart_minutes", "int", 45, 10, 720, "ری‌استارت مرورگر وقتی بیکار است (دقیقه)"),
        SettingSpec("memory_restart_mb", "int", 1400, 400, 4000, "آستانه حافظه برای ری‌استارت مرورگر (MB)"),
        SettingSpec(
            "whatsapp_backend",
            "choice",
            "wajs",
            None,
            None,
            "پیاده‌سازی واتساپ",
            ("wajs", "sidecar"),
        ),
        SettingSpec("sidecar_url", "str", "http://127.0.0.1:3100", None, None, "آدرس سایدکار واتساپ"),
        SettingSpec("telegram_proxy", "str", "", None, None, "پروکسی تلگرام (socks5:// یا http://)"),
        SettingSpec("whatsapp_proxy", "str", "", None, None, "پروکسی کرومیوم (socks5:// یا http://)"),
        SettingSpec(
            "telegram_use_ipv6",
            "bool",
            False,
            None,
            None,
            "اتصال تلگرام با IPv6 (پیش‌فرض خاموش؛ مسیر آزمایش‌شده IPv4 است)",
        ),
    ]
}


def parse_setting(spec: SettingSpec, raw: str) -> object:
    text = raw.strip()
    if spec.kind == "int":
        value: object = int(float(text))
    elif spec.kind == "float":
        value = float(text)
    elif spec.kind == "choice":
        if text not in spec.choices:
            raise ValueError(f"{spec.key} نامعتبر است")
        return text
    elif spec.kind == "bool":
        return text.strip().lower() in {"1", "true", "yes", "on"}
    else:
        return text
    if spec.minimum is not None and float(value) < spec.minimum:
        raise ValueError(f"{spec.label}: حداقل {spec.minimum}")
    if spec.maximum is not None and float(value) > spec.maximum:
        raise ValueError(f"{spec.label}: حداکثر {spec.maximum}")
    return value


def effective_settings(stored: dict[str, str]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, spec in SETTING_SPECS.items():
        if key in stored and stored[key] != "":
            try:
                out[key] = parse_setting(spec, stored[key])
            except (TypeError, ValueError):
                out[key] = spec.default
        else:
            out[key] = spec.default
    return out
