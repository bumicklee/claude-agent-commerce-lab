"""v3 API: 공급자 상품, 견적 요청함, 협상 실행과 조건 확정."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, StrictBool, StrictInt

from moa.api import deps
from moa.api.v1_core import TierBody
from moa.auth import Actor, require_operator
from moa.runtime import Runtime
from moa.services import negotiation

router = APIRouter(prefix="/v1")


class ProductBody(BaseModel):
    sku_id: str
    list_unit_price: StrictInt
    tiers: list[TierBody] = []
    floor_unit_price: StrictInt
    stock_cap: StrictInt
    lead_time_days: StrictInt
    min_moq: StrictInt = 1
    shipping_fee_total: StrictInt = 0
    concession_step: StrictInt = 300
    regions: list[str] = ["KR-11"]
    default_terms: dict[str, Any] = {}
    reply_mode: str = "RULE"
    notes: str = ""


@router.post("/seller/products", status_code=201)
def register_product(body: ProductBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return negotiation.register_product(conn, actor, **body.model_dump())


@router.get("/seller/products")
def list_products(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return negotiation.list_products(conn, actor)


@router.get("/seller/rfqs")
def seller_rfqs(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return negotiation.rfqs_for_seller(conn, actor)


class OfferBody(BaseModel):
    unit_price: StrictInt
    lead_time_days: StrictInt
    min_moq: StrictInt | None = None
    shipping_fee_total: StrictInt | None = None
    quoted_pack_quantity: StrictInt | None = None
    terms: dict[str, Any] | None = None
    accepts: StrictBool = False
    decline: StrictBool = False
    is_substitute: StrictBool = False
    substitute_sku_id: str | None = None
    rationale: str = ""


@router.post("/seller/rfqs/{rfq_id}/offers", status_code=201)
def submit_offer(rfq_id: str, body: OfferBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return negotiation.submit_seller_offer(conn, actor, rfq_id, **body.model_dump())


class OpenBody(BaseModel):
    force: StrictBool = False


@router.post("/pools/{pool_id}/negotiation/open")
def open_negotiation(pool_id: str, body: OpenBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return negotiation.open_negotiation(conn, actor, pool_id, force=body.force)


@router.post("/pools/{pool_id}/negotiation/run")
def run_negotiation(pool_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return negotiation.run(rt, actor, pool_id)


@router.get("/pools/{pool_id}/negotiation")
def negotiation_status(pool_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    require_operator(actor)
    with rt.db.tx() as conn:
        return negotiation.status(conn, pool_id)


class LockBody(BaseModel):
    offer_id: str | None = None


@router.post("/pools/{pool_id}/lock")
def lock_pool(pool_id: str, body: LockBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return negotiation.lock(conn, actor, pool_id, offer_id=body.offer_id)
