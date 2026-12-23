"""v6: 주문, 출고, 수령 확인, 정산.

돈은 구매자가 결제한 때 플랫폼이 받아 두고, 공급자에게는 수령이 확인된 참여의 몫만 준다(내부 정산 보류).
실제 송금은 하지 않는다. 지급 「기록」만 남긴다.

정산 항목(참여마다 1줄)의 상태
    PENDING(결제됨, 수령 전) → RELEASABLE(수령 확인 또는 기한 경과) → APPROVED(운영자 승인) → PAID(지급 기록)
    HELD: 분쟁이나 대사 불일치로 보류. VOID: 전액 환불됨.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from moa import auth, clock, errors, hooks
from moa.auth import Actor, require_human, require_operator, require_org
from moa.db.core import Conn, all_, one
from moa.services import audit, ledger, pools, safety

AUTO_RELEASE_DAYS = 7


# ---------- 정산 항목 ----------


def _on_paid(conn: Conn, pay: dict[str, Any], part: dict[str, Any], pool: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO settlement_items (participation_id, pool_id, status, updated_at) VALUES (%s,%s,'PENDING',%s) ON CONFLICT (participation_id) DO NOTHING",
        (part["id"], pool["id"], clock.now()),
    )


def hold(conn: Conn, participation_id: object, reason: str) -> bool:
    """정산 항목을 보류한다. 이미 승인됐거나 지급된 항목은 보류할 수 없다(False)."""
    item = one(conn, "SELECT * FROM settlement_items WHERE participation_id = %s FOR UPDATE", (participation_id,))
    if item is None or item["status"] in ("APPROVED", "PAID", "VOID"):
        return False
    if item["status"] != "HELD":
        conn.execute("UPDATE settlement_items SET status = 'HELD', hold_reason = %s, resume_status = %s, updated_at = %s WHERE participation_id = %s", (reason, item["status"], clock.now(), participation_id))
        audit.record(conn, auth.SYSTEM, "settlement.hold", "participation", participation_id, {"reason": reason})
    return True


def release_hold(conn: Conn, participation_id: object) -> None:
    item = one(conn, "SELECT * FROM settlement_items WHERE participation_id = %s FOR UPDATE", (participation_id,))
    if item and item["status"] == "HELD":
        part = one(conn, "SELECT status FROM participations WHERE id = %s", (participation_id,))
        back = "RELEASABLE" if part["status"] == "RECEIVED" else (item["resume_status"] or "PENDING")
        conn.execute("UPDATE settlement_items SET status = %s, hold_reason = '', resume_status = NULL, updated_at = %s WHERE participation_id = %s", (back, clock.now(), participation_id))
        audit.record(conn, auth.SYSTEM, "settlement.hold_released", "participation", participation_id, {"to": back})


def void(conn: Conn, participation_id: object) -> None:
    conn.execute("UPDATE settlement_items SET status = 'VOID', updated_at = %s WHERE participation_id = %s AND status NOT IN ('APPROVED', 'PAID')", (clock.now(), participation_id))


# ---------- 주문과 출고 ----------


def place_order(conn: Conn, actor: Actor, pool_id: object, *, force: bool = False) -> dict[str, Any]:
    """결제 기한을 닫고 공급자에게 주문을 넣는다. 결제하지 않은 참여는 제외한다."""
    if actor.kind != "system":
        require_operator(actor)
    pool = pools.get(conn, pool_id, for_update=True)
    if pool["status"] != "LOCKED":
        raise errors.conflict("bad_status", "조건이 확정된 공동구매만 주문할 수 있습니다.")
    now = clock.now()
    parts = all_(conn, "SELECT * FROM participations WHERE pool_id = %s ORDER BY created_at, id FOR UPDATE", (pool_id,))
    busy = one(conn, "SELECT count(*)::int AS n FROM payments WHERE pool_id = %s AND status IN ('REQUESTED', 'UNKNOWN', 'MISMATCH')", (pool_id,))["n"]
    if busy:
        raise errors.conflict("payments_unsettled", "결과를 모르거나 금액이 맞지 않는 결제가 있습니다. 대사를 먼저 돌리세요.", count=busy)
    paid = sum(p["quantity"] for p in parts if p["status"] == "PAID")
    offer = one(conn, "SELECT min_moq FROM negotiation_offers WHERE id = %s", (pool["locked_offer_id"],))
    if paid == 0:
        raise errors.conflict("nothing_paid", "결제된 참여가 없습니다. 공동구매를 취소하세요.")
    if paid < offer["min_moq"] and not force:
        raise errors.conflict("below_moq", "결제된 수량이 최소 주문 수량보다 적습니다. 공급자와 협의했다면 force로 진행하고, 아니면 취소하고 환불하세요.", paid_quantity=paid, min_moq=offer["min_moq"])
    dropped = 0
    for part in parts:
        if part["status"] in ("CONFIRMED", "PENDING_APPROVAL"):
            conn.execute("UPDATE participations SET status = 'EXCLUDED', updated_at = %s WHERE id = %s", (now, part["id"]))
            conn.execute("UPDATE approval_requests SET status = 'EXPIRED', note = '결제 기한이 지남' WHERE participation_id = %s AND status = 'PENDING'", (part["id"],))
            audit.record(conn, auth.SYSTEM, "participation.exclude", "participation", part["id"], {"reason": "UNPAID_AT_ORDER"})
            dropped += 1
    conn.execute("UPDATE pools SET status = 'ORDERED', current_quantity = %s, updated_at = %s WHERE id = %s", (paid, now, pool_id))
    for after in hooks.handlers("order.placed"):  # v7: 주문 수량으로 공급 단가를 마지막으로 맞춘다
        after(conn, pool_id)
    audit.record(conn, actor, "order.placed", "pool", pool_id, {"quantity": paid, "excluded": dropped, "seller_org_id": str(pool["seller_org_id"])})
    return {"pool": pools.get(conn, pool_id), "ordered_quantity": paid, "excluded": dropped}


def mark_shipped(conn: Conn, actor: Actor, pool_id: object, *, carrier: str, tracking_no: str) -> dict[str, Any]:
    """공급자가 출고를 알린다."""
    org_id = require_org(actor, "SELLER")
    pool = pools.get(conn, pool_id, for_update=True)
    if str(pool["seller_org_id"]) != org_id:
        raise errors.not_found("공동구매")
    if pool["status"] != "ORDERED":
        raise errors.conflict("bad_status", "주문이 들어간 공동구매만 출고 처리할 수 있습니다.")
    if not carrier.strip() or not tracking_no.strip():
        raise errors.invalid("택배사와 운송장 번호가 필요합니다.")
    now = clock.now()
    conn.execute("INSERT INTO shipments (pool_id, carrier, tracking_no, shipped_by, shipped_at) VALUES (%s,%s,%s,%s,%s)", (pool_id, carrier.strip(), tracking_no.strip(), actor.id, now))
    conn.execute("UPDATE pools SET status = 'FULFILLING', updated_at = %s WHERE id = %s", (now, pool_id))
    audit.record(conn, actor, "order.shipped", "pool", pool_id, {"carrier": carrier.strip()})
    return pools.get(conn, pool_id)


def confirm_receipt(conn: Conn, actor: Actor, participation_id: object) -> dict[str, Any]:
    """구매자가 물건을 받았다고 확인한다. 이 확인이 공급자 정산을 풀어 준다. 사람만 할 수 있다."""
    org_id = require_org(actor, "BUYER")
    require_human(actor, "수령 확인")
    peek = one(conn, "SELECT pool_id FROM participations WHERE id = %s AND buyer_org_id = %s", (participation_id, org_id))
    if peek is None:
        raise errors.not_found("참여")
    pool = pools.get(conn, peek["pool_id"], for_update=True)
    part = one(conn, "SELECT * FROM participations WHERE id = %s FOR UPDATE", (participation_id,))
    if pool["status"] != "FULFILLING" or part["status"] != "PAID":
        raise errors.conflict("bad_status", "출고된 공동구매의 결제된 참여만 수령 확인을 할 수 있습니다.")
    now = clock.now()
    conn.execute("UPDATE participations SET status = 'RECEIVED', updated_at = %s WHERE id = %s", (now, participation_id))
    conn.execute("UPDATE settlement_items SET status = 'RELEASABLE', updated_at = %s WHERE participation_id = %s AND status = 'PENDING'", (now, participation_id))
    audit.record(conn, actor, "order.received", "participation", participation_id)
    return one(conn, "SELECT * FROM participations WHERE id = %s", (participation_id,))


def auto_release(conn: Conn) -> int:
    """출고 뒤 7일이 지나도록 수령 확인도 분쟁도 없는 항목을 정산 가능으로 바꾼다. 주기적으로 부른다."""
    cutoff = clock.now() - timedelta(days=AUTO_RELEASE_DAYS)
    rows = all_(
        conn,
        "UPDATE settlement_items si SET status = 'RELEASABLE', updated_at = %s FROM shipments s WHERE s.pool_id = si.pool_id AND si.status = 'PENDING' AND s.shipped_at <= %s RETURNING si.participation_id",
        (clock.now(), cutoff),
    )
    for row in rows:
        audit.record(conn, auth.SYSTEM, "settlement.auto_release", "participation", row["participation_id"], {"days": AUTO_RELEASE_DAYS})
    return len(rows)


# ---------- 정산 승인과 지급 기록 ----------


def summary(conn: Conn, pool_id: object) -> dict[str, Any]:
    items = all_(
        conn,
        "SELECT si.participation_id, si.status, si.hold_reason, COALESCE((SELECT SUM(amount) FROM ledger_entries l WHERE l.participation_id = si.participation_id AND l.entry_type = 'SELLER_PAYABLE'), 0)::bigint AS payable "
        "FROM settlement_items si WHERE si.pool_id = %s ORDER BY si.participation_id",
        (pool_id,),
    )
    return {"items": items, "identity": ledger.identity(conn, pool_id), "payouts": all_(conn, "SELECT * FROM payouts WHERE pool_id = %s ORDER BY approved_at", (pool_id,))}


def approve_payout(conn: Conn, actor: Actor, pool_id: object) -> dict[str, Any]:
    """정산 가능한 항목을 모아 지급을 승인한다. 돈이 나가기 전의 마지막 검사다."""
    require_operator(actor)
    require_human(actor, "정산 승인")
    safety.require_off(conn, "정산 승인")
    pool = pools.get(conn, pool_id, for_update=True)
    if pool["status"] not in ("FULFILLING", "SETTLED"):
        raise errors.conflict("bad_status", "출고된 공동구매만 정산할 수 있습니다.")
    check = ledger.identity(conn, pool_id)
    if not check["balanced"]:
        safety.trip(conn, f"정산 승인 중 항등식 불일치: 공동구매 {pool_id}, 차이 {check['difference']}원")
        # 예외를 내면 긴급 정지까지 되돌려진다. 그래서 결과로 돌려주고, 부른 쪽(API)이 409로 바꾼다.
        return {"error": "identity_broken", "message": "원장의 항등식이 맞지 않습니다. 긴급 정지를 켰습니다.", "difference": check["difference"]}
    bad = one(conn, "SELECT count(*)::int AS n FROM payments WHERE pool_id = %s AND status IN ('REQUESTED', 'UNKNOWN', 'MISMATCH')", (pool_id,))["n"]
    pending_refunds = one(conn, "SELECT count(*)::int AS n FROM refunds WHERE pool_id = %s AND status IN ('REQUESTED', 'UNKNOWN')", (pool_id,))["n"]
    if bad or pending_refunds:
        raise errors.conflict("payments_unsettled", "결과를 모르는 결제나 환불이 있습니다. 대사를 먼저 돌리세요.", payments=bad, refunds=pending_refunds)
    for guard in hooks.handlers("settlement.guard"):
        guard(conn, pool)
    items = all_(conn, "SELECT * FROM settlement_items WHERE pool_id = %s AND status = 'RELEASABLE' ORDER BY participation_id FOR UPDATE", (pool_id,))
    amounts = {str(i["participation_id"]): ledger.sums(conn, participation_id=i["participation_id"])["SELLER_PAYABLE"] for i in items}
    total = sum(amounts.values())
    if not items or total <= 0:
        raise errors.conflict("nothing_to_settle", "정산할 수 있는 항목이 없습니다.")
    now = clock.now()
    payout = one(conn, "INSERT INTO payouts (pool_id, seller_org_id, amount, status, approved_by, approved_at) VALUES (%s,%s,%s,'APPROVED',%s,%s) RETURNING *", (pool_id, pool["seller_org_id"], total, actor.id, now))
    conn.execute("UPDATE settlement_items SET status = 'APPROVED', payout_id = %s, updated_at = %s WHERE participation_id = ANY(%s)", (payout["id"], now, [i["participation_id"] for i in items]))
    audit.record(conn, actor, "settlement.approve", "payout", payout["id"], {"pool_id": str(pool_id), "amount": total, "items": len(items)})
    return {"payout": payout, "items": amounts}


def record_payout(conn: Conn, actor: Actor, payout_id: object, *, transfer_ref: str) -> dict[str, Any]:
    """공급자에게 송금했다는 기록을 남긴다. 송금 자체는 이 서비스 밖에서 한다."""
    require_operator(actor)
    require_human(actor, "지급 기록")
    if not transfer_ref.strip():
        raise errors.invalid("송금 확인 번호가 필요합니다.")
    safety.require_off(conn, "지급 기록")
    peek = one(conn, "SELECT pool_id FROM payouts WHERE id = %s", (payout_id,))
    if peek is None:
        raise errors.not_found("지급")
    pool = pools.get(conn, peek["pool_id"], for_update=True)
    payout = one(conn, "SELECT * FROM payouts WHERE id = %s FOR UPDATE", (payout_id,))
    if payout["status"] != "APPROVED":
        raise errors.conflict("bad_status", "승인 상태의 지급만 기록할 수 있습니다.")
    now = clock.now()
    items = all_(conn, "SELECT * FROM settlement_items WHERE payout_id = %s AND status = 'APPROVED' ORDER BY participation_id FOR UPDATE", (payout_id,))
    total = 0
    for item in items:
        amount = ledger.sums(conn, participation_id=item["participation_id"])["SELLER_PAYABLE"]
        ledger.post(conn, ref=f"payout:{payout_id}:{item['participation_id']}", pool_id=pool["id"], participation_id=item["participation_id"], entry_type="SELLER_PAYOUT", amount=amount, memo=f"지급 기록 {transfer_ref.strip()}")
        total += amount
    if total != payout["amount"]:
        # 승인한 뒤에 금액이 달라졌다. 지급하지 않고 멈춘다.
        raise errors.conflict("amount_changed", "승인한 금액과 지금의 정산액이 다릅니다. 지급을 멈추고 다시 승인하세요.", approved=payout["amount"], now=total)
    conn.execute("UPDATE settlement_items SET status = 'PAID', updated_at = %s WHERE payout_id = %s AND status = 'APPROVED'", (now, payout_id))
    row = one(conn, "UPDATE payouts SET status = 'PAID', transfer_ref = %s, paid_by = %s, paid_at = %s WHERE id = %s RETURNING *", (transfer_ref.strip(), actor.id, now, payout_id))
    left = one(conn, "SELECT count(*)::int AS n FROM settlement_items WHERE pool_id = %s AND status NOT IN ('PAID', 'VOID')", (pool["id"],))["n"]
    if left == 0:
        conn.execute("UPDATE pools SET status = 'SETTLED', updated_at = %s WHERE id = %s", (now, pool["id"]))
    audit.record(conn, actor, "settlement.paid", "payout", payout_id, {"amount": total, "transfer_ref": transfer_ref.strip()})
    return {"payout": row, "pool_status": pools.get(conn, pool["id"])["status"]}


def stop_payout(conn: Conn, actor: Actor, payout_id: object, *, reason: str) -> dict[str, Any]:
    """승인했지만 아직 지급하지 않은 건을 멈춘다. 항목은 정산 가능 상태로 돌아간다."""
    require_operator(actor)
    if not reason.strip():
        raise errors.invalid("이유를 적어야 합니다.")
    peek = one(conn, "SELECT pool_id FROM payouts WHERE id = %s", (payout_id,))
    if peek is None:
        raise errors.not_found("지급")
    pools.get(conn, peek["pool_id"], for_update=True)
    payout = one(conn, "SELECT * FROM payouts WHERE id = %s FOR UPDATE", (payout_id,))
    if payout["status"] != "APPROVED":
        raise errors.conflict("bad_status", "승인 상태의 지급만 멈출 수 있습니다.")
    now = clock.now()
    conn.execute("UPDATE settlement_items SET status = 'RELEASABLE', payout_id = NULL, updated_at = %s WHERE payout_id = %s AND status = 'APPROVED'", (now, payout_id))
    row = one(conn, "UPDATE payouts SET status = 'STOPPED' WHERE id = %s RETURNING *", (payout_id,))
    audit.record(conn, actor, "settlement.stop", "payout", payout_id, {"reason": reason.strip()})
    return row


hooks.register("payments.paid", _on_paid)
