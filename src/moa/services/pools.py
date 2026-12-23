"""풀(공동구매 1건)과 참여.

풀의 수량은 여러 요청이 동시에 바꾼다. 그래서 수량을 바꾸는 일은 모두 풀의 행을 잠근 뒤에 한다.
잠금 순서: mandates → pools → participations.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb

from moa import clock, errors
from moa.auth import Actor, require_operator, require_org
from moa.db.core import Conn, all_, one
from moa.domain import mandate as mandate_rules
from moa.domain.money import Tier, achievement_bps, ceiling_unit_price, next_tier, unit_price_for, validate_tiers, whole
from moa.errors import RuleError
from moa.services import audit, catalog, mandates

ACTIVE_PARTICIPATION = ("JOINED", "PENDING_APPROVAL")


def tiers_of(pool: dict[str, Any]) -> tuple[Tier, ...]:
    return tuple(Tier(t["min_quantity"], t["unit_price"]) for t in pool["tiers"])


def view(pool: dict[str, Any]) -> dict[str, Any]:
    """풀에 계산한 값(달성률, 예상 단가, 다음 가격 단계)을 붙여 돌려준다."""
    tiers = tiers_of(pool)
    upcoming = next_tier(tiers, pool["current_quantity"])
    out = dict(pool)
    out.update(
        achievement_bps=achievement_bps(pool["current_quantity"], pool["target_quantity"]),
        expected_unit_price=unit_price_for(pool["list_unit_price"], tiers, pool["current_quantity"]),
        ceiling_unit_price=ceiling_unit_price(pool["list_unit_price"], tiers, pool["target_quantity"]),
        next_tier={"min_quantity": upcoming.min_quantity, "unit_price": upcoming.unit_price} if upcoming else None,
        seconds_left=max(0, int((pool["deadline_at"] - clock.now()).total_seconds())),
    )
    return out


def create(conn: Conn, actor: Actor, *, sku_id: object, region: str, list_unit_price: int, tiers: list[dict[str, int]], target_quantity: int, deadline_at: datetime, max_quantity: int | None = None, max_lead_time_days: int = 14, open_now: bool = True) -> dict[str, Any]:
    if actor.kind != "system":
        require_operator(actor)
    catalog.get_sku(conn, sku_id)
    try:
        parsed = validate_tiers(list_unit_price, [Tier(t["min_quantity"], t["unit_price"]) for t in tiers])
        whole(target_quantity, "목표 수량", 1, 10_000_000)
        if max_quantity is not None and whole(max_quantity, "재고 한도", 1, 10_000_000) < target_quantity:
            raise RuleError("재고 한도는 목표 수량 이상이어야 합니다.")
        whole(max_lead_time_days, "최대 납기", 1, 365)
    except (RuleError, KeyError, TypeError) as exc:
        raise errors.invalid(f"풀의 조건이 규칙에 맞지 않습니다: {exc}") from None
    now = clock.now()
    if deadline_at.tzinfo is None or deadline_at <= now:
        raise errors.invalid("마감 시각은 시간대가 있는 미래 시각이어야 합니다.")
    row = one(
        conn,
        "INSERT INTO pools (sku_id, region, status, list_unit_price, tiers, target_quantity, max_quantity, deadline_at, max_lead_time_days, created_at, updated_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (sku_id, region, "OPEN" if open_now else "DRAFT", list_unit_price, Jsonb([{"min_quantity": t.min_quantity, "unit_price": t.unit_price} for t in parsed]), target_quantity, max_quantity, deadline_at, max_lead_time_days, now, now),
    )
    audit.record(conn, actor, "pool.create", "pool", row["id"], {"sku_id": str(sku_id), "target_quantity": target_quantity})
    return view(row)


def get(conn: Conn, pool_id: object, *, for_update: bool = False) -> dict[str, Any]:
    row = one(conn, "SELECT * FROM pools WHERE id = %s" + (" FOR UPDATE" if for_update else ""), (pool_id,))
    if row is None:
        raise errors.not_found("공동구매")
    return row


def list_(conn: Conn, *, status: str | None = None, sku_id: object | None = None) -> list[dict[str, Any]]:
    rows = all_(
        conn,
        "SELECT p.*, s.code AS sku_code, s.name AS sku_name FROM pools p JOIN skus s ON s.id = p.sku_id "
        "WHERE (%s::text IS NULL OR p.status = %s) AND (%s::uuid IS NULL OR p.sku_id = %s::uuid) AND p.status <> 'DRAFT' ORDER BY p.deadline_at",
        (status, status, sku_id, sku_id),
    )
    return [view(r) for r in rows]


def _set_status(conn: Conn, pool_id: object, status: str) -> None:
    conn.execute("UPDATE pools SET status = %s, updated_at = %s WHERE id = %s", (status, clock.now(), pool_id))


def open_(conn: Conn, actor: Actor, pool_id: object) -> dict[str, Any]:
    require_operator(actor)
    pool = get(conn, pool_id, for_update=True)
    if pool["status"] != "DRAFT":
        raise errors.conflict("bad_status", "준비 상태의 공동구매만 모집을 시작할 수 있습니다.")
    _set_status(conn, pool_id, "OPEN")
    audit.record(conn, actor, "pool.open", "pool", pool_id)
    return view(get(conn, pool_id))


def extend(conn: Conn, actor: Actor, pool_id: object, deadline_at: datetime) -> dict[str, Any]:
    require_operator(actor)
    pool = get(conn, pool_id, for_update=True)
    if pool["status"] not in ("OPEN", "NEGOTIATING"):
        raise errors.conflict("bad_status", "모집 중이거나 협상 중인 공동구매만 연장할 수 있습니다.")
    if deadline_at.tzinfo is None or deadline_at <= max(pool["deadline_at"], clock.now()):
        raise errors.invalid("새 마감 시각은 지금의 마감보다 뒤여야 합니다.")
    conn.execute("UPDATE pools SET deadline_at = %s, extended_count = extended_count + 1, status = 'OPEN', updated_at = %s WHERE id = %s", (deadline_at, clock.now(), pool_id))
    audit.record(conn, actor, "pool.extend", "pool", pool_id, {"deadline_at": deadline_at.isoformat()})
    return view(get(conn, pool_id))


def cancel(conn: Conn, actor: Actor, pool_id: object, reason: str) -> dict[str, Any]:
    """확정 전의 공동구매를 취소한다. 결제가 없었으므로 되돌릴 돈도 없다."""
    require_operator(actor)
    pool = get(conn, pool_id, for_update=True)
    if pool["status"] not in ("DRAFT", "OPEN", "NEGOTIATING"):
        raise errors.conflict("bad_status", "확정된 공동구매는 이 방법으로 취소할 수 없습니다. 환불 절차를 쓰세요.")
    now = clock.now()
    conn.execute("UPDATE participations SET status = 'EXCLUDED', updated_at = %s WHERE pool_id = %s AND status = ANY(%s)", (now, pool_id, list(ACTIVE_PARTICIPATION)))
    conn.execute("UPDATE pools SET status = 'CANCELLED', current_quantity = 0, updated_at = %s WHERE id = %s", (now, pool_id))
    audit.record(conn, actor, "pool.cancel", "pool", pool_id, {"reason": reason})
    return view(get(conn, pool_id))


def merge(conn: Conn, actor: Actor, source_id: object, target_id: object) -> dict[str, Any]:
    """수량이 모자란 풀을 같은 조건의 다른 풀에 합친다."""
    require_operator(actor)
    if str(source_id) == str(target_id):
        raise errors.invalid("같은 공동구매끼리는 합칠 수 없습니다.")
    # 두 풀을 항상 ID 순서로 잠근다.
    locked = {str(pid): get(conn, pid, for_update=True) for pid in sorted([str(source_id), str(target_id)])}
    source, target = locked[str(source_id)], locked[str(target_id)]
    if source["status"] != "OPEN" or target["status"] != "OPEN":
        raise errors.conflict("bad_status", "모집 중인 공동구매끼리만 합칠 수 있습니다.")
    same = all(source[k] == target[k] for k in ("sku_id", "region", "list_unit_price", "tiers"))
    if not same:
        raise errors.conflict("different_terms", "상품, 권역, 가격 단계가 같은 공동구매끼리만 합칠 수 있습니다.")
    now = clock.now()
    moved = 0
    for part in all_(conn, "SELECT * FROM participations WHERE pool_id = %s AND status = ANY(%s) ORDER BY created_at FOR UPDATE", (source_id, list(ACTIVE_PARTICIPATION))):
        twin = one(conn, "SELECT * FROM participations WHERE pool_id = %s AND buyer_org_id = %s FOR UPDATE", (target_id, part["buyer_org_id"]))
        counted = part["quantity"] if part["status"] == "JOINED" else 0
        if twin is None:
            conn.execute("UPDATE participations SET pool_id = %s, updated_at = %s WHERE id = %s", (target_id, now, part["id"]))
        elif twin["status"] == "JOINED" and part["status"] == "JOINED":
            conn.execute("UPDATE participations SET quantity = quantity + %s, updated_at = %s WHERE id = %s", (part["quantity"], now, twin["id"]))
            conn.execute("UPDATE participations SET status = 'WITHDRAWN', updated_at = %s WHERE id = %s", (now, part["id"]))
        else:
            # 한쪽이 승인 대기면 합치지 않고 원래 참여를 철회 처리한다. 구매자가 다시 참여한다.
            conn.execute("UPDATE participations SET status = 'WITHDRAWN', updated_at = %s WHERE id = %s", (now, part["id"]))
            counted = 0
        moved += counted
    new_total = target["current_quantity"] + moved
    if target["max_quantity"] is not None and new_total > target["max_quantity"]:
        raise errors.conflict("over_capacity", "합치면 재고 한도를 넘습니다.")
    conn.execute("UPDATE pools SET current_quantity = %s, updated_at = %s WHERE id = %s", (new_total, now, target_id))
    conn.execute("UPDATE pools SET status = 'MERGED', merged_into = %s, current_quantity = 0, updated_at = %s WHERE id = %s", (target_id, now, source_id))
    audit.record(conn, actor, "pool.merge", "pool", source_id, {"into": str(target_id), "moved_quantity": moved})
    return view(get(conn, target_id))


def decide(conn: Conn, mandate_row: dict[str, Any], *, unit_price: int, quantity: int, now: datetime, exclude_participation: object | None = None, is_substitute: bool = False, lead_time_days: int | None = None) -> mandate_rules.Decision:
    """위임 검사. 위임장의 행은 이미 잠겨 있어야 한다(이번 달 사용액이 동시에 바뀌지 않게)."""
    spent = mandates.month_spent(conn, mandate_row["id"], now, exclude_participation=exclude_participation)
    return mandate_rules.check_mandate(
        mandates.to_domain(mandate_row), unit_price=unit_price, quantity=quantity, month_spent=spent, now=now, is_substitute=is_substitute, lead_time_days=lead_time_days
    )


def join(conn: Conn, actor: Actor, pool_id: object, quantity: int, *, via: str = "USER", on_over: str = "reject", org_id: str | None = None) -> dict[str, Any]:
    """풀에 참여한다.

    on_over: 위임 범위를 넘을 때의 처리. "reject"는 거부(v1), "pending"은 승인 대기로 둔다(v2).
    승인 대기인 참여는 풀의 수량에 넣지 않는다.
    """
    org_id = org_id or require_org(actor, "BUYER")
    try:
        whole(quantity, "수량", 1, 1_000_000)
    except RuleError as exc:
        raise errors.invalid(str(exc)) from None
    now = clock.now()
    peek = get(conn, pool_id)
    # 1) 위임장, 2) 풀, 3) 참여 순서로 잠근다.
    mandate_row = mandates.active_for_update(conn, org_id, peek["sku_id"])
    if mandate_row is None:
        raise errors.invalid("이 상품의 위임장이 없습니다. 먼저 위임장에 서명하세요.", code="no_mandate")
    pool = get(conn, pool_id, for_update=True)
    if pool["status"] != "OPEN" or now >= pool["deadline_at"]:
        raise errors.conflict("pool_closed", "모집 중인 공동구매가 아닙니다.")
    existing = one(conn, "SELECT * FROM participations WHERE pool_id = %s AND buyer_org_id = %s FOR UPDATE", (pool_id, org_id))
    if existing and existing["status"] in ACTIVE_PARTICIPATION:
        raise errors.conflict("already_joined", "이미 참여한 공동구매입니다. 수량을 바꾸려면 철회한 뒤 다시 참여하세요.")
    if existing and existing["status"] != "WITHDRAWN":
        raise errors.conflict("cannot_rejoin", "이 공동구매에는 다시 참여할 수 없습니다.")
    if pool["max_quantity"] is not None and pool["current_quantity"] + quantity > pool["max_quantity"]:
        left = pool["max_quantity"] - pool["current_quantity"]
        raise errors.conflict("over_capacity", f"남은 수량은 {left}개입니다.", remaining=left)

    price = ceiling_unit_price(pool["list_unit_price"], tiers_of(pool), pool["target_quantity"])
    decision = decide(conn, mandate_row, unit_price=price, quantity=quantity, now=now, lead_time_days=pool["max_lead_time_days"])
    if decision.outcome == "DENY":
        raise errors.forbidden("mandate_denied", "위임장이 끊겼거나 만료됐습니다.")
    status = "JOINED"
    if decision.outcome == "NEEDS_APPROVAL":
        if on_over != "pending":
            raise errors.invalid("위임 범위를 넘는 참여입니다.", code="needs_approval", reasons=list(decision.reasons))
        status = "PENDING_APPROVAL"

    if existing:
        part = one(
            conn,
            "UPDATE participations SET quantity = %s, committed_unit_price = %s, status = %s, joined_via = %s, mandate_id = %s, created_at = %s, updated_at = %s WHERE id = %s RETURNING *",
            (quantity, price, status, via, mandate_row["id"], now, now, existing["id"]),
        )
    else:
        part = one(
            conn,
            "INSERT INTO participations (pool_id, buyer_org_id, mandate_id, quantity, committed_unit_price, status, joined_via, created_at, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
            (pool_id, org_id, mandate_row["id"], quantity, price, status, via, now, now),
        )
    if status == "JOINED":
        conn.execute("UPDATE pools SET current_quantity = current_quantity + %s, updated_at = %s WHERE id = %s", (quantity, now, pool_id))
    audit.record(conn, actor, "participation.join", "participation", part["id"], {"pool_id": str(pool_id), "quantity": quantity, "status": status, "reasons": list(decision.reasons), "via": via})
    return {"participation": part, "decision": {"outcome": decision.outcome, "reasons": list(decision.reasons)}, "pool": view(get(conn, pool_id))}


def get_participation(conn: Conn, actor: Actor, participation_id: object) -> dict[str, Any]:
    row = one(conn, "SELECT * FROM participations WHERE id = %s", (participation_id,))
    # 남의 참여는 없는 것과 같은 답을 준다.
    if row is None or (not actor.is_operator and actor.kind != "system" and str(row["buyer_org_id"]) != actor.org_id):
        raise errors.not_found("참여")
    return row


def withdraw(conn: Conn, actor: Actor, participation_id: object) -> dict[str, Any]:
    """참여를 철회한다. 조건이 확정되기 전에만 된다."""
    peek = get_participation(conn, actor, participation_id)
    pool = get(conn, peek["pool_id"], for_update=True)
    part = one(conn, "SELECT * FROM participations WHERE id = %s FOR UPDATE", (participation_id,))
    if part["status"] not in ACTIVE_PARTICIPATION:
        raise errors.conflict("bad_status", "철회할 수 있는 상태가 아닙니다.")
    if pool["status"] not in ("OPEN", "NEGOTIATING"):
        raise errors.conflict("pool_locked", "조건이 확정된 뒤에는 철회할 수 없습니다. 취소와 환불 절차를 쓰세요.")
    now = clock.now()
    if part["status"] == "JOINED":
        conn.execute("UPDATE pools SET current_quantity = current_quantity - %s, updated_at = %s WHERE id = %s", (part["quantity"], now, pool["id"]))
    row = one(conn, "UPDATE participations SET status = 'WITHDRAWN', updated_at = %s WHERE id = %s RETURNING *", (now, participation_id))
    audit.record(conn, actor, "participation.withdraw", "participation", participation_id, {"pool_id": str(pool["id"])})
    return {"participation": row, "pool": view(get(conn, pool["id"]))}


def list_participations(conn: Conn, actor: Actor) -> list[dict[str, Any]]:
    org_id = require_org(actor, "BUYER")
    return all_(
        conn,
        "SELECT pa.*, s.code AS sku_code, s.name AS sku_name, p.status AS pool_status FROM participations pa "
        "JOIN pools p ON p.id = pa.pool_id JOIN skus s ON s.id = p.sku_id WHERE pa.buyer_org_id = %s ORDER BY pa.created_at DESC",
        (org_id,),
    )
