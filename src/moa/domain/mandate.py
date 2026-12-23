"""위임 검사. 구매자가 서명한 범위 안의 일인지 판정하는 순수 함수.

결과는 3가지다.
- ALLOW: 범위 안이다. 사람에게 다시 확인하지 않고 진행해도 된다.
- NEEDS_APPROVAL: 범위를 넘는다. 구매자가 승인해야 진행한다.
- DENY: 위임장이 끊겼거나 만료됐다. 승인으로도 진행할 수 없다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

from moa.domain.fingerprint import fingerprint
from moa.domain.money import whole
from moa.errors import RuleError

Outcome = Literal["ALLOW", "NEEDS_APPROVAL", "DENY"]


@dataclass(frozen=True)
class Mandate:
    max_unit_price: int  # 상한 단가(원)
    max_order_amount: int  # 1회 한도(원)
    monthly_limit: int  # 월 한도(원)
    allow_substitute: bool = False
    auto_approve: bool = True  # False면 범위 안이어도 매번 승인을 받는다
    max_lead_time_days: int = 14
    expires_at: datetime | None = None
    status: str = "ACTIVE"  # ACTIVE | REVOKED

    def terms(self) -> dict[str, object]:
        """서명 대상이 되는 조건. 상태는 조건이 아니다."""
        return {
            "max_unit_price": self.max_unit_price,
            "max_order_amount": self.max_order_amount,
            "monthly_limit": self.monthly_limit,
            "allow_substitute": self.allow_substitute,
            "auto_approve": self.auto_approve,
            "max_lead_time_days": self.max_lead_time_days,
            "expires_at": self.expires_at.astimezone(timezone.utc).isoformat() if self.expires_at else None,
        }


def validate_mandate(mandate: Mandate) -> Mandate:
    whole(mandate.max_unit_price, "상한 단가", 1)
    whole(mandate.max_order_amount, "1회 한도", 1)
    whole(mandate.monthly_limit, "월 한도", 1)
    whole(mandate.max_lead_time_days, "최대 납기", 1, 365)
    if mandate.max_order_amount > mandate.monthly_limit:
        raise RuleError("1회 한도가 월 한도보다 클 수 없습니다.")
    if mandate.max_unit_price > mandate.max_order_amount:
        raise RuleError("상한 단가가 1회 한도보다 클 수 없습니다.")
    if mandate.expires_at is not None and mandate.expires_at.tzinfo is None:
        raise RuleError("만료 시각에는 시간대가 있어야 합니다.")
    return mandate


def terms_hash(mandate: Mandate, *, buyer_org_id: str, sku_code: str) -> str:
    """서명 해시. 누가, 어떤 상품에, 어떤 조건으로 맡겼는지를 묶는다."""
    return fingerprint({"buyer_org_id": buyer_org_id, "sku_code": sku_code, "terms": mandate.terms()})


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def allowed(self) -> bool:
        return self.outcome == "ALLOW"


def check_mandate(
    mandate: Mandate,
    *,
    unit_price: int,
    quantity: int,
    month_spent: int,
    now: datetime,
    is_substitute: bool = False,
    lead_time_days: int | None = None,
) -> Decision:
    """이 주문이 위임 범위 안인지 본다.

    month_spent는 이번 달에 이 위임장으로 이미 쓴(쓰기로 한) 금액이다. 이번 주문은 넣지 않는다.
    """
    whole(unit_price, "단가", 1)
    whole(quantity, "수량", 1)
    whole(month_spent, "이번 달 사용액", 0)
    if now.tzinfo is None:
        raise RuleError("현재 시각에는 시간대가 있어야 합니다.")

    if mandate.status != "ACTIVE":
        return Decision("DENY", ("MANDATE_REVOKED",))
    if mandate.expires_at is not None and now >= mandate.expires_at:
        return Decision("DENY", ("MANDATE_EXPIRED",))

    amount = unit_price * quantity
    reasons: list[str] = []
    if unit_price > mandate.max_unit_price:
        reasons.append("OVER_UNIT_PRICE")
    if amount > mandate.max_order_amount:
        reasons.append("OVER_ORDER_LIMIT")
    if month_spent + amount > mandate.monthly_limit:
        reasons.append("OVER_MONTHLY_LIMIT")
    if is_substitute:
        # 대체품은 허용으로 서명했더라도 자동으로 바꾸지 않는다. 매번 구매자의 동의를 받는다.
        reasons.append("SUBSTITUTE_NEEDS_CONSENT" if mandate.allow_substitute else "SUBSTITUTE_NOT_ALLOWED")
    if lead_time_days is not None and lead_time_days > mandate.max_lead_time_days:
        reasons.append("LEAD_TIME_TOO_LONG")
    if not mandate.auto_approve:
        reasons.append("AUTO_APPROVE_OFF")
    if reasons:
        return Decision("NEEDS_APPROVAL", tuple(reasons))
    return Decision("ALLOW")
