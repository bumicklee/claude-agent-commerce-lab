"""v2 API: 에이전트용 경로(/agent/v1)와 사람용 승인 대기함, 에이전트 키 관리."""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, StrictBool, StrictInt

from moa import errors
from moa.api import deps
from moa.auth import Actor
from moa.db.core import Conn
from moa.runtime import Runtime
from moa.services import agent_surface, approvals

router = APIRouter()


def _agent_call(rt: Runtime, actor: Actor, tool: str, fn: Callable[[Conn], dict[str, Any]]) -> dict[str, Any]:
    """에이전트의 호출 1건을 실행하고 호출 기록을 남긴다. 실패한 호출도 기록한다."""
    try:
        with rt.db.tx() as conn:
            out = fn(conn)
            approvals.log_call(conn, actor, "HTTP", tool, "ok")
            return out
    except errors.MoaError as exc:
        with rt.db.tx() as conn:
            approvals.log_call(conn, actor, "HTTP", tool, exc.code)
        raise


@router.get("/agent/v1/pools")
def agent_pools(sku_code: str | None = None, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return _agent_call(rt, actor, "search_pools", lambda c: agent_surface.search_pools(c, actor, sku_code=sku_code))


@router.get("/agent/v1/pools/{pool_id}")
def agent_pool(pool_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return _agent_call(rt, actor, "get_pool", lambda c: agent_surface.get_pool(c, actor, pool_id))


class JoinBody(BaseModel):
    quantity: StrictInt


@router.post("/agent/v1/pools/{pool_id}/join", status_code=201)
def agent_join(pool_id: str, body: JoinBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return _agent_call(rt, actor, "join_pool", lambda c: agent_surface.join(c, actor, pool_id, body.quantity))


@router.post("/agent/v1/participations/{participation_id}/withdraw")
def agent_withdraw(participation_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return _agent_call(rt, actor, "withdraw", lambda c: agent_surface.withdraw(c, actor, participation_id))


@router.get("/agent/v1/participations")
def agent_participations(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return _agent_call(rt, actor, "my_participations", lambda c: agent_surface.my_participations(c, actor))


@router.get("/agent/v1/mandates")
def agent_mandates(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return _agent_call(rt, actor, "my_mandates", lambda c: agent_surface.my_mandates(c, actor))


@router.get("/agent/v1/approvals")
def agent_approvals(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    return _agent_call(rt, actor, "my_approvals", lambda c: agent_surface.my_approvals(c, actor))


# ---------- 사람용: 에이전트 키와 승인 대기함 ----------


class KeyBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)


@router.post("/v1/agent-keys", status_code=201)
def issue_key(body: KeyBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return approvals.issue_key(conn, actor, name=body.name)


@router.get("/v1/agent-keys")
def list_keys(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return approvals.list_keys(conn, actor)


@router.delete("/v1/agent-keys/{key_id}", status_code=204)
def revoke_key(key_id: str, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> None:
    with rt.db.tx() as conn:
        approvals.revoke_key(conn, actor, key_id)


@router.get("/v1/agent-calls")
def agent_calls(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return approvals.list_calls(conn, actor)


@router.get("/v1/approvals")
def list_approvals(status: str | None = "PENDING", rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return approvals.list_requests(conn, actor, status=status)


class DecideBody(BaseModel):
    approve: StrictBool
    note: str = Field(default="", max_length=500)


MESSAGES = {
    "expired": "기한이 지난 요청입니다.",
    "stale": "참여 상태가 바뀌어 이 요청은 더 이상 쓸 수 없습니다.",
    "terms_changed": "요청을 만든 뒤에 조건이 바뀌었습니다. 새 요청을 확인하세요.",
}


@router.post("/v1/approvals/{request_id}/decide")
def decide(request_id: str, body: DecideBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        out = approvals.decide(conn, actor, request_id, approve=body.approve, note=body.note)
    # 만료 처리는 커밋하고, 그 뒤에 실패를 알린다.
    if out.get("error"):
        raise errors.conflict(out["error"], MESSAGES[out["error"]])
    return out
