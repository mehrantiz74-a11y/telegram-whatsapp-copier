#!/usr/bin/env python3
"""Operator checklist for live Telegram and WhatsApp accounts.

Tests 1–17 cover the acceptance checks from the product requirements.
This machine did not have the original Persian spec file on disk, so the
numbering follows those requirements rather than a missing document.

Nothing here marks a live send as passed unless you confirm it.
Use --list to print the checklist, or run with no arguments to record answers.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

TESTS = [
    (1, "panel", "نصب، بالا آمدن سرویس، و ورود به پنل با رمز."),
    (2, "telegram", "ورود تلگرام از پنل: api_id، api_hash، شماره، کد، و در صورت نیاز رمز دومرحله‌ای."),
    (3, "whatsapp", "QR واتساپ دیده شود، اسکن شود، و بعد از ری‌استارت سرویس بدون QR دوباره متصل بماند."),
    (4, "channels", "فهرست کانال تلگرام و کانال واتساپ (دنبال‌شده و تحت مالکیت) در پنل بیاید."),
    (5, "route", "ساخت مسیر تلگرام → کانال واتساپ و خاموش/روشن کردن آن."),
    (6, "route", "ساخت مسیر کانال واتساپ دنبال‌شده → کانال واتساپ خودتان."),
    (7, "live", "یک پست متنی تازه تلگرام در مقصد ظاهر شود و در تاریخچه «sent» با شناسه مقصد ثبت شود."),
    (8, "live", "عکس، ویدیو یا صدا کپی شود. PDF یا سند در تاریخچه خطای صریح بگیرد و بی‌صدا حذف نشود."),
    (9, "album", "آلبوم چندرسانه‌ای به همان ترتیب، موردبه‌مورد، در کانال مقصد برود."),
    (10, "backfill", "بک‌فیل ۱۰ پست از قدیم به جدید انجام شود."),
    (11, "backfill", "بک‌فیل ۲۰، و اگر کمتر برگشت هشدار حدود ۳۰ روز تاریخچه واتساپ در پنل دیده شود."),
    (12, "dedup", "همان پست دوباره ارسال نشود (پایش مجدد یا ری‌استارت)."),
    (13, "priority", "حین بک‌فیل، پست جدید زودتر از باقی‌مانده بک‌فیل در صف جلو بیفتد."),
    (14, "retry", "قطع کوتاه شبکه یا خطای موقت با تأخیر فزاینده دوباره تلاش شود و در تاریخچه بماند."),
    (15, "isolation", "خراب بودن یک مسیر، مسیر دیگر را متوقف نکند. ارسال‌ها از یک صف نرخ‌محدود عبور کنند."),
    (16, "recovery", "ری‌استارت سرویس وسط کار، پست‌های داخل صف را گم نکند. بعد از بالا آمدن ارسال ادامه یابد."),
    (17, "ops", "کانال noforwards خطای صریح بدهد. پشتیبان گرفته شود و بازیابی، مسیرها را برگرداند. لاگ سلامت قابل دیدن باشد."),
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Live acceptance checklist")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--report", type=Path, default=Path("live-test-report.json"))
    args = parser.parse_args()
    if args.list or not sys.stdin.isatty():
        for number, area, text in TESTS:
            print(f"{number}. [{area}] {text}")
        if args.list or not sys.stdin.isatty():
            if not sys.stdin.isatty() and not args.list:
                print("\nstdin is not a terminal. Re-run on the VPS in an interactive shell to record pass/fail.", file=sys.stderr)
            return 0
    results = []
    print("برای هر مورد: p = قبول، f = رد، s = انجام نشده. توضیح کوتاه اختیاری است.")
    for number, area, text in TESTS:
        print(f"\n{number}. {text}")
        while True:
            answer = input("نتیجه [p/f/s]: ").strip().lower()
            if answer in {"p", "f", "s"}:
                break
        note = input("یادداشت: ").strip()
        results.append(
            {
                "id": number,
                "area": area,
                "text": text,
                "result": {"p": "pass", "f": "fail", "s": "pending_live"}[answer],
                "note": note,
            }
        )
    payload = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "note": "Recorded by the operator on a machine with real accounts. Not filled by the installer.",
        "tests": results,
    }
    args.report.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
