"""v8: 화면을 앱에 붙인다. 공개 사이트, 구매자, 공급자, 운영자."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from moa.web import admin, buyer, core, public, seller

router = APIRouter(include_in_schema=False)
for part in (public, seller, buyer, admin):  # seller가 buyer보다 먼저: /app/seller가 /app/{...}에 가려지지 않게
    router.include_router(part.router)

API_PREFIXES = ("/v1/", "/agent/", "/webhooks/", "/docs", "/openapi.json", "/healthz", "/readyz", "/static/")


def is_page(path: str) -> bool:
    return not path.startswith(API_PREFIXES)


def install(app: FastAPI) -> None:
    app.mount("/static", StaticFiles(directory=str(core.HERE / "static")), name="static")

    @app.exception_handler(core.Redirect)
    async def _redirect(_: Request, exc: core.Redirect) -> Response:
        return RedirectResponse(exc.url, status_code=303)

    @app.exception_handler(core.WebError)
    async def _web_error(request: Request, exc: core.WebError) -> Response:
        from starlette.concurrency import run_in_threadpool

        def draw() -> Response:
            surface = "ADMIN" if request.url.path.startswith("/admin") else "WEB"
            ctx = core.context(request, surface)
            return core.render(ctx, "error.html", status=exc.status, title=exc.title, body=exc.message, admin=surface == "ADMIN")

        return await run_in_threadpool(draw)

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        if is_page(request.url.path):
            response.headers.setdefault("Content-Security-Policy", core.csp_header())
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "same-origin"
            response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
            if any(name in request.cookies for name, _ in core.COOKIES.values()):
                response.headers["Cache-Control"] = "no-store"
            if request.app.state.rt.settings.is_production:
                response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response
