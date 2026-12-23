"""원장. 추가만 가능한 줄들의 합으로 돈의 상태를 말한다.

항등식(공동구매마다, 그리고 전체로):
    구매자 결제(BUYER_CAPTURE) - 환불(BUYER_REFUND)
        = 공급자 정산(SELLER_PAYABLE) + 수수료(PLATFORM_FEE) + 차익(PLATFORM_SPREAD)

SELLER_PAYOUT은 공급자에게 실제로 보낸 돈의 기록이다. 항등식에는 들어가지 않고, 정산액을 넘지 않는지만 본다.
"""

from __future__ import annotations

from typing import Any

from moa import clock
from moa.db.core import Conn, all_, one
from moa.domain.money import fee_amount

ALLOCATION_TYPES = ("SELLER_PAYABLE", "PLATFORM_FEE", "PLATFORM_SPREAD")


def post(conn: Conn, *, ref: str, pool_id: object, entry_type: str, amount: int, participation_id: object | None = None, payment_id: str | None = None, memo: str = "") -> bool:
    """원장에 1줄을 적는다. 같은 ref가 이미 있으면 적지 않는다(같은 일을 2번 적지 않는다). 금액이 0이면 적지 않는다."""
    if amount == 0:
        return False
    row = one(
        conn,
        "INSERT INTO ledger_entries (ref, pool_id, participation_id, payment_id, entry_type, amount, memo, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (ref) DO NOTHING RETURNING id",
        (ref, pool_id, participation_id, payment_id, entry_type, amount, memo, clock.now()),
    )
    return row is not None


def allocation(quantity: int, buyer_unit_price: int, seller_unit_price: int, fee_bps: int) -> dict[str, int]:
    """참여 1건의 결제액을 3곳으로 나눈다. 셋의 합은 항상 결제액과 같다.

    수수료는 결제액 기준으로 계산해 공급자 몫에서 뗀다(원 미만은 버린다). 차익은 구매 단가와 공급 단가의 차이다.
    """
    gross = quantity * buyer_unit_price
    supply = quantity * seller_unit_price
    fee = min(fee_amount(gross, fee_bps), supply)
    return {"SELLER_PAYABLE": supply - fee, "PLATFORM_FEE": fee, "PLATFORM_SPREAD": gross - supply}


def reduce(current: dict[str, int], amount: int) -> dict[str, int]:
    """금액만큼 줄인 배분. 공급자 몫, 수수료, 차익의 순서로 줄인다(보상성 부분 환불)."""
    left, out = amount, dict(current)
    for key in ALLOCATION_TYPES:
        cut = min(out[key], left)
        out[key] -= cut
        left -= cut
    if left:
        raise ValueError("배분된 금액보다 많이 줄일 수 없습니다.")
    return out


def sums(conn: Conn, *, pool_id: object | None = None, participation_id: object | None = None) -> dict[str, int]:
    rows = all_(
        conn,
        "SELECT entry_type, COALESCE(SUM(amount), 0)::bigint AS total FROM ledger_entries "
        "WHERE (%s::uuid IS NULL OR pool_id = %s::uuid) AND (%s::uuid IS NULL OR participation_id = %s::uuid) GROUP BY entry_type",
        (pool_id, pool_id, participation_id, participation_id),
    )
    out = {t: 0 for t in ("BUYER_CAPTURE", "BUYER_REFUND", "SELLER_PAYOUT") + ALLOCATION_TYPES}
    out.update({r["entry_type"]: r["total"] for r in rows})
    return out


def align(conn: Conn, *, pool_id: object, participation_id: object, target: dict[str, int], ref: str, memo: str) -> dict[str, int]:
    """참여 1건의 배분을 target에 맞춘다. 지금 값과의 차이만 새 줄로 적는다. 적은 차이를 돌려준다."""
    current = sums(conn, participation_id=participation_id)
    deltas = {}
    for key in ALLOCATION_TYPES:
        delta = target[key] - current[key]
        if post(conn, ref=f"{ref}:{key}", pool_id=pool_id, participation_id=participation_id, entry_type=key, amount=delta, memo=memo):
            deltas[key] = delta
    return deltas


def identity(conn: Conn, pool_id: object | None = None) -> dict[str, Any]:
    """항등식의 양쪽과 차이. 차이가 0이 아니면 무엇인가 잘못된 것이다."""
    s = sums(conn, pool_id=pool_id)
    left = s["BUYER_CAPTURE"] - s["BUYER_REFUND"]
    right = s["SELLER_PAYABLE"] + s["PLATFORM_FEE"] + s["PLATFORM_SPREAD"]
    return {
        "captured": s["BUYER_CAPTURE"], "refunded": s["BUYER_REFUND"], "seller_payable": s["SELLER_PAYABLE"], "platform_fee": s["PLATFORM_FEE"],
        "platform_spread": s["PLATFORM_SPREAD"], "seller_payout": s["SELLER_PAYOUT"], "difference": left - right, "balanced": left == right,
    }


def entries(conn: Conn, pool_id: object) -> list[dict[str, Any]]:
    return all_(conn, "SELECT * FROM ledger_entries WHERE pool_id = %s ORDER BY id", (pool_id,))
