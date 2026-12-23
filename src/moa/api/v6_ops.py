"""v6 API: 환불, 분쟁, 주문과 출고, 수령 확인, 정산, 대사, 긴급 정지."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictBool, StrictInt

from moa.api import deps
from moa.api.v5_payments import idempotent
from moa.auth import Actor, require_operator
from moa.runtime import Runtime
from moa.services import reconcile, refunds, safety, settlement

router = APIRouter(prefix="/v1")


class RefundBody(BaseModel):
    kind: str
    reason: str
    quantity: StrictInt | None = None
    amount: StrictInt | None = None


@router.post("/participations/{participation_id}/refunds")
def refund(participation_id: str, body: RefundBody, request: Request, idempotency_key: str | None = Header(default=None), rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> JSONResponse:
    payload = {"participation_id": participation_id, **body.model_dump()}
    return idempotent(rt, actor, request, idempotency_key, payload, lambda: refunds.request_refund(rt, actor, participation_id, cancel_key=f"api:{participation_id}:{idempotency_key}", **body.model_dump()))


@router.get("/refunds")
def list_refunds(pool_id: str | None = None, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return refunds.list_refunds(conn, actor, pool_id=pool_id)


class ReasonBody(BaseModel):
    reason: str


@router.post("/payments/{payment_id}/void-mismatch")
def void_mismatch(payment_id: str, body: ReasonBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return refunds.void_mismatch(rt, actor, payment_id, reason=body.reason)


@router.post("/pools/{pool_id}/cancel-after-lock")
def cancel_after_lock(pool_id: str, body: ReasonBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return refunds.cancel_locked_pool(rt, actor, pool_id, reason=body.reason)


@router.post("/participations/{participation_id}/disputes", status_code=201)
def open_dispute(participation_id: str, body: ReasonBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return refunds.open_dispute(conn, actor, participation_id, reason=body.reason)


@router.get("/disputes")
def list_disputes(status: str | None = "OPEN", rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return refunds.list_disputes(conn, actor, status=None if status in (None, "", "ALL") else status)


class ResolveDisputeBody(BaseModel):
    outcome: str
    note: str
    amount: StrictInt | None = None


@router.post("/disputes/{dispute_id}/resolve")
def resolve_dispute(dispute_id: str, body: ResolveDisputeBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return refunds.resolve_dispute(rt, actor, dispute_id, outcome=body.outcome, note=body.note, amount=body.amount)


class OrderBody(BaseModel):
    force: StrictBool = False


@router.post("/pools/{pool_id}/order")
def place_order(pool_id: str, body: OrderBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return settlement.place_order(conn, actor, pool_id, force=body.force)


class ShipBody(BaseModel):
    carrier: str
    tracking_no: str


@router.post("/pools/{pool_id}/ship")
def ship(pool_id: str, body: ShipBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return settlement.mark_shipped(conn, actor, pool_id, carrier=body.carrier, tracking_no=body.tracking_no)


@router.post("/participations/{participation_id}/receipt")
def receipt(participation_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return settlement.confirm_receipt(conn, actor, participation_id)


@router.get("/pools/{pool_id}/settlement")
def settlement_summary(pool_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    require_operator(actor)
    with rt.db.tx() as conn:
        return settlement.summary(conn, pool_id)


@router.post("/pools/{pool_id}/settlement/approve")
def approve_payout(pool_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> Any:
    with rt.db.tx() as conn:
        out = settlement.approve_payout(conn, actor, pool_id)
    if "error" in out:
        return JSONResponse(out, status_code=409)
    return out


class PayoutBody(BaseModel):
    transfer_ref: str


@router.post("/payouts/{payout_id}/paid")
def record_payout(payout_id: str, body: PayoutBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return settlement.record_payout(conn, actor, payout_id, transfer_ref=body.transfer_ref)


@router.post("/payouts/{payout_id}/stop")
def stop_payout(payout_id: str, body: ReasonBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return settlement.stop_payout(conn, actor, payout_id, reason=body.reason)


@router.post("/recon/run")
def recon_run(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return reconcile.run(rt, actor)


@router.get("/recon/anomalies")
def recon_anomalies(status: str | None = "OPEN", rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return reconcile.list_anomalies(conn, actor, status=None if status in (None, "", "ALL") else status)


class ResolveAnomalyBody(BaseModel):
    note: str
    release_hold: StrictBool = False


@router.post("/recon/anomalies/{anomaly_id}/resolve")
def resolve_anomaly(anomaly_id: int, body: ResolveAnomalyBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return reconcile.resolve_anomaly(conn, actor, anomaly_id, note=body.note, release_hold=body.release_hold)


@router.get("/kill-switch")
def kill_switch_state(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    require_operator(actor)
    with rt.db.tx() as conn:
        return safety.state(conn)


class KillSwitchBody(BaseModel):
    enabled: StrictBool
    reason: str


@router.post("/kill-switch")
def kill_switch(body: KillSwitchBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return safety.turn_on(conn, actor, body.reason) if body.enabled else safety.turn_off(conn, actor, body.reason)


class AdjustBody(BaseModel):
    entry_type: str
    amount: StrictInt
    memo: str
    participation_id: str | None = None


@router.post("/pools/{pool_id}/ledger/adjust")
def adjust(pool_id: str, body: AdjustBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return reconcile.post_adjustment(conn, actor, pool_id=pool_id, **body.model_dump())

