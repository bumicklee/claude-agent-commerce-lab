"""v4 API: 검토 대기함, 담합 신호 찾기, 가드레일 지표."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from moa.api import deps
from moa.auth import Actor, require_operator
from moa.runtime import Runtime
from moa.services import review

router = APIRouter(prefix="/v1/review")


@router.get("/items")
def items(status: str | None = "OPEN", rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> list[dict[str, Any]]:
    with rt.db.tx() as conn:
        return review.list_items(conn, actor, status=None if status in (None, "", "ALL") else status)


class DecideBody(BaseModel):
    action: str
    note: str


@router.post("/items/{item_id}/decide")
def decide(item_id: str, body: DecideBody, rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return review.decide(conn, actor, item_id, action=body.action, note=body.note)


@router.post("/collusion-scan")
def collusion_scan(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    require_operator(actor)
    with rt.db.tx() as conn:
        created = review.scan_collusion(conn)
    return {"new_items": created}


@router.get("/metrics")
def metrics(rt: Runtime = Depends(deps.runtime), actor: Actor = Depends(deps.actor)) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return review.metrics(conn, actor)
