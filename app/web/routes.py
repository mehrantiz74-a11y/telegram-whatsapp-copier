"""Persian RTL panel and the small JSON endpoints the page script polls."""

from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import quote, unquote

from fastapi import APIRouter, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from app.config import SETTING_SPECS, effective_settings, parse_setting
from app.domain import channel_is_destination, channel_is_source, clean_copied_text, parse_proxy, parse_telegram_input, parse_whatsapp_input
from app.security import hash_token, new_csrf_token, new_session_token, password_ok, tokens_match, verify_password

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
SESSION_SECONDS = 7 * 24 * 3600
LOCKOUT_WINDOW = 15 * 60
LOCKOUT_LIMIT = 5

TG_LABELS = {
    "unconfigured": "پیکربندی نشده",
    "needs_login": "نیاز به ورود",
    "code_required": "منتظر کد ورود",
    "password_required": "منتظر رمز دومرحله‌ای",
    "connected": "متصل",
    "connecting": "در حال اتصال",
    "reconnecting": "قطع موقت؛ در حال اتصال دوباره",
    "session_revoked": "نشست باطل شده؛ ورود دوباره لازم است",
    "error": "خطا",
}
WA_LABELS = {
    "stopped": "خاموش",
    "starting": "در حال بالا آمدن",
    "qr": "منتظر اسکن QR",
    "connected": "متصل",
    "disconnected": "قطع",
    "error": "خطا",
    "unknown": "نامشخص",
}


