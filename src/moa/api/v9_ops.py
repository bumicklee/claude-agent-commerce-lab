"""v9 API: 알림함, 운영 지표, 주기 작업, 준비 상태, 구조화된 요청 기록."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from moa import opscheck
from moa.redact import MASK, redact
from moa.api import deps
from moa.api.v2_agent import _agent_call
from moa.auth import Actor, require_human, require_operator
from moa.db import migrate
from moa.db.core import one
from moa.runtime import Runtime
from moa.services import notify, safety, scheduler

router = APIRouter()
log = logging.getLogger("moa.access")

# ---------- 알림함 ----------


@router.get("/v1/notifications")
def notifications(limit: int = 50, unread: bool = False, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    require_human(actor, "알림함 보기")  # 에이전트는 /agent/v1/notifications를 쓴다
    with rt.db.tx() as conn:
        return notify.list_for(conn, actor, limit=limit, unread_only=unread)


@router.post("/v1/notifications/read")
def notifications_read(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, int]:
    with rt.db.tx() as conn:
        return notify.mark_read(conn, actor)


@router.get("/agent/v1/notifications")
def agent_notifications(limit: int = 20, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return _agent_call(rt, actor, "my_notifications", lambda c: notify.for_agent(c, actor, limit=limit))


# ---------- 운영 ----------


@router.get("/v1/ops/metrics")
def ops_metrics(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    require_operator(actor)
    with rt.db.tx() as conn:
        return scheduler.metrics(conn)


@router.get("/v1/ops/jobs")
def ops_jobs(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    require_operator(actor)
    with rt.db.tx() as conn:
        return scheduler.latest(conn)


@router.post("/v1/ops/tick")
def ops_tick(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    require_operator(actor)
    require_human(actor, "주기 작업 실행")
    return scheduler.tick(rt)


@router.get("/readyz")
def readyz(request: Request) -> JSONResponse:
    """요청을 받아도 되는 상태인가. 배포 도구가 본다. /healthz는 프로세스가 살아 있는지만 본다."""
    rt: Runtime = request.app.state.rt
    expected = migrate.current_heads()
    try:
        with rt.db.tx() as conn:
            row = one(conn, "SELECT version_num FROM moa_schema_version")
            kill = safety.is_on(conn)
    except Exception:  # noqa: BLE001 - DB에 닿지 못한 이유는 서버 로그에만 남긴다
        log.exception("readyz: DB 확인 실패")
        return JSONResponse({"status": "not_ready", "db": False}, status_code=503)
    current = row["version_num"] if row else None
    ready = current in expected
    body = {"status": "ready" if ready else "not_ready", "db": True, "schema": {"current": current, "expected": expected}, "kill_switch": kill}
    return JSONResponse(body, status_code=200 if ready else 503)


# ---------- 요청 기록 ----------

_TOKEN_PATHS = re.compile(r"^(/(?:admin/)?reset/)[^/]+")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9\-]{8,64}$")


def safe_path(path: str) -> str:
    """주소에 토큰이 들어 있는 경로는 토큰 부분을 가린다. 쿼리 문자열은 아예 기록하지 않는다."""
    return redact(_TOKEN_PATHS.sub(lambda m: m.group(1) + MASK, path))


_plain_factory = logging.getLogRecordFactory()


def _redacting_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
    """moa의 로거가 만드는 기록은 만들어지는 순간에 가린다. 어떤 코드가 실수로 토큰을 넣어도 어느 출력에도 나가지 않는다."""
    record = _plain_factory(*args, **kwargs)
    if record.name == "moa" or record.name.startswith("moa."):
        record.msg = redact(record.getMessage())
        record.args = ()
    return record


def access_line(*, request_id: str, method: str, path: str, status: int, ms: float, actor: Actor | None, ip: str) -> str:
    line = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "request_id": request_id, "method": method, "path": safe_path(path), "status": status, "ms": round(ms, 1), "ip": ip}
    if actor is not None:
        line.update({"actor_kind": actor.kind, "actor_id": actor.id, "org_id": actor.org_id})
    return json.dumps(line, ensure_ascii=False)


def install(app: FastAPI) -> None:
    rt: Runtime = app.state.rt
    opscheck.require(rt.settings, os.environ)
    if logging.getLogRecordFactory() is not _redacting_factory:
        logging.setLogRecordFactory(_redacting_factory)

    @app.middleware("http")
    async def _access_log(request: Request, call_next: Any) -> Any:
        given = request.headers.get("x-request-id", "")
        request_id = given if _REQUEST_ID.match(given) else secrets.token_hex(8)
        request.state.request_id = request_id
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-Id"] = request_id
            return response
        finally:
            if not request.url.path.startswith("/static/"):
                log.info(access_line(
                    request_id=request_id, method=request.method, path=request.url.path, status=status, ms=(time.perf_counter() - started) * 1000,
                    actor=getattr(request.state, "actor", None), ip=request.client.host if request.client else "",
                ))
