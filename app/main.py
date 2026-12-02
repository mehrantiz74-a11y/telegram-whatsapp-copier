"""FastAPI panel. The engine starts only in the service process, not in unit tests."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.config import load_boot
from app.db import Repository
from app.logging_setup import setup_logging
from app.web.routes import LoginRequired, install

ROOT = Path(__file__).resolve().parents[1]
WEB = Path(__file__).resolve().parent / "web"


def create_app(*, start_engine: bool | None = None) -> FastAPI:
    boot = load_boot()
    if start_engine is None:
        start_engine = os.environ.get("COPIER_DISABLE_ENGINE", "") != "1"
    repo = Repository(boot.data_dir / "copier.db")
    if not repo.has_password() and os.environ.get("PANEL_PASSWORD"):
        repo.set_password(os.environ["PANEL_PASSWORD"])

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(boot.log_level)
        app.state.engine = None
        if not app.state.repo.has_password():
            raise RuntimeError("panel password is not set; run install.sh or python -m app.set_password")
        if app.state.start_engine:
            from app.engine import Engine

            engine = Engine(
                app.state.repo,
                boot.data_dir,
                ROOT,
                headless=boot.wa_headless,
                no_sandbox=boot.wa_no_sandbox,
            )
            app.state.engine = engine
            await engine.start()
        yield
        engine = app.state.engine
        if engine is not None:
            await engine.stop()
        app.state.repo.close()

    app = FastAPI(title="Channel copier", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.boot = boot
    app.state.repo = repo
    app.state.start_engine = start_engine

    @app.middleware("http")
    async def session_and_headers(request: Request, call_next):
        token = request.cookies.get("session")
        session = None
        if token:
            from app.security import hash_token

            session = app.state.repo.get_session(hash_token(token))
            if session and session["expires_at"] - app.state.repo.now() < 6 * 24 * 3600:
                app.state.repo.touch_session(hash_token(token), app.state.repo.now() + 7 * 24 * 3600)
                session = app.state.repo.get_session(hash_token(token))
        request.state.session = session
        request.state.csrf = session["csrf"] if session else ""
        request.state.flash = request.cookies.get("flash", "")
        request.state.keep_flash = False
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            "script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        if request.cookies.get("flash") and not request.state.keep_flash:
            response.delete_cookie("flash", path="/")
        return response

    @app.exception_handler(LoginRequired)
    async def need_login(_request: Request, _exc: LoginRequired):
        return RedirectResponse("/login", 303)

    install(app)
    app.mount("/static", StaticFiles(directory=str(WEB / "static")), name="static")
    return app


app = create_app()
