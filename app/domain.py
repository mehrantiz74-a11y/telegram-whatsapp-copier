"""Pure rules: priorities, backoff, cursor checks, media policy, redaction.

These functions do not touch the network or the database. Tests cover them
directly so the queue policy stays obvious.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urlsplit

PRIORITY_LIVE = 2
PRIORITY_BACKFILL = 1

SUPPORTED_KINDS = frozenset({"text", "image", "video", "audio", "voice", "sticker", "gif"})
UNSUPPORTED_KINDS = frozenset({"document", "poll", "contact", "location", "other"})

WA_FILE_TYPES = {
    "image": "image",
    "video": "video",
    "gif": "video",
    "audio": "audio",
    "voice": "audio",
    "sticker": "sticker",
}

# WhatsApp channels reject these. The history row is the operator-visible error.
KIND_ERRORS = {
    "document": "unsupported_document: کانال واتساپ سند و PDF را نمی‌پذیرد. این مورد ارسال نشد.",
    "poll": "unsupported_poll: نظرسنجی در این مسیر پشتیبانی نمی‌شود و ارسال نشد.",
    "contact": "unsupported_contact: مخاطب در کانال واتساپ قابل ارسال نیست.",
    "location": "unsupported_location: موقعیت مکانی در کانال واتساپ قابل ارسال نیست.",
    "other": "unsupported_type: نوع این محتوا برای کانال واتساپ پشتیبانی نمی‌شود و ارسال نشد.",
}

PROTECTED_ERROR = (
    "protected_noforwards: کانال مبدأ محافظت‌شده است (noforwards) و کپی انجام نشد."
)
TOO_LARGE_ERROR = "media_too_large: حجم رسانه از سقف تنظیم‌شده بزرگ‌تر است و ارسال نشد."
UNCONFIRMED_ERROR = "send_unconfirmed: واتساپ شناسه پیام برنگرداند؛ ارسال تأیید نشد و موفق فرض نمی‌شود."


@dataclass
class Part:
    index: int
    kind: str
    text: str | None = None
    caption: str | None = None
    mime: str | None = None
    filename: str | None = None
    size: int | None = None
    locator: dict | None = None


@dataclass
class NormalizedPost:
    platform: str
    channel_external_id: str
    message_id: str
    timestamp: float
    parts: list[Part] = field(default_factory=list)
    protected: bool = False
    group_id: str | None = None



@dataclass(frozen=True)
class TelegramRef:
    """Normalized Telegram locator: numeric peer/channel id or a public username."""

    kind: str
    value: str
    raw: str = ""


@dataclass(frozen=True)
class WhatsAppRef:
    """Normalized WhatsApp locator: a chat JID or a channel invite code."""

    kind: str
    value: str
    raw: str = ""


_TG_HOSTS = {"t.me", "telegram.me", "telegram.dog", "tx.me"}
_TG_RESERVED = {
    "joinchat",
    "addstickers",
    "addemoji",
    "addtheme",
    "socks",
    "proxy",
    "share",
    "iv",
    "login",
    "s",
    "c",
    "a",
    "k",
    "boost",
    "giftcode",
    "invoice",
    "setlanguage",
}
_TG_USERNAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_WA_JID = re.compile(
    r"^[A-Za-z0-9._+-]+@(?:newsletter|g\.us|c\.us|s\.whatsapp\.net|lid)$",
    re.IGNORECASE,
)
_WA_INVITE = re.compile(r"^[A-Za-z0-9_-]{16,40}$")
_WA_HOSTS = {"whatsapp.com", "www.whatsapp.com", "wa.me", "www.wa.me", "chat.whatsapp.com"}


def parse_telegram_input(raw: str | None) -> TelegramRef:
    """Accept a Telegram URL, @username, plain username, or numeric id (-100…)."""

    text = (raw or "").strip()
    if not text:
        raise ValueError("شناسه کانال تلگرام خالی است.")
    if re.fullmatch(r"-?\d+", text):
        return TelegramRef(kind="id", value=text, raw=text)
    lowered = text.lower()
    looks_url = (
        "://" in text
        or lowered.startswith(("t.me/", "telegram.me/", "telegram.dog/", "tx.me/", "www.t.me/", "www.telegram.me/"))
    )
    if looks_url:
        url = text if "://" in text else "https://" + text.lstrip("/")
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if host not in _TG_HOSTS:
            raise ValueError("پیوند تلگرام نامعتبر است.")
        segments = [item for item in (parts.path or "").split("/") if item]
        if not segments:
            raise ValueError("پیوند تلگرام نامعتبر است.")
        if segments[0] == "c":
            if len(segments) < 2 or not segments[1].isdigit():
                raise ValueError("پیوند تلگرام نامعتبر است.")
            return TelegramRef(kind="id", value=f"-100{segments[1]}", raw=text)
        if segments[0] in {"joinchat"} or segments[0].startswith("+"):
            raise ValueError(
                "پیوند دعوت کانال خصوصی پشتیبانی نمی‌شود. نام کاربری عمومی یا شناسه عددی را وارد کنید."
            )
        if segments[0] == "s":
            if len(segments) < 2:
                raise ValueError("پیوند تلگرام نامعتبر است.")
            username = segments[1]
        elif segments[0] in _TG_RESERVED:
            raise ValueError("پیوند تلگرام نامعتبر است.")
        else:
            username = segments[0]
        if not _TG_USERNAME.fullmatch(username):
            raise ValueError("نام کاربری یا پیوند کانال تلگرام نامعتبر است.")
        return TelegramRef(kind="username", value=username, raw=text)
    username = text[1:].strip() if text.startswith("@") else text
    if not _TG_USERNAME.fullmatch(username):
        raise ValueError("نام کاربری یا پیوند کانال تلگرام نامعتبر است.")
    return TelegramRef(kind="username", value=username, raw=text)


def parse_whatsapp_input(raw: str | None) -> WhatsAppRef:
    """Accept a WhatsApp channel URL, invite code, or chat JID (@newsletter, @g.us)."""

    text = (raw or "").strip()
    if not text:
        raise ValueError("شناسه کانال واتساپ خالی است.")
    if _WA_JID.fullmatch(text):
        user, _, host = text.partition("@")
        return WhatsAppRef(kind="jid", value=f"{user}@{host.lower()}", raw=text)
    lowered = text.lower()
    looks_url = "://" in text or lowered.startswith(
        ("whatsapp.com/", "www.whatsapp.com/", "wa.me/", "www.wa.me/", "chat.whatsapp.com/")
    )
    if looks_url:
        url = text if "://" in text else "https://" + text.lstrip("/")
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        segments = [item for item in (parts.path or "").split("/") if item]
        if host in {"whatsapp.com", "www.whatsapp.com", "wa.me", "www.wa.me"}:
            if len(segments) >= 2 and segments[0].lower() == "channel" and _WA_INVITE.fullmatch(segments[1]):
                return WhatsAppRef(kind="invite", value=segments[1], raw=text)
            raise ValueError("شناسه یا پیوند کانال واتساپ نامعتبر است.")
        if host == "chat.whatsapp.com":
            raise ValueError("پیوند گروه واتساپ پشتیبانی نمی‌شود. پیوند کانال (whatsapp.com/channel/…) را وارد کنید.")
        raise ValueError("شناسه یا پیوند کانال واتساپ نامعتبر است.")
    if _WA_INVITE.fullmatch(text):
        return WhatsAppRef(kind="invite", value=text, raw=text)
    raise ValueError("شناسه یا پیوند کانال واتساپ نامعتبر است.")



_TG_LINK_HOSTS = r"(?:t\.me|telegram\.me|telegram\.dog|tx\.me)"
_USERNAME_CHARS = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_YEH_KAF_MAP = str.maketrans({
    "\u064a": "\u06cc",  # ي -> ی
    "\u0649": "\u06cc",  # ى -> ی
    "\u0643": "\u06a9",  # ك -> ک
})
_INVISIBLE = set("\u200c\u200d\u200b\u2060\ufeff\ufe0f\ufe0e")
# http(s), www, and Telegram short links. $ and digits are not a URL by themselves.
_URL_SAFE = r"[^\s<>\[\](){}\"'`" + r"*_~]+"
_LINK_RE = re.compile(
    r"(?:https?://|www\.)" + _URL_SAFE
    + r"|(?:https?://)?(?:www\.)?" + _TG_LINK_HOSTS + r"/" + _URL_SAFE,
    re.IGNORECASE,
)
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_])@[A-Za-z][A-Za-z0-9_]{3,31}(?![A-Za-z0-9_])")
_TRAILING_URL_PUNCT = ".,;:!?،؛"


def source_usernames_for_cleanup(channel: dict | None) -> list[str]:
    """Usernames we should strip from copied text for this source channel."""

    if not channel:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for raw in (channel.get("username"), channel.get("external_id")):
        if not raw:
            continue
        candidate = str(raw).strip()
        if candidate.startswith("@"):
            candidate = candidate[1:].strip()
        try:
            ref = parse_telegram_input(str(raw))
            if ref.kind == "username":
                candidate = ref.value
        except ValueError:
            pass
        if not _USERNAME_CHARS.fullmatch(candidate):
            continue
        key = candidate.lower()
        if key in seen:
            continue
        seen.add(key)
        found.append(candidate)
    return found


def parse_cleanup_patterns(raw: str | None) -> list[tuple[str, str | re.Pattern[str]]]:
    """Each non-empty line is a literal; a line starting with ``re:`` is a regex."""

    patterns: list[tuple[str, str | re.Pattern[str]]] = []
    for line in (raw or "").splitlines():
        item = line.strip()
        if not item:
            continue
        if item.lower().startswith("re:"):
            expr = item[3:]
            try:
                patterns.append(("re", re.compile(expr)))
            except re.error as exc:
                raise ValueError(f"عبارت منظم نامعتبر است: {exc}") from exc
        else:
            patterns.append(("lit", item))
    return patterns


def _is_match_space(ch: str) -> bool:
    return ch.isspace() or ch in {"\xa0", "\u202f", "\u2007"}


def normalize_for_match(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Fold ی/ي, ک/ك, ZWNJ and whitespace; return (normalized, original spans)."""

    chars: list[str] = []
    spans: list[tuple[int, int]] = []
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if ch in _INVISIBLE:
            i += 1
            continue
        if _is_match_space(ch):
            j = i + 1
            while j < length and (_is_match_space(text[j]) or text[j] in _INVISIBLE):
                j += 1
            if chars and chars[-1] != " ":
                chars.append(" ")
                spans.append((i, j))
            i = j
            continue
        chars.append(ch.translate(_YEH_KAF_MAP))
        spans.append((i, i + 1))
        i += 1
    if chars and chars[-1] == " ":
        chars.pop()
        spans.pop()
    if chars and chars[0] == " ":
        chars.pop(0)
        spans.pop(0)
    return "".join(chars), spans


