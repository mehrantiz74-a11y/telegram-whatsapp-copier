# نصب

نصب و مدیریت کامل با یک اسکریپت متنی انجام می‌شود. راهنمای مرحله‌به‌مرحله در [README](../../README.md) است؛ این صفحه خلاصه‌ی فنی است.

## نصب

روی Ubuntu یا Debian، با کاربر root:

```bash
bash <(curl -Ls https://raw.githubusercontent.com/mehrantiz74-a11y/telegram-whatsapp-copier/main/install.sh)
```

منوی فارسی باز می‌شود. گزینه «۱) نصب» را بزنید. اسکریپت این کارها را می‌کند:

1. بررسی نیازمندی‌ها: root، Ubuntu/Debian، systemd، رم، فضای دیسک، اینترنت.
2. نصب بسته‌های سیستمی، ساخت سواپ ۲ گیگ اگر رم کم باشد (با `--no-swap` رد می‌شود).
3. گرفتن کد از گیت‌هاب در `/opt/channel-copier-src` و کپی به `/opt/channel-copier`.
4. ساخت venv، نصب وابستگی‌های پایتون، نصب Chromium و کتابخانه‌های آن.
5. ساخت کاربر سیستمی `channelcopier`، فایل تنظیمات `/etc/channel-copier.env` و سرویس systemd.
6. پرسیدن پورت، آدرس شنود و رمز پنل؛ در صورت تمایل ثبت api_id و api_hash.
7. ساخت فرمان `copier`.

## نصب بدون پرسش

```bash
PANEL_PASSWORD='یک-رمز-حداقل-ده-نویسه' PANEL_PORT=8787 \
  bash <(curl -Ls https://raw.githubusercontent.com/mehrantiz74-a11y/telegram-whatsapp-copier/main/install.sh) install --yes
```

متغیرهای اختیاری: `PANEL_HOST`، `TELEGRAM_API_ID`، `TELEGRAM_API_HASH`. اگر `PANEL_PASSWORD` ندهید، رمز تصادفی ساخته و یک بار نمایش داده می‌شود.

## آدرس‌ها و مسیرها

| چیز | مسیر |
|---|---|
| برنامه | `/opt/channel-copier` |
| کد گرفته‌شده از گیت‌هاب | `/opt/channel-copier-src` |
| داده (دیتابیس، نشست تلگرام، پروفایل واتساپ) | `/var/lib/channel-copier` |
| تنظیمات | `/etc/channel-copier.env` |
| سرویس | `channel-copier` |
| پشتیبان‌ها | `/root/channel-copier-backups` |

## آپدیت

```bash
copier update
```

دیتابیس، نشست تلگرام و پروفایل واتساپ نگه داشته می‌شوند و QR دوباره لازم نیست.

## حذف

```bash
copier uninstall            # می‌پرسد داده‌ها بماند یا پاک شود
copier uninstall --purge    # همه چیز، از جمله داده‌ها
```

## اجرای دستی برای توسعه

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest -q
```
