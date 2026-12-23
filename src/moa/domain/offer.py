"""구조화된 제안과 판정. 자유 대화가 아니라 정해진 항목만 주고받는다."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from moa.domain.money import landed_unit_price

MAX_ROUNDS = 3


@dataclass(frozen=True)
class Offer:
    round_number: int
    sender_type: str  # ORCHESTRATOR | SELLER_AGENT | SELLER_HUMAN
    unit_price: int
    min_moq: int
    lead_time_days: int
    shipping_fee_total: int = 0
    quoted_pack_quantity: int = 1
    is_substitute: bool = False
    terms: dict[str, Any] = field(default_factory=dict)
    rationale: str = ""

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "Offer":
        return cls(
            round_number=row["round_number"],
            sender_type=row["sender_type"],
            unit_price=row["unit_price"],
            min_moq=row["min_moq"],
            lead_time_days=row["lead_time_days"],
            shipping_fee_total=row["shipping_fee_total"],
            quoted_pack_quantity=row["quoted_pack_quantity"],
            is_substitute=row["is_substitute"],
            terms=dict(row["terms_json"] or {}),
            rationale=row["rationale"],
        )


@dataclass(frozen=True)
class Verdict:
    status: Literal["PASSED", "BLOCKED"]
    reason_codes: tuple[str, ...] = ()
    require_human: bool = False
    engine: str = "basic"

    @property
    def passed(self) -> bool:
        return self.status == "PASSED"


def is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def numeric_bounds_ok(offer: Offer) -> bool:
    fields = (offer.unit_price, offer.min_moq, offer.lead_time_days, offer.shipping_fee_total, offer.quoted_pack_quantity, offer.round_number)
    if not all(is_int(v) for v in fields):
        return False
    return offer.unit_price > 0 and offer.min_moq > 0 and offer.lead_time_days >= 0 and offer.shipping_fee_total >= 0 and offer.quoted_pack_quantity > 0


def basic_verdict(offer: Offer, max_rounds: int = MAX_ROUNDS) -> Verdict:
    """v3의 기본 검사: 숫자의 범위와 라운드 수만 본다. v4의 규칙 엔진이 이 자리를 대신한다."""
    reasons = []
    if not numeric_bounds_ok(offer):
        reasons.append("INVALID_NUMERIC_BOUNDS")
    if not is_int(offer.round_number) or offer.round_number > max_rounds or offer.round_number < 1:
        reasons.append("MAX_NEGOTIATION_ROUND_EXCEEDED")
    return Verdict("BLOCKED" if reasons else "PASSED", tuple(reasons))


@dataclass(frozen=True)
class Candidate:
    offer_id: str
    seq: int
    unit_price: int
    shipping_fee_total: int
    min_moq: int
    lead_time_days: int
    is_substitute: bool
    stock_cap: int


def pick_best(candidates: list[Candidate], *, quantity: int, max_lead_time_days: int) -> tuple[Candidate | None, dict[str, str]]:
    """통과한 제안 가운데 조건에 맞고 가장 싼 것을 고른다. 고르지 않은 제안은 이유를 함께 돌려준다.

    순서: 배송비를 얹은 단가가 낮은 것, 납기가 짧은 것, 먼저 온 것.
    대체품 제안은 자동으로 고르지 않는다.
    """
    skipped: dict[str, str] = {}
    usable = []
    for c in candidates:
        if c.is_substitute:
            skipped[c.offer_id] = "SUBSTITUTE_NEEDS_HUMAN"
        elif c.min_moq > quantity:
            skipped[c.offer_id] = "BELOW_MOQ"
        elif c.stock_cap < quantity:
            skipped[c.offer_id] = "OVER_STOCK_CAP"
        elif c.lead_time_days > max_lead_time_days:
            skipped[c.offer_id] = "LEAD_TIME_TOO_LONG"
        else:
            usable.append(c)
    if not usable:
        return None, skipped
    best = min(usable, key=lambda c: (landed_unit_price(c.unit_price, c.shipping_fee_total, quantity), c.lead_time_days, c.seq))
    return best, skipped