def _find_normalized(text: str, needle: str) -> list[tuple[int, int]]:
    hay, spans = normalize_for_match(text)
    pin, _ = normalize_for_match(needle)
    if not pin or not hay:
        return []
    found: list[tuple[int, int]] = []
    start = 0
    while start <= len(hay) - len(pin):
        idx = hay.find(pin, start)
        if idx < 0:
            break
        orig_start = spans[idx][0]
        orig_end = spans[idx + len(pin) - 1][1]
        found.append((orig_start, orig_end))
        start = idx + max(len(pin), 1)
    return found


def _expand_full_line_spans(text: str, spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """If a match ate a whole line, also drop the leftover newline."""

    expanded: list[tuple[int, int]] = []
    for start, end in spans:
        s, e = start, end
        while s > 0 and text[s - 1] in " \t":
            s -= 1
        while e < len(text) and text[e] in " \t":
            e += 1
        at_line_start = s == 0 or text[s - 1] == "\n"
        at_line_end = e == len(text) or text[e] == "\n"
        if at_line_start and at_line_end:
            if e < len(text) and text[e] == "\n":
                e += 1
            elif s > 0 and text[s - 1] == "\n":
                s -= 1
            expanded.append((s, e))
        else:
            expanded.append((start, end))
    return expanded


def _apply_span_removals(text: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return text
    ordered = sorted(spans, key=lambda item: item[0], reverse=True)
    body = text
    last_start = None
    for start, end in ordered:
        if last_start is not None:
            end = min(end, last_start)
        if end <= start:
            continue
        body = body[:start] + body[end:]
        last_start = start
    return body


def _strip_links_and_mentions(text: str) -> str:
    def keep_punct(match: re.Match[str]) -> str:
        url = match.group(0)
        trimmed = url.rstrip(_TRAILING_URL_PUNCT)
        return url[len(trimmed):]

    body = _LINK_RE.sub(keep_punct, text)
    return _MENTION_RE.sub("", body)


def _is_separator_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    return not any(ch.isalnum() for ch in stripped)


def _tidy_cleaned_text(body: str) -> str:
    lines = [re.sub(r"[ \t\u00a0]+", " ", line).rstrip() for line in body.splitlines()]
    out: list[str] = []
    blank = False
    for line in lines:
        if _is_separator_line(line):
            continue
        if not line.strip():
            if out and not blank:
                out.append("")
                blank = True
            continue
        out.append(line.strip())
        blank = False
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)



def _normalize_signature(raw: str | None) -> str:
    if not (raw or "").strip():
        return ""
    lines = (raw or "").splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def _peel_signature(body: str, sig: str) -> str:
    if not sig:
        return body
    for suffix in (f"\n\n{sig}", f"\n{sig}"):
        if body.endswith(suffix):
            return body[: -len(suffix)]
    if body == sig:
        return ""
    return body


def clean_copied_text(
    text: str | None,
    *,
    usernames: list[str] | None = None,
    extra_patterns: str | None = "",
    signature: str | None = "",
    replacement: str | None = "",
    remove_links: bool = True,
    cut_from: str | None = "",
) -> str:
    """Clean a copied post according to the route's text-cleanup settings.

    When ``remove_links`` is on (the default), every ``http(s)://`` and
    ``www.`` URL, Telegram short link, and ``@username`` mention is removed.
    ``$`` and digits that are not part of a URL are left untouched. Extra
    literal lines are matched after folding Persian/Arabic yeh/kaf, ZWNJ and
    whitespace; ``re:`` lines stay regular expressions. ``cut_from`` drops the
    first occurrence of that phrase and everything after it. Empty or
    punctuation/emoji-only lines are removed and 3+ newlines collapse to 2.
    WhatsApp formatting markers (``*`` ``_`` ``~`` backticks) are preserved.
    ``signature`` (also accepted as ``replacement``) is appended after all
    of that, separated by one blank line, and is never itself stripped of
    links or mentions. An empty body (a media-only post) becomes just the
    signature, for use as a caption.
    """

    body = text or ""
    sig = _normalize_signature(signature or replacement)
    body = _peel_signature(body, sig)
    if remove_links:
        body = _strip_links_and_mentions(body)
    for name in usernames or []:
        if remove_links or not name or not _USERNAME_CHARS.fullmatch(name):
            continue
        escaped = re.escape(name)
        mention = re.compile(rf"@{escaped}(?![\w])", re.IGNORECASE)
        link = re.compile(
            rf"(?:https?://)?(?:www\.)?{_TG_LINK_HOSTS}/(?:s/)?{escaped}(?:/\d+)?/?",
            re.IGNORECASE,
        )
        body = mention.sub("", body)
        body = link.sub("", body)
    removals: list[tuple[int, int]] = []
    for kind, value in parse_cleanup_patterns(extra_patterns):
        if kind == "re":
            assert isinstance(value, re.Pattern)
            for match in value.finditer(body):
                removals.append((match.start(), match.end()))
        else:
            removals.extend(_find_normalized(body, str(value)))
    body = _apply_span_removals(body, _expand_full_line_spans(body, removals))
    phrase = (cut_from or "").strip()
    if phrase:
        hits = _find_normalized(body, phrase)
        if hits:
            body = body[: hits[0][0]]
    body = _tidy_cleaned_text(body)
    if sig:
        return f"{body}\n\n{sig}" if body else sig
    return body


def chromium_args() -> list[str]:

    """Flags for a single low-memory Chromium on a 2 GB VPS.

    ``--single-process`` is intentionally absent: it crashes WhatsApp Web.
    The renderer count and V8 heap are capped instead.
    """

    return [
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--disable-software-rasterizer",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-component-extensions-with-background-pages",
        "--disable-default-apps",
        "--disable-sync",
        "--disable-translate",
        "--disable-domain-reliability",
        "--disable-client-side-phishing-detection",
        "--disable-hang-monitor",
        "--disable-features=Translate,TranslateUI,BackForwardCache,MediaRouter,OptimizationHints,AudioServiceOutOfProcess,InterestFeedContentSuggestions",
        "--renderer-process-limit=1",
        "--js-flags=--max-old-space-size=256",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
        "--metrics-recording-only",
        "--autoplay-policy=user-gesture-required",
    ]


def backoff_seconds(attempt: int, base: float, maximum: float, rng: random.Random | None = None) -> float:
    """Exponential backoff with up to 15% jitter. ``attempt`` is 1-based."""

    picker = rng.random if rng is not None else random.random
    delay = base * (2 ** max(0, attempt - 1))
    delay = min(float(maximum), float(delay))
    return delay + delay * 0.15 * picker()


def plan_failure(
    attempt: int,
    max_retries: int,
    *,
    permanent: bool,
    permanent_status: str,
    now: float,
    base: float,
    maximum: float,
    retry_after: float | None = None,
    rng: random.Random | None = None,
) -> tuple[str, float | None]:
    """Return ``(status, next_attempt_at)`` after one failed delivery.

    A permanent failure (unsupported type, protected channel, oversize media)
    never looks like success. Retries stop at ``max_retries`` and the job
    becomes ``dead`` with the error kept on the row.
    """

    if permanent:
        return permanent_status, None
    if attempt >= max_retries:
        return "dead", None
    delay = backoff_seconds(attempt, base, maximum, rng)
    if retry_after is not None:
        delay = max(delay, float(retry_after))
    return "retry", now + delay


def is_new_telegram(message_id: str, cursor_id: str | None, cursor_ready: bool) -> bool:
    if not cursor_ready:
        return False
    try:
        return int(message_id) > int(cursor_id or 0)
    except (TypeError, ValueError):
        return message_id != (cursor_id or "")


def is_new_whatsapp(
    message_id: str,
    timestamp: float,
    *,
    cursor_id: str | None,
    cursor_ts: float | None,
    seen_ids: set[str],
    cursor_ready: bool,
) -> bool:
    """True when a polled or event-delivered channel post is past the cursor.

    The cursor message itself is not new. Same-second siblings are new once.
    """

    if not cursor_ready:
        return False
    if not message_id or message_id == cursor_id or message_id in seen_ids:
        return False
    if cursor_ts is None:
        return True
    if timestamp > float(cursor_ts):
        return True
    if timestamp == float(cursor_ts):
        return True
    return False


def backfill_note(fetched: int, requested: int, platform: str) -> str | None:
    if requested <= 0 or fetched >= requested:
        return None
    if platform == "whatsapp":
        return (
            f"از {requested} پست درخواستی، {fetched} پست برگردانده شد. "
            "واتساپ تاریخچه کانال را حدود ۳۰ روز روی سرور نگه می‌دارد؛ "
            "اگر کانال قدیمی‌تر باشد یا پست کمتری داشته باشد، بقیه در دسترس نیست."
        )
    return (
        f"از {requested} پست درخواستی، {fetched} پست در کانال مبدأ وجود داشت."
    )


def safe_filename(name: str | None) -> str:
    base = (name or "file").replace("\\", "/").split("/")[-1]
    cleaned = re.sub(r"[^A-Za-z0-9._\-]+", "_", base).strip("._")[:80]
    return cleaned or "file"


def parse_proxy(url: str | None) -> dict | None:
    raw = (url or "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme not in {"socks5", "socks4", "http", "https"}:
        raise ValueError("proxy scheme must be socks5, socks4, http, or https")
    if not parts.hostname or not parts.port:
        raise ValueError("proxy needs a host and a port")
    return {
        "scheme": parts.scheme,
        "host": parts.hostname,
        "port": parts.port,
        "username": parts.username,
        "password": parts.password,
        "server": f"{parts.scheme}://{parts.hostname}:{parts.port}",
    }


_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"(?i)((?:password|passwd|panel_password|phone_code_hash|phone_code|login_code|api_hash)\s*[=:'\"]+\s*)([^\s'\"]+)"
        ),
        r"\1[redacted]",
    ),
    (re.compile(r"(://)([^/\s:@]+):([^/\s@]+)@"), r"\1[redacted]@"),
    (re.compile(r"\b1[A-Za-z0-9+/]{40,}={0,2}\b"), "[redacted-session]"),
]


def redact(text: str | None) -> str:
    if not text:
        return "" if text is None else text
    out = str(text)
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def mask_secret(value: str | None, keep: int = 2) -> str:
    if not value:
        return ""
    if len(value) <= keep:
        return "•" * len(value)
    return "•" * 8 + value[-keep:]


def channel_is_source(ch: dict) -> bool:
    role = ch.get("role") or "unknown"
    if role in {"source", "both"}:
        return True
    if role != "unknown":
        return False
    if ch.get("platform") == "telegram":
        return bool(ch.get("can_read", 1))
    return bool(ch.get("can_read"))


def channel_is_destination(ch: dict) -> bool:
    if ch.get("platform") != "whatsapp":
        return False
    role = ch.get("role") or "unknown"
    if role in {"destination", "both"}:
        return True
    if role != "unknown":
        return False
    return bool(ch.get("can_post"))


def sort_oldest(posts: list[NormalizedPost]) -> list[NormalizedPost]:
    def key(post: NormalizedPost):
        try:
            numeric = int(post.message_id)
        except (TypeError, ValueError):
            numeric = 0
        return (float(post.timestamp or 0), numeric, post.message_id)

    return sorted(posts, key=key)


Rng = Callable[[], float]
