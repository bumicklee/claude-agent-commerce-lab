"""v7: 후발 참여. 조건이 확정된 공동구매에 뒤늦게, 같은 가격으로 참여한다.

- 구매자가 내는 단가는 확정한 값 그대로다. 먼저 온 참여자와 같다.
- 수량이 늘어 공급자의 가격 단계가 내려가면 공급 단가가 내려간다. 그 차이(차익)는 플랫폼의 수익이다.
  이 구조는 약관과 참여 응답에 밝힌다.
- 공급자가 등록한 재고 한도를 넘는 참여는 받지 않는다. 풀의 행을 잠근 채로 확인한다.
- 공급 단가는 확정한 값보다 오르지 않는다(역마진 방지). DB의 CHECK도 같은 것을 막는다.
- 공급 단가는 주문을 넣을 때의 수량으로 정해지고, 그 뒤에는 바뀌지 않는다.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from moa import auth, clock, errors, hooks
from moa.auth import Actor, require_operator, require_org
from moa.db.core import Conn, all_, one
from moa.domain.money import Tier, unit_price_for, whole
from moa.errors import RuleError
from moa.services import approvals, audit, catalog, ledger, mandates, negotiation, pools

LATE_JOIN_HOURS = 48
NOTICE = (
    "이미 조건이 확정된 공동구매입니다. 먼저 참여한 구매자와 같은 가격으로 참여합니다. "
    "늦게 들어온 물량으로 공급 단가가 내려가면 그 차이는 플랫폼의 수익이 됩니다(이용약관의 「후발 참여와 차익」)."
)


def _on_locked(conn: Conn, pool_id: object) -> None:
    conn.execute(
        "UPDATE pools SET locked_quantity = current_quantity, locked_seller_unit_price = seller_unit_price, late_join_until = %s WHERE id = %s",
        (clock.now() + timedelta(hours=LATE_JOIN_HOURS), pool_id),
    )


def _product(conn: Conn, pool: dict[str, Any]) -> dict[str, Any]:
    return one(conn, "SELECT * FROM seller_products WHERE seller_org_id = %s AND sku_id = %s", (pool["seller_org_id"], pool["sku_id"]))


def seller_price_for(pool: dict[str, Any], product: dict[str, Any], quantity: int) -> int:
    """이 수량일 때의 공급 단가. 공급자가 등록한 가격 단계의 차이만큼 확정 단가에서 내린다."""
    locked_price, locked_quantity = pool["locked_seller_unit_price"], pool["locked_quantity"]
    if locked_price is None or not locked_quantity or quantity <= locked_quantity:
        return locked_price if locked_price is not None else pool["seller_unit_price"]
    tiers = [Tier(t["min_quantity"], t["unit_price"]) for t in product["tiers"]]
    step = unit_price_for(product["list_unit_price"], tiers, locked_quantity) - unit_price_for(product["list_unit_price"], tiers, quantity)
    return min(locked_price, max(locked_price - max(step, 0), min(product["floor_unit_price"], locked_price)))


def reprice(conn: Conn, pool_id: object) -> dict[str, Any] | None:
    """지금 수량에 맞춰 공급 단가를 다시 정하고, 이미 결제된 참여의 배분을 고친다. 풀은 이미 잠겨 있어야 한다."""
    pool = pools.get(conn, pool_id)
    if pool["locked_seller_unit_price"] is None:
        return None
    new_price = seller_price_for(pool, _product(conn, pool), pool["current_quantity"])
    if new_price == pool["seller_unit_price"]:
        return None
    seq = pool["reprice_seq"] + 1
    conn.execute("UPDATE pools SET seller_unit_price = %s, reprice_seq = %s, updated_at = %s WHERE id = %s", (new_price, seq, clock.now(), pool_id))
    moved = 0
    paid = all_(
        conn,
        "SELECT pa.id, pa.quantity, p.fee_bps, p.amount, p.cancelled_amount FROM participations pa JOIN payments p ON p.participation_id = pa.id "
        "WHERE pa.pool_id = %s AND pa.status IN ('PAID', 'RECEIVED') AND p.status IN ('PAID', 'PARTIAL_CANCELLED') ORDER BY pa.id FOR UPDATE OF pa",
        (pool_id,),
    )
    for row in paid:
        target = ledger.allocation(row["quantity"], pool["buyer_unit_price"], new_price, row["fee_bps"])
        gap = sum(target.values()) - (row["amount"] - row["cancelled_amount"])
        if gap > 0:  # 앞서 금액 환불(보상)이 있었다
            target = ledger.reduce(target, gap)
        deltas = ledger.align(conn, pool_id=pool_id, participation_id=row["id"], target=target, ref=f"reprice:{pool_id}:{seq}:{row['id']}", memo=f"공급 단가 {pool['seller_unit_price']}원 → {new_price}원")
        moved += deltas.get("PLATFORM_SPREAD", 0)
    detail = {"from": pool["seller_unit_price"], "to": new_price, "quantity": pool["current_quantity"], "spread_moved": moved}
    audit.record(conn, auth.SYSTEM, "pool.reprice", "pool", pool_id, detail)
    return detail


def list_open(conn: Conn) -> list[dict[str, Any]]:
    """후발 참여를 받는 공동구매."""
    rows = all_(
        conn,
        "SELECT p.id, s.code AS sku_code, s.name AS sku_name, p.region, p.buyer_unit_price AS unit_price, p.current_quantity, p.late_join_until, sp.stock_cap, o.lead_time_days "
        "FROM pools p JOIN skus s ON s.id = p.sku_id JOIN seller_products sp ON sp.seller_org_id = p.seller_org_id AND sp.sku_id = p.sku_id "
        "JOIN negotiation_offers o ON o.id = p.locked_offer_id WHERE p.status = 'LOCKED' AND p.late_join_until > %s ORDER BY p.late_join_until",
        (clock.now(),),
    )
    for row in rows:
        row["remaining_quantity"] = max(row.pop("stock_cap") - row["current_quantity"], 0)  # 재고 한도 자체는 보여 주지 않는다
    return rows


def join(conn: Conn, actor: Actor, pool_id: object, quantity: int, *, via: str = "USER") -> dict[str, Any]:
    """확정된 공동구매에 참여한다. 위임 범위 안이면 결제 대기로, 넘으면 주인의 승인 대기로 간다."""
    org_id = require_org(actor, "BUYER")
    try:
        whole(quantity, "수량", 1, 1_000_000)
    except RuleError as exc:
        raise errors.invalid(str(exc)) from None
    now = clock.now()
    peek = pools.get(conn, pool_id)
    # 잠금 순서: 위임장 → 풀 → 참여
    mandate_row = mandates.active_for_update(conn, org_id, peek["sku_id"])
    if mandate_row is None:
        raise errors.invalid("이 상품의 위임장이 없습니다. 먼저 위임장에 서명하세요.", code="no_mandate")
    pool = pools.get(conn, pool_id, for_update=True)
    if pool["status"] != "LOCKED" or pool["late_join_until"] is None or now >= pool["late_join_until"]:
        raise errors.conflict("late_join_closed", "후발 참여를 받지 않는 공동구매입니다.")
    product = _product(conn, pool)
    cap = min(product["stock_cap"], pool["max_quantity"]) if pool["max_quantity"] is not None else product["stock_cap"]
    if pool["current_quantity"] + quantity > cap:
        left = max(cap - pool["current_quantity"], 0)
        raise errors.conflict("over_stock_cap", f"남은 수량은 {left}개입니다.", remaining=left)
    existing = one(conn, "SELECT * FROM participations WHERE pool_id = %s AND buyer_org_id = %s FOR UPDATE", (pool_id, org_id))
    if existing and existing["status"] not in ("WITHDRAWN", "EXCLUDED"):
        raise errors.conflict("already_joined", "이미 참여한 공동구매입니다.")
    if existing and one(conn, "SELECT 1 FROM payments WHERE participation_id = %s AND status <> 'READY'", (existing["id"],)):
        raise errors.conflict("cannot_rejoin", "결제 기록이 있는 참여는 다시 열 수 없습니다.")
    offer = one(conn, "SELECT * FROM negotiation_offers WHERE id = %s", (pool["locked_offer_id"],))
    price = pool["buyer_unit_price"]
    decision = pools.decide(conn, mandate_row, unit_price=price, quantity=quantity, now=now, exclude_participation=existing["id"] if existing else None, is_substitute=offer["is_substitute"], lead_time_days=offer["lead_time_days"])
    if decision.outcome == "DENY":
        raise errors.forbidden("mandate_denied", "위임장이 끊겼거나 만료됐습니다.")
    status = "CONFIRMED" if decision.outcome == "ALLOW" else "PENDING_APPROVAL"
    if existing:
        part = one(
            conn,
            "UPDATE participations SET quantity = %s, committed_unit_price = %s, status = %s, joined_via = %s, mandate_id = %s, created_at = %s, updated_at = %s WHERE id = %s RETURNING *",
            (quantity, price, status, via, mandate_row["id"], now, now, existing["id"]),
        )
    else:
        part = one(
            conn,
            "INSERT INTO participations (pool_id, buyer_org_id, mandate_id, quantity, committed_unit_price, status, joined_via, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
            (pool_id, org_id, mandate_row["id"], quantity, price, status, via, now, now),
        )
    conn.execute("UPDATE pools SET current_quantity = current_quantity + %s, updated_at = %s WHERE id = %s", (quantity, now, pool_id))
    approval = None
    if status == "PENDING_APPROVAL":
        request = approvals.create_request(conn, actor, participation=part, stage="LOCK", reasons=list(decision.reasons), terms=negotiation.lock_terms(pool_id, offer, quantity, price))
        approval = {"id": request["id"], "status": "PENDING", "expires_at": request["expires_at"]}
    repriced = reprice(conn, pool_id)
    audit.record(conn, actor, "participation.late_join", "participation", part["id"], {"pool_id": str(pool_id), "quantity": quantity, "status": status, "reasons": list(decision.reasons), "via": via})
    sku = catalog.get_sku(conn, pool["sku_id"])
    return {
        "participation": {"id": part["id"], "status": status, "quantity": quantity, "unit_price": price, "amount": price * quantity},
        "decision": {"outcome": decision.outcome, "reasons": list(decision.reasons)},
        "approval": approval,
        "pool": {"id": pool["id"], "sku_code": sku["code"], "unit_price": price, "current_quantity": pool["current_quantity"] + quantity},
        "notice": NOTICE,
        "next_step": "주인이 결제창에서 결제하면 참여가 끝납니다." if status == "CONFIRMED" else "위임 범위를 넘어 승인 대기로 두었습니다. 주인만 승인할 수 있습니다.",
        "_repriced": repriced is not None,
    }


def close_window(conn: Conn, actor: Actor, pool_id: object, *, until: datetime | None = None) -> dict[str, Any]:
    """후발 참여 창을 닫거나 기한을 바꾼다."""
    require_operator(actor)
    pool = pools.get(conn, pool_id, for_update=True)
    if pool["status"] != "LOCKED":
        raise errors.conflict("bad_status", "확정된(주문 전) 공동구매만 후발 참여 기한을 바꿀 수 있습니다.")
    value = until or clock.now()
    if value.tzinfo is None:
        raise errors.invalid("시각에는 시간대가 있어야 합니다.")
    conn.execute("UPDATE pools SET late_join_until = %s, updated_at = %s WHERE id = %s", (value, clock.now(), pool_id))
    audit.record(conn, actor, "pool.late_join_window", "pool", pool_id, {"until": value.isoformat()})
    return pools.get(conn, pool_id)


def spread_report(conn: Conn, actor: Actor, pool_id: object) -> dict[str, Any]:
    """차익이 어디서 얼마나 생겼는지. 운영자가 본다."""
    require_operator(actor)
    pool = pools.get(conn, pool_id)
    sums = ledger.sums(conn, pool_id=pool_id)
    return {
        "buyer_unit_price": pool["buyer_unit_price"],
        "locked_seller_unit_price": pool["locked_seller_unit_price"],
        "seller_unit_price": pool["seller_unit_price"],
        "locked_quantity": pool["locked_quantity"],
        "current_quantity": pool["current_quantity"],
        "spread_per_unit": (pool["buyer_unit_price"] or 0) - (pool["seller_unit_price"] or 0),
        "expected_spread": pool["current_quantity"] * ((pool["buyer_unit_price"] or 0) - (pool["seller_unit_price"] or 0)),
        "ledger_spread": sums["PLATFORM_SPREAD"],
        "identity": ledger.identity(conn, pool_id),
    }


def _after_order(conn: Conn, pool_id: object) -> None:
    reprice(conn, pool_id)


def _after_refund(conn: Conn, refund: dict[str, Any], part: dict[str, Any], pool: dict[str, Any]) -> None:
    if pool["status"] == "LOCKED":  # 주문 전에만 수량에 따라 단가가 다시 정해진다
        reprice(conn, pool["id"])


def _mcp_tools(server: Any, run: Any) -> None:
    from moa.services import agent_surface

    @server.tool(
        description=(
            "이미 조건이 확정된 공동구매 가운데 아직 참여를 받는 것을 찾는다. "
            "언제: 모집 중인 공동구매를 놓쳤을 때. 돌려주는 것: 공동구매마다 확정 단가, 남은 수량, 참여 마감 시각. "
            "가격은 이미 정해져 있어 더 내려가지 않는다."
        )
    )
    def search_late_joinable() -> str:
        return run("search_late_joinable", lambda c, a: (agent_surface.require_buyer_agent(a), {"pools": list_open(c)})[1])

    @server.tool(
        description=(
            "조건이 확정된 공동구매에 뒤늦게 참여한다. 주인의 돈을 쓰겠다는 약속이다. "
            "언제: 확정 단가와 수량이 주인의 지침과 위임장에 맞을 때. "
            "돌려주는 것: CONFIRMED면 주인이 결제창에서 결제하면 끝나고, PENDING_APPROVAL이면 주인의 승인을 기다린다. "
            "notice에 차익 구조의 안내가 들어 있으니 주인에게 그대로 전한다. 결제는 에이전트가 하지 않는다."
        )
    )
    def late_join_pool(pool_id: str, quantity: int) -> str:
        return run("late_join_pool", lambda c, a: agent_join(c, a, pool_id, quantity))


def agent_join(conn: Conn, actor: Actor, pool_id: object, quantity: int) -> dict[str, Any]:
    from moa.services import agent_surface

    agent_surface.require_buyer_agent(actor)
    out = join(conn, actor, pool_id, quantity, via="AGENT")
    out.pop("_repriced", None)
    return out


hooks.register("pool.locked", _on_locked)
hooks.register("order.placed", _after_order)
hooks.register("refunds.succeeded", _after_refund)
hooks.register("mcp.tools", _mcp_tools)
