"""HTTP API. 버전별 라우터 가운데 있는 것만 붙인다."""

from __future__ import annotations

import importlib

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from moa import __version__, errors
from moa.runtime import Runtime

ROUTERS = ["v1_core", "v2_agent", "v3_negotiation", "v4_review", "v5_payments", "v6_ops", "v7_latejoin", "v8_web", "v9_ops"]


def create_app(rt: Runtime) -> FastAPI:
    app = FastAPI(title="moa", version=__version__, docs_url="/docs", redoc_url=None)
    app.state.rt = rt

    @app.exception_handler(errors.MoaError)
    async def _moa_error(_: Request, exc: errors.MoaError) -> JSONResponse:
        return JSONResponse(exc.as_dict(), status_code=exc.status)

    @app.exception_handler(errors.RuleError)
    async def _rule_error(_: Request, exc: errors.RuleError) -> JSONResponse:
        return JSONResponse({"error": "invalid_request", "message": str(exc)}, status_code=422)

    @app.exception_handler(psycopg.errors.LockNotAvailable)
    async def _lock_timeout(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": "busy", "message": "다른 요청이 같은 대상을 처리하고 있습니다. 잠시 뒤에 다시 하세요."}, status_code=503)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        with rt.db.tx() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok", "version": __version__}

    loaded = []
    for name in ROUTERS:
        try:
            module = importlib.import_module(f"moa.api.{name}")
        except ModuleNotFoundError as exc:
            if exc.name == f"moa.api.{name}":
                continue
            raise
        app.include_router(module.router)
        if hasattr(module, "install"):
            module.install(app)
        loaded.append(name)
    app.state.routers = loaded
    return app
