"""위임장. 구매자가 「여기까지는 맡긴다」고 서명한 범위.

- 만들기, 바꾸기, 끊기는 사람(구매자 조직의 OWNER)만 한다. 에이전트는 읽기만 한다.
- 조건을 바꾸면 기존 위임장을 끊고 새로 만든다. 서명 해시가 달라지기 때문이다.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from moa import clock, errors
from moa.auth import Actor, require_human, require_org
from moa.db.core import Conn, all_, one
from moa.domain import mandate as rules
from moa.errors import RuleError
from moa.services import audit, catalog

# 이번 달 사용액에 넣는 참여 상태. 철회, 제외, 환불된 참여는 넣지 않는다.
COMMITTED_STATUSES = ("JOINED", "CONFIRMED", "PAID", "RECEIVED")


def to_domain(row: dict[str, Any]) -> rules.Mandate:
    return rules.Mandate(
        max_unit_price=row["max_unit_price"],
        max_order_amount=row["max_order_amount"],
        monthly_limit=row["monthly_limit"],
        allow_substitute=row["allow_substitute"],
        auto_approve=row["auto_approve"],
        max_lead_time_days=row["max_lead_time_days"],
        expires_at=row["expires_at"],
        status=row["status"],
    )


def sign(conn: Conn, actor: Actor, *, sku_id: object, max_unit_price: int, max_order_amount: int, monthly_limit: int, allow_substitute: bool = False, auto_approve: bool = True, max_lead_time_days: int = 14, expires_at: datetime | None = None, replace: bool = False) -> dict[str, Any]:
    """위임장에 서명한다. 서명 해시를 함께 저장해 「무엇에 동의했는지」를 남긴다."""
    org_id = require_org(actor, "BUYER")
    require_human(actor, "위임장 서명")
    if actor.role != "OWNER":
        raise errors.forbidden("owner_only", "위임장은 조직의 대표 계정만 서명할 수 있습니다.")
    sku = catalog.get_sku(conn, sku_id)
    mandate = rules.Mandate(max_unit_price, max_order_amount, monthly_limit, allow_substitute, auto_approve, max_lead_time_days, expires_at)
    try:
        rules.validate_mandate(mandate)
    except RuleError as exc:
        raise errors.invalid(str(exc)) from None
    now = clock.now()
    if expires_at is not None and expires_at <= now:
        raise errors.invalid("만료 시각이 이미 지났습니다.")
    existing = one(conn, "SELECT id FROM mandates WHERE buyer_org_id = %s AND sku_id = %s AND status = 'ACTIVE' FOR UPDATE", (org_id, sku_id))
    if existing:
        if not replace:
            raise errors.conflict("mandate_exists", "이 상품에는 이미 위임장이 있습니다. 바꾸려면 replace를 지정하세요.")
        _revoke(conn, actor, existing["id"], now, reason="replaced")
    digest = rules.terms_hash(mandate, buyer_org_id=org_id, sku_code=sku["code"])
    row = one(
        conn,
        "INSERT INTO mandates (buyer_org_id, sku_id, max_unit_price, max_order_amount, monthly_limit, allow_substitute, auto_approve, "
        "max_lead_time_days, expires_at, terms_hash, signed_by, signed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (org_id, sku_id, max_unit_price, max_order_amount, monthly_limit, allow_substitute, auto_approve, max_lead_time_days, expires_at, digest, actor.id, now),
    )
    audit.record(conn, actor, "mandate.sign", "mandate", row["id"], {"terms_hash": digest, "sku_code": sku["code"]})
    return row


def _revoke(conn: Conn, actor: Actor, mandate_id: object, now: datetime, reason: str) -> None:
    conn.execute("UPDATE mandates SET status = 'REVOKED', revoked_at = %s WHERE id = %s", (now, mandate_id))
    audit.record(conn, actor, "mandate.revoke", "mandate", mandate_id, {"reason": reason})


def revoke(conn: Conn, actor: Actor, mandate_id: object) -> dict[str, Any]:
    org_id = require_org(actor, "BUYER")
    require_human(actor, "위임장 끊기")
    row = one(conn, "SELECT * FROM mandates WHERE id = %s AND buyer_org_id = %s FOR UPDATE", (mandate_id, org_id))
    if row is None:
        raise errors.not_found("위임장")
    if row["status"] == "ACTIVE":
        _revoke(conn, actor, mandate_id, clock.now(), reason="by_owner")
    return one(conn, "SELECT * FROM mandates WHERE id = %s", (mandate_id,))


def list_for_org(conn: Conn, actor: Actor) -> list[dict[str, Any]]:
    org_id = require_org(actor, "BUYER")
    return all_(conn, "SELECT m.*, s.code AS sku_code, s.name AS sku_name FROM mandates m JOIN skus s ON s.id = m.sku_id WHERE m.buyer_org_id = %s ORDER BY m.signed_at DESC", (org_id,))


def active_for_update(conn: Conn, org_id: str, sku_id: object) -> dict[str, Any] | None:
    """살아 있는 위임장을 잠그고 돌려준다. 잠금 순서의 첫 번째다."""
    return one(conn, "SELECT * FROM mandates WHERE buyer_org_id = %s AND sku_id = %s AND status = 'ACTIVE' FOR UPDATE", (org_id, sku_id))


def month_spent(conn: Conn, mandate_id: object, now: datetime, *, exclude_participation: object | None = None) -> int:
    """이번 달(UTC 기준)에 이 위임장으로 쓰기로 한 금액의 합."""
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    row = one(
        conn,
        "SELECT COALESCE(SUM(quantity * committed_unit_price), 0)::bigint AS spent FROM participations "
        "WHERE mandate_id = %s AND status = ANY(%s) AND created_at >= %s AND (%s::uuid IS NULL OR id <> %s::uuid)",
        (mandate_id, list(COMMITTED_STATUSES), start, exclude_participation, exclude_participation),
    )
    return int(row["spent"])


def verify_terms_hash(conn: Conn, mandate_id: object) -> bool:
    """저장된 서명 해시가 지금의 조건과 맞는지 본다. DB를 직접 고쳐 한도를 바꾸면 여기서 드러난다."""
    row = one(conn, "SELECT m.*, s.code AS sku_code FROM mandates m JOIN skus s ON s.id = m.sku_id WHERE m.id = %s", (mandate_id,))
    if row is None:
        raise errors.not_found("위임장")
    return rules.terms_hash(to_domain(row), buyer_org_id=str(row["buyer_org_id"]), sku_code=row["sku_code"]) == row["terms_hash"]
