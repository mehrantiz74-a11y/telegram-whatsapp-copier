"""Strip source-channel signatures from copied Telegram text."""

import json
import sqlite3

import pytest

from app.db import Repository
from app.domain import (
    PRIORITY_LIVE,
    NormalizedPost,
    Part,
    clean_copied_text,
    parse_cleanup_patterns,
    source_usernames_for_cleanup,
)

USERNAME = "OfficialPersiaTwiter"


@pytest.mark.parametrize(
    "raw",
    [
        "خبر مهم\n\n@OfficialPersiaTwiter",
        "خبر مهم\n@officialpersiatwiter",
        "خبر مهم\nhttps://t.me/OfficialPersiaTwiter",
        "خبر مهم\nhttp://t.me/OfficialPersiaTwiter",
        "خبر مهم\nt.me/OfficialPersiaTwiter",
        "خبر مهم\nhttps://t.me/s/OfficialPersiaTwiter",
        "خبر مهم\nhttps://telegram.me/OfficialPersiaTwiter",
        "خبر مهم\nhttps://t.me/OfficialPersiaTwiter/12",
        "خبر مهم\nhttps://t.me/s/OfficialPersiaTwiter/12/",
        "خبر مهم https://T.ME/OfficialPersiaTwiter",
    ],
)
def test_default_strip_of_source_mention_and_links(raw):
    cleaned = clean_copied_text(raw, usernames=[USERNAME])
    assert "OfficialPersiaTwiter" not in cleaned
    assert "t.me" not in cleaned.lower()
    assert cleaned == "خبر مهم"


def test_trailing_empty_lines_are_removed():
    raw = "متن اصلی\n\n@OfficialPersiaTwiter\n\n\n"
    assert clean_copied_text(raw, usernames=[USERNAME]) == "متن اصلی"


def test_does_not_eat_similar_usernames_when_link_removal_is_off():
    raw = "به @OfficialPersiaTwiter2 و @OfficialPersiaTwiter نگاه کنید"
    cleaned = clean_copied_text(raw, usernames=[USERNAME], remove_links=False)
    assert "@OfficialPersiaTwiter2" in cleaned
    assert cleaned == "به @OfficialPersiaTwiter2 و نگاه کنید"


def test_remove_links_strips_every_mention():
    raw = "به @OfficialPersiaTwiter2 و @OfficialPersiaTwiter نگاه کنید"
    cleaned = clean_copied_text(raw, usernames=[USERNAME], remove_links=True)
    assert "@" not in cleaned
    assert cleaned == "به و نگاه کنید"


def test_extra_literal_signature_and_replacement():
    raw = "گزارش روز\n》Léo《\n@OfficialPersiaTwiter\n"
    cleaned = clean_copied_text(
        raw,
        usernames=[USERNAME],
        extra_patterns="》Léo《",
        replacement="@DestChannel",
    )
    assert cleaned == "گزارش روز\n\n@DestChannel"
    assert "Léo" not in cleaned
    again = clean_copied_text(cleaned, usernames=[USERNAME], replacement="@DestChannel")
    assert again == "گزارش روز\n\n@DestChannel"


def test_extra_regex_pattern():
    raw = "سلام AAA و BBB"
    cleaned = clean_copied_text(raw, extra_patterns="re:A+")
    assert cleaned == "سلام و BBB"


def test_invalid_regex_is_rejected():
    with pytest.raises(ValueError):
        parse_cleanup_patterns("re:[")


def test_source_usernames_from_channel_row():
    names = source_usernames_for_cleanup(
        {"username": "OfficialPersiaTwiter", "external_id": "-1001007801221"}
    )
    assert names == ["OfficialPersiaTwiter"]
    names = source_usernames_for_cleanup(
        {"username": None, "external_id": "https://t.me/s/OfficialPersiaTwiter"}
    )
    assert names == ["OfficialPersiaTwiter"]


