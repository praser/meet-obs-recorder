import os
import sys
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from meetcloud import auth, config, db, mail


def create_app(settings, *, conn_factory, s3, mailer, clock=time.time):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.conn_factory = conn_factory
    app.state.s3 = s3
    app.state.mailer = mailer
    app.state.clock = clock
    app.state.templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
    app.state.templates.env.filters["timestamp"] = lambda v: time.strftime("%d/%m/%Y %H:%M", time.gmtime(v)) + " UTC"
    app.add_exception_handler(auth.NeedsLogin, auth.needs_login_handler)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/api"):
            from fastapi.responses import JSONResponse
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        titles = {403: "Acesso negado", 404: "Página não encontrada"}
        return auth.render(request, "erro.html", status=exc.status_code,
                           title=titles.get(exc.status_code, "Erro"),
                           message="Não foi possível concluir a ação." if exc.status_code != 404
                           else "O endereço não existe ou você não tem acesso.")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.include_router(auth.router)
    return app


def _real_s3():
    try:
        import s3
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "host"))
        import s3
    return s3


def main():
    """Fábrica para `uvicorn meetcloud.app:main --factory`."""
    settings = config.Settings.from_env(os.environ)

    def conn_factory():
        return db.connect(settings.DB_PATH)

    conn = conn_factory()
    try:
        db.migrate(conn)
    finally:
        conn.close()
    mailer = (mail.LogMailer() if settings.MAIL_DRY_RUN
              else mail.ResendMailer(settings.RESEND_API_KEY, settings.MAIL_FROM))
    return create_app(settings, conn_factory=conn_factory, s3=_real_s3(), mailer=mailer)