def install(app: FastAPI) -> None:
    router = APIRouter()

    @router.get("/healthz")
    def healthz():
        """ok=false (HTTP 503) when work stopped flowing, not only when a socket is down."""
        engine = app.state.engine
        body = {"ok": True}
        if engine is not None:
            body["telegram"] = engine.tg.state
            if engine.tg.state not in {"connected", "unconfigured"}:
                body["telegram_down_seconds"] = engine.tg.connection_info()["down_seconds"]
            body["whatsapp"] = engine.wa.state if engine.wa is not None else "stopped"
            report_fn = getattr(engine, "health_report", None)
            if report_fn is not None:
                report = report_fn()
                body["ok"] = bool(report["ok"])
                body["problems"] = [problem["code"] for problem in report["problems"]]
                body["last_poll_age_seconds"] = report["last_poll_age_seconds"]
                body["backlog"] = report["backlog"]["pending"]
                body["sender_idle_seconds"] = report["sender_idle_seconds"]
                if not body["ok"]:
                    body["banner"] = engine.banner(report)["text"] if engine.banner(report) else ""
                    return JSONResponse(body, status_code=503)
        return body

    @router.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        if request.state.session:
            return RedirectResponse("/", 303)
        return TEMPLATES.TemplateResponse(request, "login.html", _ctx(request))

    @router.post("/login")
    def login(request: Request, password: str = Form("")):
        ip = request.client.host if request.client else "unknown"
        repo = app.state.repo
        if repo.recent_failures(ip, time.time() - LOCKOUT_WINDOW) >= LOCKOUT_LIMIT:
            return _login_error(request, "تلاش‌های ناموفق زیاد بوده. چند دقیقه بعد دوباره وارد شوید.", 429)
        if not verify_password(password, repo.password_hash()):
            repo.record_login(ip, False)
            return _login_error(request, "رمز پنل نادرست است.", 401)
        repo.record_login(ip, True)
        token = new_session_token()
        csrf = new_csrf_token()
        repo.create_session(hash_token(token), csrf, time.time() + SESSION_SECONDS)
        response = RedirectResponse("/", 303)
        response.set_cookie(
            "session",
            token,
            httponly=True,
            samesite="lax",
            secure=app.state.boot.secure_cookie,
            max_age=SESSION_SECONDS,
            path="/",
        )
        return response

    @router.post("/logout")
    def logout(request: Request, csrf: str = Form("")):
        _require_csrf(request, csrf)
        token = request.cookies.get("session")
        if token:
            app.state.repo.delete_session(hash_token(token))
        response = RedirectResponse("/login", 303)
        response.delete_cookie("session", path="/")
        return response

    @router.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        _require_page(request)
        repo = app.state.repo
        routes = repo.list_routes()
        return TEMPLATES.TemplateResponse(
            request,
            "dashboard.html",
            _ctx(
                request,
                routes=routes,
                partials=[route for route in routes if route.get("backfill_status") == "partial"],
                errors=repo.list_history(status="error", limit=8),
                status=_status(app),
                labels=_labels(),
            ),
        )

    @router.get("/routes", response_class=HTMLResponse)
    def routes_page(request: Request):
        _require_page(request)
        repo = app.state.repo
        channels = repo.list_channels()
        return TEMPLATES.TemplateResponse(
            request,
            "routes.html",
            _ctx(
                request,
                routes=repo.list_routes(),
                sources=[ch for ch in channels if channel_is_source(ch)],
                destinations=[ch for ch in channels if channel_is_destination(ch)],
            ),
        )

    @router.post("/routes")
    def create_route(
        request: Request,
        name: str = Form(...),
        source_id: str = Form(""),
        dest_id: str = Form(""),
        backfill_count: int = Form(0),
        enabled: str | None = Form(None),
        cleanup_enabled: str | None = Form(None),
        cleanup_patterns: str = Form(""),
        cleanup_replacement: str = Form(""),
        cleanup_cut_from: str = Form(""),
    ):
        _require_csrf(request)
        if not str(source_id).strip():
            return _back(request, "/routes", "مبدأ را انتخاب کنید.")
        if not str(dest_id).strip():
            return _back(request, "/routes", "مقصد واتساپ را انتخاب کنید.")
        try:
            app.state.repo.create_route(
                name,
                int(source_id),
                int(dest_id),
                backfill_count,
                enabled is not None,
                cleanup_enabled=cleanup_enabled is not None,
                cleanup_patterns=cleanup_patterns,
                cleanup_replacement=cleanup_replacement,
                cleanup_cut_from=cleanup_cut_from,
            )
            return _back(request, "/routes", "مسیر ذخیره شد.")
        except ValueError as exc:
            return _back(request, "/routes", str(exc))

    @router.post("/routes/{route_id}/cleanup")
    def update_cleanup(
        request: Request,
        route_id: int,
        cleanup_enabled: str | None = Form(None),
        cleanup_patterns: str = Form(""),
        cleanup_replacement: str = Form(""),
        cleanup_cut_from: str = Form(""),
    ):
        _require_csrf(request)
        try:
            app.state.repo.update_route_cleanup(
                route_id,
                cleanup_enabled=cleanup_enabled is not None,
                cleanup_patterns=cleanup_patterns,
                cleanup_replacement=cleanup_replacement,
                cleanup_cut_from=cleanup_cut_from,
            )
        except ValueError as exc:
            return _back(request, "/routes", str(exc))
        return _back(request, "/routes", "پاکسازی متن مسیر ذخیره شد.")

    @router.post("/routes/{route_id}/destination")
    def update_destination(request: Request, route_id: int, dest_id: str = Form("")):
        _require_csrf(request)
        if not str(dest_id).strip():
            return _back(request, "/routes", "مقصد واتساپ را انتخاب کنید.")
        try:
            app.state.repo.update_route_destination(route_id, int(dest_id))
        except ValueError as exc:
            return _back(request, "/routes", str(exc))
        return _back(request, "/routes", "مقصد مسیر ذخیره شد.")

    @router.post("/routes/preview")
    async def preview_cleanup(request: Request):
        form = await request.form()
        _require_csrf(request, str(form.get("csrf") or request.headers.get("x-csrf-token") or ""))
        try:
            cleaned = clean_copied_text(
                str(form.get("preview_text") or ""),
                extra_patterns=str(form.get("cleanup_patterns") or ""),
                signature=str(form.get("cleanup_replacement") or ""),
                remove_links=form.get("cleanup_enabled") is not None,
                cut_from=str(form.get("cleanup_cut_from") or ""),
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "cleaned": cleaned})

    @router.post("/routes/{route_id}/toggle")
    def toggle_route(request: Request, route_id: int, enabled: int = Form(...)):
        _require_csrf(request)
        try:
            app.state.repo.set_route_enabled(route_id, bool(enabled))
        except ValueError as exc:
            return _back(request, "/routes", str(exc))
        return _back(request, "/routes", "وضعیت مسیر به‌روز شد.")

    @router.post("/routes/{route_id}/delete")
    def delete_route(request: Request, route_id: int, csrf: str = Form("")):
        _require_csrf(request, csrf)
        try:
            app.state.repo.soft_delete_route(route_id)
        except ValueError as exc:
            return _back(request, "/routes", str(exc))
        return _back(request, "/routes", "مسیر حذف شد. تاریخچه ارسال باقی می‌ماند.")

    @router.post("/routes/{route_id}/backfill")
    def rerun_backfill(request: Request, route_id: int, count: int = Form(...)):
        _require_csrf(request)
        try:
            app.state.repo.request_backfill(route_id, count)
        except ValueError as exc:
            return _back(request, "/routes", str(exc))
        return _back(request, "/routes", "بک‌فیل در صف قرار گرفت. پست تکراری دوباره ارسال نمی‌شود.")

    @router.get("/channels", response_class=HTMLResponse)
    def channels_page(request: Request):
        _require_page(request)
        return TEMPLATES.TemplateResponse(
            request,
            "channels.html",
            _ctx(request, channels=app.state.repo.list_channels()),
        )

    @router.post("/channels/discover")
    async def discover(request: Request, csrf: str = Form("")):
        _require_csrf(request, csrf)
        engine = app.state.engine
        if engine is None:
            return _back(request, "/channels", "موتور روشن نیست؛ کشف کانال انجام نشد.")
        result = await engine.discover()
        errors = "؛ ".join(result["errors"]) if result["errors"] else "خطایی گزارش نشد"
        return _back(request, "/channels", f"فهرست به‌روز شد ({result['added']} مورد). {errors}")

    @router.post("/channels")
    def add_channel(
        request: Request,
        platform: str = Form(...),
        external_id: str = Form(...),
        title: str = Form(""),
        role: str = Form("unknown"),
    ):
        _require_csrf(request)
        if platform not in {"telegram", "whatsapp"}:
            return _back(request, "/channels", "سکو نامعتبر است.")
        external_id = external_id.strip()
        if not external_id:
            return _back(request, "/channels", "شناسه کانال خالی است.")
        username = None
        try:
            if platform == "telegram":
                ref = parse_telegram_input(external_id)
                external_id = ref.value
                username = ref.value if ref.kind == "username" else None
            else:
                ref = parse_whatsapp_input(external_id)
                external_id = ref.value
        except ValueError as exc:
            return _back(request, "/channels", str(exc))
        app.state.repo.upsert_channel(
            {
                "platform": platform,
                "external_id": external_id,
                "title": title.strip() or external_id,
                "username": username,
                "role": role if role in {"source", "destination", "both", "unknown"} else "unknown",
                "role_locked": True,
                "can_read": True,
                "can_post": platform == "whatsapp" and role in {"destination", "both"},
            }
        )
        return _back(request, "/channels", "کانال ثبت شد.")

    @router.post("/channels/{channel_id}/role")
    def set_role(request: Request, channel_id: int, role: str = Form(...)):
        _require_csrf(request)
        try:
            app.state.repo.set_channel_role(channel_id, role)
        except ValueError as exc:
            return _back(request, "/channels", str(exc))
        return _back(request, "/channels", "نقش کانال قفل شد و کشف خودکار آن را عوض نمی‌کند.")

    @router.get("/history", response_class=HTMLResponse)
    def history_page(request: Request, route_id: int | None = None, status: str = "", offset: int = 0):
        _require_page(request)
        rows = app.state.repo.list_history(route_id=route_id, status=status or None, limit=50, offset=max(0, offset))
        return TEMPLATES.TemplateResponse(
            request,
            "history.html",
            _ctx(request, rows=rows, routes=app.state.repo.list_routes(), route_id=route_id, status=status, offset=offset),
        )

    @router.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        _require_page(request)
        stored = app.state.repo.all_settings()
        return TEMPLATES.TemplateResponse(
            request,
            "settings.html",
            _ctx(
                request,
                specs=SETTING_SPECS,
                values=effective_settings(stored),
                api_id_set=bool(stored.get("telegram_api_id")),
                api_hash_set=bool(stored.get("telegram_api_hash")),
                status=_status(app),
                labels=_labels(),
            ),
        )

    @router.post("/settings")
    async def save_settings(request: Request):
        form = await request.form()
        _require_csrf(request, str(form.get("csrf") or ""))
        repo = app.state.repo
        current = form.get("current_password") or ""
        new_password = form.get("new_password") or ""
        if new_password:
            problem = password_ok(str(new_password))
            if problem or not verify_password(str(current), repo.password_hash()):
                return _back(request, "/settings", problem or "رمز فعلی نادرست است. تنظیمات ذخیره نشد.")
            repo.set_password(str(new_password))
        for key, spec in SETTING_SPECS.items():
            if spec.kind == "bool":
                repo.set_setting(key, "1" if form.get(key) else "0")
                continue
            if key not in form:
                continue
            raw = str(form.get(key) or "")
            if spec.kind == "str" and raw == "" and key not in {"telegram_proxy", "whatsapp_proxy", "sidecar_url"}:
                continue
            try:
                if key in {"telegram_proxy", "whatsapp_proxy"} and raw.strip():
                    parse_proxy(raw.strip())
                value = parse_setting(spec, raw if raw else str(spec.default))
            except ValueError as exc:
                return _back(request, "/settings", str(exc))
            if isinstance(value, float) and value.is_integer():
                stored_value = str(int(value))
            elif isinstance(value, bool):
                stored_value = "1" if value else "0"
            else:
                stored_value = str(value)
            repo.set_setting(key, stored_value)
        api_id = str(form.get("telegram_api_id") or "").strip()
        api_hash = str(form.get("telegram_api_hash") or "").strip()
        if api_id:
            if not api_id.isdigit():
                return _back(request, "/settings", "api_id باید عدد باشد.")
            repo.set_setting("telegram_api_id", api_id)
        if api_hash:
            repo.set_setting("telegram_api_hash", api_hash)
        engine = app.state.engine
        if engine is not None:
            await engine.reload_telegram()
        return _back(request, "/settings", "تنظیمات ذخیره شد.")

    @router.post("/telegram/send-code")
    async def send_code(request: Request, phone: str = Form(...)):
        _require_csrf(request)
        engine = app.state.engine
        if engine is None:
            return _back(request, "/settings", "موتور روشن نیست.")
        try:
            await engine.tg.request_code(phone.strip())
        except Exception as exc:
            engine.repo.health("error", "telegram", f"درخواست کد ناموفق بود: {type(exc).__name__}")
            return _back(request, "/settings", f"درخواست کد ناموفق بود: {type(exc).__name__}")
        return _back(request, "/settings", "کد ورود ارسال شد. کد را در فرم بعدی وارد کنید.")

    @router.post("/telegram/sign-in")
    async def sign_in(request: Request, code: str = Form(...)):
        _require_csrf(request)
        engine = app.state.engine
        if engine is None:
            return _back(request, "/settings", "موتور روشن نیست.")
        try:
            result = await engine.tg.sign_in(code)
        except Exception as exc:
            engine.repo.health("error", "telegram", f"ورود ناموفق: {type(exc).__name__}")
            return _back(request, "/settings", f"ورود ناموفق: {type(exc).__name__}")
        if result == "password":
            return _back(request, "/settings", "رمز دومرحله‌ای لازم است.")
        return _back(request, "/settings", "تلگرام متصل شد.")

    @router.post("/telegram/password")
    async def sign_in_password(request: Request, password: str = Form(...)):
        _require_csrf(request)
        engine = app.state.engine
        if engine is None:
            return _back(request, "/settings", "موتور روشن نیست.")
        try:
            await engine.tg.sign_in_password(password)
        except Exception as exc:
            engine.repo.health("error", "telegram", f"رمز دومرحله‌ای رد شد: {type(exc).__name__}")
            return _back(request, "/settings", f"رمز دومرحله‌ای رد شد: {type(exc).__name__}")
        return _back(request, "/settings", "تلگرام متصل شد.")

    @router.post("/telegram/logout")
    async def tg_logout(request: Request, csrf: str = Form("")):
        _require_csrf(request, csrf)
        engine = app.state.engine
        if engine is None:
            return _back(request, "/settings", "موتور روشن نیست.")
        await engine.tg.logout()
        return _back(request, "/settings", "از تلگرام خارج شدید.")

    @router.post("/whatsapp/start")
    async def wa_start(request: Request, csrf: str = Form("")):
        _require_csrf(request, csrf)
        engine = app.state.engine
        if engine is None:
            return _back(request, "/settings", "موتور روشن نیست.")
        await engine.whatsapp_start()
        return _back(request, "/settings", f"واتساپ: {engine.wa.state if engine.wa else 'stopped'}")

    @router.post("/whatsapp/restart")
    async def wa_restart(request: Request, csrf: str = Form("")):
        _require_csrf(request, csrf)
        engine = app.state.engine
        if engine is None:
            return _back(request, "/settings", "موتور روشن نیست.")
        await engine.whatsapp_restart()
        return _back(request, "/settings", "مرورگر دوباره اجرا شد.")

    @router.get("/whatsapp/qr.png")
    async def qr_png(request: Request):
        if request.state.session is None:
            raise HTTPException(401)
        engine = app.state.engine
        if engine is None or engine.wa is None or not engine.wa.qr_png:
            raise HTTPException(404)
        return Response(content=engine.wa.qr_png, media_type="image/png")

    @router.get("/api/status")
    def api_status(request: Request):
        if request.state.session is None:
            raise HTTPException(401)
        return JSONResponse(_status(app))

    @router.get("/health", response_class=HTMLResponse)
    def health_page(request: Request):
        _require_page(request)
        return TEMPLATES.TemplateResponse(
            request,
            "health.html",
            _ctx(request, rows=app.state.repo.list_health(), status=_status(app)),
        )

    @router.get("/backup", response_class=HTMLResponse)
    def backup_page(request: Request):
        _require_page(request)
        folder = app.state.boot.data_dir / "backups"
        files = sorted(folder.glob("*.zip"), reverse=True) if folder.exists() else []
        return TEMPLATES.TemplateResponse(request, "backup.html", _ctx(request, files=files))

    @router.post("/backup")
    def make_backup(request: Request, csrf: str = Form("")):
        _require_csrf(request, csrf)
        from datetime import datetime, timezone

        from app.backup import create_backup

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        dest = app.state.boot.data_dir / "backups" / f"channel-copier-{stamp}.zip"
        create_backup(app.state.repo, app.state.boot.data_dir, dest)
        app.state.repo.health("info", "backup", "پشتیبان ساخته شد")
        return FileResponse(dest, filename=dest.name, media_type="application/zip")

    @router.post("/restore")
    async def restore(request: Request, archive: UploadFile = File(...)):
        _require_csrf(request)
        target = app.state.boot.data_dir / "restore-upload.zip"
        size = 0
        with target.open("wb") as handle:
            while True:
                chunk = await archive.read(64 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > 220 * 1024 * 1024:
                    target.unlink(missing_ok=True)
                    return _back(request, "/backup", "فایل پشتیبان بزرگ‌تر از حد مجاز است.")
                handle.write(chunk)
        try:
            await _apply_restore(app, target)
        except ValueError as exc:
            return _back(request, "/backup", str(exc))
        finally:
            target.unlink(missing_ok=True)
        return _back(request, "/backup", "بازیابی انجام شد.")

    app.include_router(router)


async def _apply_restore(app: FastAPI, zip_path: Path) -> None:
    import shutil

    from app.backup import extract_backup, validate_database
    from app.db import Repository
    from app.engine import Engine

    staging = app.state.boot.data_dir / "restore-staging"
    if staging.exists():
        shutil.rmtree(staging)
    extract_backup(zip_path, staging)
    db_src = staging / "copier.db"
    validate_database(db_src)
    engine = app.state.engine
    if engine is not None:
        await engine.stop()
        app.state.engine = None
    app.state.repo.close()
    db_path = app.state.boot.data_dir / "copier.db"
    shutil.copy2(db_src, db_path)
    session_src = staging / "telegram.session"
    if session_src.is_file():
        shutil.copy2(session_src, app.state.boot.data_dir / "telegram.session")
    shutil.rmtree(staging, ignore_errors=True)
    app.state.repo = Repository(db_path)
    if app.state.start_engine:
        engine = Engine(
            app.state.repo,
            app.state.boot.data_dir,
            Path(__file__).resolve().parents[2],
            headless=app.state.boot.wa_headless,
            no_sandbox=app.state.boot.wa_no_sandbox,
        )
        app.state.engine = engine
        await engine.start()


def _status(app: FastAPI) -> dict:
    engine = app.state.engine
    if engine is None:
        from app.rss import rss_report

        rss = rss_report()
        return {
            "telegram": "disabled",
            "telegram_detail": "موتور در این فرایند خاموش است",
            "telegram_phone": "",
            "telegram_ipv6": False,
            "telegram_connection": {},
            "banner": None,
            "whatsapp": "disabled",
            "whatsapp_detail": "",
            "whatsapp_backend": "wajs",
            "queue": app.state.repo.queue_counts(),
            "rss_python_mb": round(rss["python_kb"] / 1024, 1),
            "rss_browser_mb": round(rss["browser_kb"] / 1024, 1),
            "rss_total_mb": round(rss["total_kb"] / 1024, 1),
            "uptime_seconds": 0,
        }
    return engine.status()


def _labels() -> dict:
    return {"telegram": TG_LABELS, "whatsapp": WA_LABELS}


def _ctx(request: Request, **extra):
    flash = unquote(request.state.flash) if request.state.flash else ""
    engine = getattr(request.app.state, "engine", None)
    banner = None
    if engine is not None:
        banner = engine.banner() if hasattr(engine, "banner") else engine.tg.banner()
    return {"csrf": request.state.csrf, "flash": flash, "version": "1.0.0", "banner": banner, **extra}


def _require_page(request: Request) -> None:
    if request.state.session is None:
        raise _redirect_login()


def _redirect_login():
    from fastapi import HTTPException as _HTTP

    # Starlette treats HTTPException(303) poorly for redirects. Use a response via exception handler.
    raise LoginRequired()


class LoginRequired(Exception):
    pass


def _require_csrf(request: Request, presented: str | None = None) -> None:
    if request.state.session is None:
        raise LoginRequired()
    if not presented:
        header = request.headers.get("x-csrf-token")
        form = getattr(request, "_form", None)
        presented = header or (form.get("csrf") if form is not None else None)
    if not tokens_match(presented, request.state.session["csrf"]):
        raise HTTPException(403, "csrf")


def _back(request: Request, url: str, message: str) -> RedirectResponse:
    request.state.keep_flash = True
    response = RedirectResponse(url, 303)
    response.set_cookie("flash", quote(message)[:500], max_age=30, httponly=True, samesite="lax", path="/")
    return response


def _login_error(request: Request, message: str, status: int) -> HTMLResponse:
    body = TEMPLATES.TemplateResponse(
        request,
        "login.html",
        {"csrf": "", "flash": message, "version": "1.0.0"},
        status_code=status,
    )
    return body