def test_ingest_stores_cleaned_text_and_leaves_sent_jobs_alone(tmp_path):
    repo = Repository(tmp_path / "copier.db")
    source = repo.upsert_channel(
        {
            "platform": "telegram",
            "external_id": "-1001",
            "username": "OfficialPersiaTwiter",
            "role": "source",
            "can_read": True,
        }
    )
    dest = repo.upsert_channel(
        {
            "platform": "whatsapp",
            "external_id": "x@newsletter",
            "role": "destination",
            "can_post": True,
        }
    )
    route_id = repo.create_route(
        "r", source, dest, 0, True, cleanup_enabled=True, cleanup_replacement="@Dest"
    )
    post = NormalizedPost(
        platform="telegram",
        channel_external_id="-1001",
        message_id="10",
        timestamp=1,
        parts=[Part(index=0, kind="text", text="سلام\n\n@OfficialPersiaTwiter\n")],
    )
    repo.ingest(post, priority=PRIORITY_LIVE, limit_bytes=10_000, origin="live")
    job = repo.claim_next()
    payload = json.loads(job["payload_json"])
    assert payload["text"] == "سلام\n\n@Dest"
    repo.mark_sent(job["id"], "wa-1")
    repo.update_route_cleanup(route_id, cleanup_enabled=True, cleanup_replacement="@Other")
    row = sqlite3.connect(tmp_path / "copier.db").execute(
        "SELECT payload_json, dest_message_id, status FROM jobs WHERE id=?", (job["id"],)
    ).fetchone()
    assert row[1] == "wa-1"
    assert row[2] == "sent"
    assert "@Dest" in row[0] and "@Other" not in row[0]
    repo.close()


GOLD_SAMPLE = """🔺طلای ۱۸ عیار: 25,844,000 تومان
🟡نقره: 443,000 تومان
🟡سکه بهار آزادی: 253,990,000 تومان
🟡سکه امامی: 261,415,000 تومان
🟡نیم سکه: 138,650,000 تومان
🟡ربع سکه: 75,070,000 تومان
🔺اونس طلا: 3,609$

ساعت: ۱۱:۰۱
تاریخ: ۱۴۰۵/۰۹/۱۱
اکوگلد مرجع قیمت طلا
⚠️ (قبل ورود به سایت vpn خود را خاموش کنید)"""

GOLD_EXPECTED = """🔺طلای ۱۸ عیار: 25,844,000 تومان
🟡نقره: 443,000 تومان
🟡سکه بهار آزادی: 253,990,000 تومان
🟡سکه امامی: 261,415,000 تومان
🟡نیم سکه: 138,650,000 تومان
🟡ربع سکه: 75,070,000 تومان
🔺اونس طلا: 3,609$

ساعت: ۱۱:۰۱
تاریخ: ۱۴۰۵/۰۹/۱۱"""

GOLD_REMOVAL_LINES = "اکوگلد مرجع قیمت طلا\n⚠️ (قبل ورود به سایت vpn خود را خاموش کنید)"


def test_gold_sample_removal_lines_end_at_date():
    cleaned = clean_copied_text(
        GOLD_SAMPLE,
        extra_patterns=GOLD_REMOVAL_LINES,
        remove_links=True,
    )
    assert cleaned == GOLD_EXPECTED
    assert cleaned.endswith("تاریخ: ۱۴۰۵/۰۹/۱۱")
    assert "🔺اونس طلا: 3,609$" in cleaned
    assert "اکوگلد" not in cleaned
    assert "vpn" not in cleaned


def test_gold_sample_cut_from_phrase_ends_at_date():
    cleaned = clean_copied_text(GOLD_SAMPLE, cut_from="اکوگلد", remove_links=True)
    assert cleaned == GOLD_EXPECTED
    assert cleaned.endswith("تاریخ: ۱۴۰۵/۰۹/۱۱")
    assert "🔺اونس طلا: 3,609$" in cleaned
    assert "اکوگلد" not in cleaned


