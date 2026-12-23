"""v7 API: 후발 참여, 차익 보기, 정기 구매."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, StrictInt

from moa.api import deps
from moa.api.v2_agent import _agent_call
from moa.auth import Actor, require_operator
from moa.runtime import Runtime
from moa.services import latejoin, reorder

router = APIRouter()


class QuantityBody(BaseModel):
    quantity: StrictInt


@router.get("/v1/late-joinable")
def late_joinable(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return latejoin.list_open(conn)


@router.post("/v1/pools/{pool_id}/late-join", status_code=201)
def late_join(pool_id: str, body: QuantityBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        out = latejoin.join(conn, actor, pool_id, body.quantity, via="AGENT" if actor.is_agent else "USER")
    out.pop("_repriced", None)
    return out


@router.get("/agent/v1/late-joinable")
def agent_late_joinable(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    from moa.services import agent_surface

    return _agent_call(rt, actor, "search_late_joinable", lambda c: (agent_surface.require_buyer_agent(actor), {"pools": latejoin.list_open(c)})[1])


@router.post("/agent/v1/pools/{pool_id}/late-join", status_code=201)
def agent_late_join(pool_id: str, body: QuantityBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return _agent_call(rt, actor, "late_join_pool", lambda c: latejoin.agent_join(c, actor, pool_id, body.quantity))


class WindowBody(BaseModel):
    until: datetime | None = None


@router.post("/v1/pools/{pool_id}/late-join-window")
def late_join_window(pool_id: str, body: WindowBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return latejoin.close_window(conn, actor, pool_id, until=body.until)


@router.get("/v1/pools/{pool_id}/spread")
def spread(pool_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return latejoin.spread_report(conn, actor, pool_id)


class SubscriptionBody(BaseModel):
    sku_id: str
    quantity: StrictInt
    interval_days: StrictInt
    first_run_in_days: StrictInt = 0


@router.post("/v1/subscriptions", status_code=201)
def create_subscription(body: SubscriptionBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return reorder.create(conn, actor, **body.model_dump())


@router.get("/v1/subscriptions")
def list_subscriptions(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return reorder.list_mine(conn, actor)


@router.post("/v1/subscriptions/{subscription_id}/{action}")
def change_subscription(subscription_id: str, action: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return reorder.change(conn, actor, subscription_id, action)


@router.get("/v1/subscriptions/{subscription_id}/runs")
def subscription_runs(subscription_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return reorder.runs(conn, actor, subscription_id)


@router.post("/v1/reorder/run")
def reorder_run(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    """주기가 온 정기 구매를 참여시키고, 확정된 참여를 결제한다. 운영에서는 일정 실행기가 주기적으로 부른다."""
    require_operator(actor)
    return {"joined": reorder.run_due(rt), "charged": reorder.charge_due(rt)}
