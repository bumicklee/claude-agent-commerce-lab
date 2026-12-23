"""v8: 화면용 읽기 전용 조회. API에 없는 목록만 여기에 둔다.

모든 조회는 조직 범위를 건다. 상태를 바꾸는 SQL은 여기에 두지 않는다.
"""

from __future__ import annotations

from typing import Any

from moa.db.core import Conn, all_, one

_PART = (
    "SELECT pa.*, s.code AS sku_code, s.name AS sku_name, p.status AS pool_status, p.buyer_unit_price, p.deadline_at, p.locked_at, "
    "pay.payment_id, pay.status AS pay_status, pay.amount AS pay_amount, pay.cancelled_amount, pay.path AS pay_path, pay.paid_at, "
    "sh.carrier, sh.tracking_no, sh.shipped_at, "
    "(SELECT status FROM disputes d WHERE d.participation_id = pa.id ORDER BY d.opened_at DESC LIMIT 1) AS dispute_status, "
    "(SELECT id FROM approval_requests r WHERE r.participation_id = pa.id AND r.status = 'PENDING' LIMIT 1) AS approval_id "
    "FROM participations pa JOIN pools p ON p.id = pa.pool_id JOIN skus s ON s.id = p.sku_id "
    "LEFT JOIN payments pay ON pay.participation_id = pa.id LEFT JOIN shipments sh ON sh.pool_id = pa.pool_id "
)


def is_uuid(value: str) -> bool:
    import uuid

    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


def buyer_participations(conn: Conn, org_id: str) -> list[dict[str, Any]]:
    return all_(conn, _PART + "WHERE pa.buyer_org_id = %s ORDER BY pa.created_at DESC", (org_id,))


def buyer_participation(conn: Conn, org_id: str, participation_id: str) -> dict[str, Any] | None:
    if not is_uuid(participation_id):
        return None
    return one(conn, _PART + "WHERE pa.buyer_org_id = %s AND pa.id = %s", (org_id, participation_id))


def buyer_payment(conn: Conn, org_id: str, payment_id: str) -> dict[str, Any] | None:
    """영수증에 쓸 값. 남의 결제는 없는 것으로 답한다."""
    pay = one(
        conn,
        "SELECT pay.*, s.name AS sku_name, pa.quantity, p.buyer_unit_price, o.name AS org_name, o.biz_no FROM payments pay "
        "JOIN participations pa ON pa.id = pay.participation_id JOIN pools p ON p.id = pay.pool_id JOIN skus s ON s.id = p.sku_id JOIN organizations o ON o.id = pay.buyer_org_id "
        "WHERE pay.payment_id = %s AND pay.buyer_org_id = %s",
        (payment_id, org_id),
    )
    if pay is None:
        return None
    pay["refunds"] = all_(conn, "SELECT kind, quantity, amount, reason, status, updated_at FROM refunds WHERE payment_id = %s ORDER BY created_at", (payment_id,))
    return pay


def seller_orders(conn: Conn, org_id: str) -> list[dict[str, Any]]:
    return all_(
        conn,
        "SELECT p.id, p.status, p.current_quantity, p.seller_unit_price, p.locked_at, s.name AS sku_name, sh.carrier, sh.tracking_no, sh.shipped_at, "
        "(SELECT count(*) FROM participations pa WHERE pa.pool_id = p.id AND pa.status IN ('PAID', 'RECEIVED'))::int AS paid_count, "
        "(SELECT COALESCE(sum(pa.quantity), 0) FROM participations pa WHERE pa.pool_id = p.id AND pa.status IN ('PAID', 'RECEIVED'))::int AS paid_quantity "
        "FROM pools p JOIN skus s ON s.id = p.sku_id LEFT JOIN shipments sh ON sh.pool_id = p.id "
        "WHERE p.seller_org_id = %s AND p.status IN ('LOCKED', 'ORDERED', 'FULFILLING', 'SETTLED') ORDER BY p.locked_at DESC",
        (org_id,),
    )


def seller_settlements(conn: Conn, org_id: str) -> list[dict[str, Any]]:
    return all_(
        conn,
        "SELECT p.id, p.status, s.name AS sku_name, "
        "COALESCE((SELECT sum(amount) FROM ledger_entries l WHERE l.pool_id = p.id AND l.entry_type = 'SELLER_PAYABLE'), 0)::bigint AS payable, "
        "COALESCE((SELECT sum(amount) FROM ledger_entries l WHERE l.pool_id = p.id AND l.entry_type = 'SELLER_PAYOUT'), 0)::bigint AS paid_out, "
        "(SELECT count(*) FROM settlement_items si WHERE si.pool_id = p.id AND si.status = 'HELD')::int AS held, "
        "(SELECT json_agg(json_build_object('amount', po.amount, 'status', po.status, 'approved_at', po.approved_at, 'paid_at', po.paid_at, 'transfer_ref', po.transfer_ref) ORDER BY po.approved_at) FROM payouts po WHERE po.pool_id = p.id) AS payouts "
        "FROM pools p JOIN skus s ON s.id = p.sku_id WHERE p.seller_org_id = %s AND p.status IN ('LOCKED', 'ORDERED', 'FULFILLING', 'SETTLED') ORDER BY p.locked_at DESC",
        (org_id,),
    )