def test_link_removal_does_not_mangle_dollar_and_digits():
    raw = "قیمت 3,609$ را ببینید https://example.com/gold و www.test.com/x"
    cleaned = clean_copied_text(raw, remove_links=True)
    assert "3,609$" in cleaned
    assert "https://" not in cleaned
    assert "www.test.com" not in cleaned
    assert cleaned == "قیمت 3,609$ را ببینید و"


def test_remove_links_strips_urls_mentions_and_separator_lines():
    raw = (
        "خبر *مهم*\n"
        "https://example.com/a\n"
        "www.example.org/b\n"
        "t.me/SomeUser\n"
        "telegram.me/SomeUser\n"
        "@SomeUser\n"
        "━━━━━━\n"
        "ادامه _متن_\n"
        "\n\n\n"
        "پایان ~تمام~"
    )
    cleaned = clean_copied_text(raw, remove_links=True)
    assert "http" not in cleaned.lower()
    assert "www." not in cleaned
    assert "t.me" not in cleaned
    assert "@SomeUser" not in cleaned
    assert "━━━━━━" not in cleaned
    assert "*مهم*" in cleaned
    assert "_متن_" in cleaned
    assert "~تمام~" in cleaned
    assert "\n\n\n" not in cleaned
    assert cleaned == "خبر *مهم*\n\nادامه _متن_\n\nپایان ~تمام~"


def test_literal_removal_normalizes_yeh_kaf_zwnj_and_whitespace():
    # Arabic ي/ك, ZWNJ, and extra spaces should still match the Persian phrase.
    raw = "شروع\nاكوگل\u200cد   مرجع   قیمت طلا\nپایان"
    cleaned = clean_copied_text(
        raw,
        extra_patterns="اکوگلد مرجع قیمت طلا",
        remove_links=False,
    )
    assert cleaned == "شروع\nپایان"
    assert "مرجع" not in cleaned


def test_channel_signature_appended_after_cleanup_and_not_stripped():
    raw = "گزارش روز\nhttps://t.me/SourceChan\n@SourceChan"
    sig = "@MyChannel\nhttps://t.me/MyChannel"
    cleaned = clean_copied_text(
        raw,
        remove_links=True,
        signature=sig,
    )
    assert cleaned == "گزارش روز\n\n@MyChannel\nhttps://t.me/MyChannel"
    again = clean_copied_text(cleaned, remove_links=True, signature=sig)
    assert again == cleaned


def test_empty_signature_is_omitted():
    assert clean_copied_text("متن", signature="  \n  ") == "متن"


def test_media_only_ingest_uses_signature_as_caption(tmp_path):
    repo = Repository(tmp_path / "copier.db")
    source = repo.upsert_channel(
        {
            "platform": "telegram",
            "external_id": "-1001",
            "username": "OfficialPersiaTwiter",
            "role": "source",
            "can_read": True,
        }
    )
    dest = repo.upsert_channel(
        {
            "platform": "whatsapp",
            "external_id": "x@newsletter",
            "role": "destination",
            "can_post": True,
        }
    )
    repo.create_route(
        "r",
        source,
        dest,
        0,
        True,
        cleanup_enabled=True,
        cleanup_replacement="@MyChannel\nhttps://t.me/MyChannel",
    )
    post = NormalizedPost(
        platform="telegram",
        channel_external_id="-1001",
        message_id="11",
        timestamp=1,
        parts=[Part(index=0, kind="image", caption="", mime="image/jpeg", filename="a.jpg", size=10)],
    )
    repo.ingest(post, priority=PRIORITY_LIVE, limit_bytes=10_000, origin="live")
    job = repo.claim_next()
    payload = json.loads(job["payload_json"])
    assert payload["caption"] == "@MyChannel\nhttps://t.me/MyChannel"
    assert "@MyChannel" in payload["caption"]
    assert "https://t.me/MyChannel" in payload["caption"]
    repo.close()
