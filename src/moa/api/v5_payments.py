"""v5 API: 결제창 준비와 확인, 빌링키, 정기 결제, 웹훅, 원장."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from moa.api import deps
from moa.auth import Actor, require_operator
from moa.runtime import Runtime
from moa.services import idempotency, ledger, payments

router = APIRouter()


@router.get("/v1/payments/config")
def config(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return rt.provider.checkout_config()


@router.post("/v1/participations/{participation_id}/checkout")
def checkout(participation_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return payments.prepare_checkout(rt, actor, participation_id)


@router.post("/v1/payments/{payment_id}/confirm")
def confirm(payment_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return payments.confirm(rt, payment_id, actor=actor)


@router.get("/v1/payments")
def list_payments(pool_id: str | None = None, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return payments.list_payments(conn, actor, pool_id=pool_id)


class BillingKeyBody(BaseModel):
    billing_key: str


@router.post("/v1/billing-keys", status_code=201)
def register_billing_key(body: BillingKeyBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return payments.register_billing_key(rt, actor, body.billing_key)


@router.get("/v1/billing-keys")
def list_billing_keys(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return payments.list_billing_keys(conn, actor)


@router.delete("/v1/billing-keys/{key_id}", status_code=204)
def delete_billing_key(key_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> None:
    with rt.db.tx() as conn:
        payments.delete_billing_key(conn, actor, key_id)


def idempotent(rt: Runtime, actor: Actor, request: Request, key: str | None, body: Any, fn: Any) -> JSONResponse:
    """Idempotency-Key 헤더로 같은 요청의 중복 실행을 막는다."""
    scope = f"{actor.kind}:{actor.id}:{request.method}:{request.url.path}"
    status_code, answer, replayed = idempotency.execute(rt.db, scope=scope, key=key, request=body, fn=fn)
    return JSONResponse(answer, status_code=status_code, headers={"Idempotent-Replayed": "true" if replayed else "false"})


@router.post("/v1/participations/{participation_id}/charge")
def charge(participation_id: str, request: Request, idempotency_key: str | None = Header(default=None), rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> JSONResponse:
    return idempotent(rt, actor, request, idempotency_key, {"participation_id": participation_id}, lambda: payments.charge(rt, actor, participation_id))


@router.post("/webhooks/portone")
async def portone_webhook(request: Request) -> dict[str, Any]:
    raw = (await request.body()).decode("utf-8", errors="replace")
    rt: Runtime = request.app.state.rt
    from starlette.concurrency import run_in_threadpool

    return await run_in_threadpool(payments.handle_webhook, rt, raw, dict(request.headers))


@router.get("/v1/pools/{pool_id}/ledger")
def pool_ledger(pool_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    require_operator(actor)
    with rt.db.tx() as conn:
        return {"entries": ledger.entries(conn, pool_id), "identity": ledger.identity(conn, pool_id)}


@router.get("/v1/ledger/identity")
def ledger_identity(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    require_operator(actor)
    with rt.db.tx() as conn:
        return ledger.identity(conn)