def seller_offers(conn: Conn, org_id: str, rfq_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    rows = all_(
        conn,
        "SELECT o.rfq_id, o.round_number, o.sender_type, o.unit_price, o.lead_time_days, o.accepts, o.rationale, o.created_at, "
        "(SELECT v.status FROM offer_verdicts v WHERE v.offer_id = o.id ORDER BY v.id DESC LIMIT 1) AS verdict "
        "FROM negotiation_offers o WHERE o.seller_org_id = %s AND o.rfq_id = ANY(%s::uuid[]) ORDER BY o.seq",
        (org_id, rfq_ids),
    )
    out: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        out.setdefault(str(row["rfq_id"]), []).append(row)
    return out


# ---------- 운영자 ----------


def admin_orgs(conn: Conn) -> list[dict[str, Any]]:
    return all_(
        conn,
        "SELECT o.id, o.kind, o.name, o.biz_no, o.region, o.created_at, "
        "(SELECT json_agg(json_build_object('email', u.email, 'role', u.role, 'verified', u.email_verified_at IS NOT NULL) ORDER BY u.created_at) FROM users u WHERE u.org_id = o.id) AS users, "
        "(SELECT count(*) FROM participations pa WHERE pa.buyer_org_id = o.id)::int AS participations, "
        "(SELECT count(*) FROM mandates m WHERE m.buyer_org_id = o.id AND m.status = 'ACTIVE')::int AS mandates "
        "FROM organizations o ORDER BY o.created_at DESC LIMIT 300",
    )


def admin_pools(conn: Conn) -> list[dict[str, Any]]:
    return all_(
        conn,
        "SELECT p.*, s.name AS sku_name, s.code AS sku_code, so.name AS seller_name, "
        "(SELECT count(*) FROM participations pa WHERE pa.pool_id = p.id AND pa.status NOT IN ('WITHDRAWN', 'EXCLUDED'))::int AS participants, "
        "(SELECT count(*) FROM participations pa WHERE pa.pool_id = p.id AND pa.status IN ('PAID', 'RECEIVED'))::int AS paid "
        "FROM pools p JOIN skus s ON s.id = p.sku_id LEFT JOIN organizations so ON so.id = p.seller_org_id ORDER BY p.created_at DESC LIMIT 200",
    )


def admin_pool(conn: Conn, pool_id: str) -> dict[str, Any] | None:
    if not is_uuid(pool_id):
        return None
    pool = one(conn, "SELECT p.*, s.name AS sku_name, s.code AS sku_code, so.name AS seller_name FROM pools p JOIN skus s ON s.id = p.sku_id LEFT JOIN organizations so ON so.id = p.seller_org_id WHERE p.id = %s", (pool_id,))
    if pool is None:
        return None
    pool["participations"] = all_(
        conn,
        "SELECT pa.id, pa.quantity, pa.status, pa.joined_via, pa.committed_unit_price, o.name AS org_name, pay.payment_id, pay.status AS pay_status, pay.amount AS pay_amount, pay.cancelled_amount, si.status AS settle_status, si.hold_reason "
        "FROM participations pa JOIN organizations o ON o.id = pa.buyer_org_id LEFT JOIN payments pay ON pay.participation_id = pa.id LEFT JOIN settlement_items si ON si.participation_id = pa.id WHERE pa.pool_id = %s ORDER BY pa.created_at",
        (pool_id,),
    )
    pool["shipment"] = one(conn, "SELECT * FROM shipments WHERE pool_id = %s", (pool_id,))
    return pool


def admin_counts(conn: Conn) -> dict[str, Any]:
    return one(
        conn,
        "SELECT (SELECT count(*) FROM organizations WHERE kind = 'BUYER')::int AS buyers, (SELECT count(*) FROM organizations WHERE kind = 'SELLER')::int AS sellers, "
        "(SELECT count(*) FROM pools WHERE status = 'OPEN')::int AS open_pools, (SELECT count(*) FROM inquiries WHERE status = 'OPEN')::int AS open_inquiries, "
        "(SELECT count(*) FROM approval_requests WHERE status = 'PENDING')::int AS pending_approvals",
    )


def admin_payouts(conn: Conn) -> list[dict[str, Any]]:
    return all_(conn, "SELECT po.*, o.name AS seller_name, s.name AS sku_name FROM payouts po JOIN organizations o ON o.id = po.seller_org_id JOIN pools p ON p.id = po.pool_id JOIN skus s ON s.id = p.sku_id ORDER BY po.approved_at DESC LIMIT 100")


def admin_settle_pools(conn: Conn) -> list[dict[str, Any]]:
    return all_(
        conn,
        "SELECT p.id, p.status, s.name AS sku_name, o.name AS seller_name, "
        "count(*) FILTER (WHERE si.status = 'RELEASABLE')::int AS releasable, count(*) FILTER (WHERE si.status = 'PENDING')::int AS pending, count(*) FILTER (WHERE si.status = 'HELD')::int AS held "
        "FROM settlement_items si JOIN pools p ON p.id = si.pool_id JOIN skus s ON s.id = p.sku_id LEFT JOIN organizations o ON o.id = p.seller_org_id "
        "GROUP BY p.id, p.status, s.name, o.name HAVING count(*) FILTER (WHERE si.status IN ('RELEASABLE', 'PENDING', 'HELD')) > 0 ORDER BY p.id",
    )


def admin_mismatches(conn: Conn) -> list[dict[str, Any]]:
    return all_(conn, "SELECT pay.payment_id, pay.amount, pay.status, pay.failure, pay.updated_at, o.name AS org_name FROM payments pay JOIN organizations o ON o.id = pay.buyer_org_id WHERE pay.status IN ('MISMATCH', 'UNKNOWN') ORDER BY pay.updated_at DESC LIMIT 100")
