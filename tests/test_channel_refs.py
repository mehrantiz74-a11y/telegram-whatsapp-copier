"""Parsing and caching of Telegram/WhatsApp channel locators entered in the panel."""

import pytest

from app.domain import parse_telegram_input, parse_whatsapp_input
from app.db import Repository


@pytest.mark.parametrize(
    "raw, kind, value",
    [
        ("https://t.me/OfficialPersiaTwiter", "username", "OfficialPersiaTwiter"),
        ("http://t.me/OfficialPersiaTwiter", "username", "OfficialPersiaTwiter"),
        ("https://telegram.me/OfficialPersiaTwiter", "username", "OfficialPersiaTwiter"),
        ("https://t.me/s/OfficialPersiaTwiter", "username", "OfficialPersiaTwiter"),
        ("https://t.me/s/OfficialPersiaTwiter/12", "username", "OfficialPersiaTwiter"),
        ("https://t.me/OfficialPersiaTwiter/99", "username", "OfficialPersiaTwiter"),
        ("https://www.t.me/OfficialPersiaTwiter/", "username", "OfficialPersiaTwiter"),
        ("t.me/OfficialPersiaTwiter", "username", "OfficialPersiaTwiter"),
        ("@OfficialPersiaTwiter", "username", "OfficialPersiaTwiter"),
        ("OfficialPersiaTwiter", "username", "OfficialPersiaTwiter"),
        ("-1001234567890", "id", "-1001234567890"),
        ("1234567890", "id", "1234567890"),
        ("https://t.me/c/1234567890/88", "id", "-1001234567890"),
        ("https://t.me/c/1234567890", "id", "-1001234567890"),
    ],
)
def test_parse_telegram_input_accepts_urls_usernames_and_ids(raw, kind, value):
    ref = parse_telegram_input(raw)
    assert ref.kind == kind
    assert ref.value == value


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "https://example.com/foo",
        "https://t.me/joinchat/AAAAAEeeee",
        "https://t.me/+InviteHash",
        "https://t.me/",
        "@@bad",
        "1ab",
        "ab",
    ],
)
def test_parse_telegram_input_rejects_private_or_invalid(raw):
    with pytest.raises(ValueError) as caught:
        parse_telegram_input(raw)
    assert str(caught.value)
    # Operator-visible errors stay in Persian.
    assert any("؀" <= ch <= "ۿ" for ch in str(caught.value))


def test_parse_telegram_private_invite_has_clear_message():
    with pytest.raises(ValueError) as caught:
        parse_telegram_input("https://t.me/+SecretInvite")
    assert "خصوصی" in str(caught.value)


@pytest.mark.parametrize(
    "raw, kind, value",
    [
        (
            "https://whatsapp.com/channel/0029Vawk7VzCsU9LDr4Fpr0m",
            "invite",
            "0029Vawk7VzCsU9LDr4Fpr0m",
        ),
        (
            "https://www.whatsapp.com/channel/0029Vawk7VzCsU9LDr4Fpr0m",
            "invite",
            "0029Vawk7VzCsU9LDr4Fpr0m",
        ),
        (
            "https://wa.me/channel/0029Vawk7VzCsU9LDr4Fpr0m",
            "invite",
            "0029Vawk7VzCsU9LDr4Fpr0m",
        ),
        ("0029Vawk7VzCsU9LDr4Fpr0m", "invite", "0029Vawk7VzCsU9LDr4Fpr0m"),
        ("1234567890@newsletter", "jid", "1234567890@newsletter"),
        ("abc@newsletter", "jid", "abc@newsletter"),
        ("12036301@g.us", "jid", "12036301@g.us"),
        ("98912@c.us", "jid", "98912@c.us"),
    ],
)
def test_parse_whatsapp_input_accepts_urls_invites_and_jids(raw, kind, value):
    ref = parse_whatsapp_input(raw)
    assert ref.kind == kind
    assert ref.value == value


@pytest.mark.parametrize(
    "raw",
    ["", "https://example.com/channel/x", "https://chat.whatsapp.com/InviteHereTooLong", "not-a-ref"],
)
def test_parse_whatsapp_input_rejects_invalid(raw):
    with pytest.raises(ValueError) as caught:
        parse_whatsapp_input(raw)
    assert any("؀" <= ch <= "ۿ" for ch in str(caught.value))


def test_remember_channel_external_id_updates_row(tmp_path):
    repo = Repository(tmp_path / "copier.db")
    channel_id = repo.upsert_channel(
        {
            "platform": "telegram",
            "external_id": "https://t.me/OfficialPersiaTwiter",
            "title": "توییتر",
            "role": "source",
            "can_read": True,
        }
    )
    repo.remember_channel_external_id(
        channel_id,
        "-100111",
        username="OfficialPersiaTwiter",
        title="Official Persia Twitter",
    )
    row = repo.get_channel(channel_id)
    assert row["external_id"] == "-100111"
    assert row["username"] == "OfficialPersiaTwiter"
    assert row["title"] == "Official Persia Twitter"
    assert repo.get_channel_by_external("telegram", "-100111")["id"] == channel_id
    # A second remember with the same id is a no-op conflict-wise.
    repo.remember_channel_external_id(channel_id, "-100111", username="OfficialPersiaTwiter")
    assert repo.get_channel(channel_id)["external_id"] == "-100111"
