"""v1 API: 가입과 로그인, 상품, 구매 의도, 위임장, 풀과 참여, 감사 기록."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, StrictBool, StrictInt

from moa import errors
from moa.api import deps
from moa.auth import Actor, require_operator
from moa.runtime import Runtime
from moa.services import accounts, audit, catalog, mandates, pools

router = APIRouter(prefix="/v1")


class SignupBody(BaseModel):
    kind: str
    org_name: str
    email: str
    password: str
    display_name: str = ""
    biz_no: str | None = None
    region: str = "KR-11"


class LoginBody(BaseModel):
    email: str
    password: str


@router.post("/signup", status_code=201)
def signup(body: SignupBody, rt: Runtime = Depends(deps.runtime)) -> dict[str, Any]:
    if body.kind == "PLATFORM":
        # 운영자 계정은 API로 만들 수 없다. 서버에서 moa create-operator로 만든다.
        raise errors.forbidden("operator_signup_closed", "운영자 계정은 이 경로로 만들 수 없습니다.")
    with rt.db.tx() as conn:
        out = accounts.register(conn, **body.model_dump())
    return {"org_id": out["org"]["id"], "user_id": out["user"]["id"]}


@router.post("/login")
def login(body: LoginBody, rt: Runtime = Depends(deps.runtime)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return accounts.login(conn, email=body.email, password=body.password)


@router.post("/logout", status_code=204)
def logout(request: Request, rt: Runtime = Depends(deps.runtime), _: Actor = Depends(deps.actor)) -> None:
    with rt.db.tx() as conn:
        accounts.logout(conn, deps.bearer(request))


@router.get("/me")
def me(actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return {"kind": actor.kind, "id": actor.id, "org_id": actor.org_id, "org_kind": actor.org_kind, "role": actor.role, "name": actor.name}


class SkuBody(BaseModel):
    code: str
    name: str
    kind: str
    base_unit: str
    pack_quantity: StrictInt
    reference_unit_price: StrictInt
    aliases: list[str] = []
    description: str = ""


@router.post("/skus", status_code=201)
def create_sku(body: SkuBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return catalog.create_sku(conn, actor, **body.model_dump())


@router.get("/skus")
def list_skus(rt: Runtime = Depends(deps.runtime), _: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return catalog.list_skus(conn)


class IntentBody(BaseModel):
    text: str | None = None  # 문장으로 등록하면 상품 표준화를 거친다
    sku_id: str | None = None
    quantity: StrictInt | None = None
    max_unit_price: StrictInt
    needed_by: date | None = None
    cycle_days: StrictInt | None = None


@router.post("/intents/preview")
def preview_intent(body: IntentBody, rt: Runtime = Depends(deps.runtime), _: Actor = Depends(deps.actor)) -> dict[str, Any]:
    """문장이 어떤 상품과 수량으로 바뀌는지 등록 전에 보여 준다."""
    if not body.text:
        raise errors.invalid("text가 필요합니다.")
    with rt.db.tx() as conn:
        return catalog.standardize(conn, rt.llm, body.text)


@router.post("/intents", status_code=201)
def create_intent(body: IntentBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        mapping: dict[str, Any] = {}
        sku_id, quantity = body.sku_id, body.quantity
        if body.text:
            mapped = catalog.standardize(conn, rt.llm, body.text)
            sku_id, quantity, mapping = mapped["sku_id"], mapped["quantity"], mapped["basis"]
        if sku_id is None or quantity is None:
            raise errors.invalid("text 또는 sku_id와 quantity가 필요합니다.")
        return catalog.create_intent(conn, actor, sku_id=sku_id, quantity=quantity, max_unit_price=body.max_unit_price, needed_by=body.needed_by, cycle_days=body.cycle_days, raw_text=body.text or "", mapping=mapping)


@router.get("/intents")
def list_intents(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return catalog.list_intents(conn, actor)


class MandateBody(BaseModel):
    sku_id: str
    max_unit_price: StrictInt
    max_order_amount: StrictInt
    monthly_limit: StrictInt
    allow_substitute: StrictBool = False
    auto_approve: StrictBool = True
    max_lead_time_days: StrictInt = 14
    expires_at: datetime | None = None
    replace: StrictBool = False


@router.post("/mandates", status_code=201)
def sign_mandate(body: MandateBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return mandates.sign(conn, actor, **body.model_dump())


@router.get("/mandates")
def list_mandates(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return mandates.list_for_org(conn, actor)


@router.post("/mandates/{mandate_id}/revoke")
def revoke_mandate(mandate_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return mandates.revoke(conn, actor, mandate_id)


class TierBody(BaseModel):
    min_quantity: StrictInt
    unit_price: StrictInt


class PoolBody(BaseModel):
    sku_id: str
    region: str = "KR-11"
    list_unit_price: StrictInt
    tiers: list[TierBody] = []
    target_quantity: StrictInt
    max_quantity: StrictInt | None = None
    deadline_at: datetime
    max_lead_time_days: StrictInt = 14
    open_now: StrictBool = True


@router.post("/pools", status_code=201)
def create_pool(body: PoolBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return pools.create(conn, actor, **body.model_dump())


@router.get("/pools")
def list_pools(status: str | None = None, sku_id: str | None = None, rt: Runtime = Depends(deps.runtime), _: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return pools.list_(conn, status=status, sku_id=sku_id)


@router.get("/pools/{pool_id}")
def get_pool(pool_id: str, rt: Runtime = Depends(deps.runtime), _: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return pools.view(pools.get(conn, pool_id))


@router.post("/pools/{pool_id}/open")
def open_pool(pool_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return pools.open_(conn, actor, pool_id)


class ExtendBody(BaseModel):
    deadline_at: datetime


@router.post("/pools/{pool_id}/extend")
def extend_pool(pool_id: str, body: ExtendBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return pools.extend(conn, actor, pool_id, body.deadline_at)


class ReasonBody(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


@router.post("/pools/{pool_id}/cancel")
def cancel_pool(pool_id: str, body: ReasonBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return pools.cancel(conn, actor, pool_id, body.reason)


class MergeBody(BaseModel):
    into: str


@router.post("/pools/{pool_id}/merge")
def merge_pool(pool_id: str, body: MergeBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return pools.merge(conn, actor, pool_id, body.into)


class JoinBody(BaseModel):
    quantity: StrictInt


@router.post("/pools/{pool_id}/join", status_code=201)
def join_pool(pool_id: str, body: JoinBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    """사람이 직접 참여한다. 위임 범위를 넘으면 거부한다(에이전트의 참여는 v2의 /agent/v1을 쓴다)."""
    if not actor.is_user:
        raise errors.forbidden("human_only", "이 경로는 사람용입니다. 에이전트는 /agent/v1을 씁니다.")
    with rt.db.tx() as conn:
        return pools.join(conn, actor, pool_id, body.quantity, via="USER")


@router.get("/participations")
def list_participations(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return pools.list_participations(conn, actor)


@router.post("/participations/{participation_id}/withdraw")
def withdraw(participation_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return pools.withdraw(conn, actor, participation_id)


@router.get("/audit")
def audit_log(target_kind: str | None = None, target_id: str | None = None, action: str | None = None, limit: int = 200, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    require_operator(actor)
    with rt.db.tx() as conn:
        return audit.search(conn, target_kind=target_kind, target_id=target_id, action=action, limit=limit)
