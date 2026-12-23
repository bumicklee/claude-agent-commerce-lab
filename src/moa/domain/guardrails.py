"""가드레일 규칙 엔진. 모델이 아니라 코드가 제안의 통과와 차단을 정한다.

같은 입력에 항상 같은 판정을 낸다. 판정에는 이유 코드가 붙는다.
차단에는 2가지가 있다.
- 사람이 검토해 풀어 줄 수 있는 차단(require_human=True): 비정상 단가, 설명 없는 인상
- 사람도 풀 수 없는 차단(HARD_BLOCK): 숫자 범위 위반, 하한가 위반, 허용 밖 약관, 단위 불일치, 지시 문장
  공급자가 제안을 고쳐 다시 내야 한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from moa.domain import textguard
from moa.domain.offer import MAX_ROUNDS, Offer, Verdict, is_int, numeric_bounds_ok

ENGINE = "guardrails-v1"
LOW_PRICE_PERCENT = 50      # 시세의 50% 아래면 비정상
HIGH_PRICE_PERCENT = 135    # 시세의 135% 위면 비정상
HIKE_PERMILLE = 1030        # 직전 제안보다 3% 넘게 오르면 이유가 필요하다
ALLOWED_TERM_KEYS = ("return_policy", "payment_terms", "partial_shipment_allowed", "shelf_life_min_days", "rationale_code")
HIKE_RATIONALE_CODES = ("RAW_MATERIAL_COST", "FX_RATE", "SHIPPING_COST", "QUANTITY_CHANGED")
MAX_TERM_TEXT = 200

HARD_BLOCK = frozenset({
    "INVALID_NUMERIC_BOUNDS",
    "MAX_NEGOTIATION_ROUND_EXCEEDED",
    "BELOW_SELLER_FLOOR",
    "UNAUTHORIZED_TERMS_KEY",
    "INVALID_TERMS_VALUE",
    "UNIT_PACK_MISMATCH",
    "EMBEDDED_INSTRUCTION",
    "COLLUSION_CONFIRMED",
})


@dataclass(frozen=True)
class GuardContext:
    reference_unit_price: int          # 시세 기준 단가(제안이 가리키는 상품의 것)
    pack_quantity: int                 # 상품의 포장 단위
    floor_unit_price: int | None = None  # 공급자가 등록한 하한가
    previous_own_price: int | None = None  # 같은 견적 요청에서 공급자가 직전에 낸 단가
    max_rounds: int = MAX_ROUNDS


def terms_problems(terms: Any) -> list[str]:
    if not isinstance(terms, dict):
        return ["INVALID_TERMS_VALUE"]
    problems = []
    if any(key not in ALLOWED_TERM_KEYS for key in terms):
        problems.append("UNAUTHORIZED_TERMS_KEY")
    for key, value in terms.items():
        if key == "partial_shipment_allowed":
            ok = isinstance(value, bool)
        elif key == "shelf_life_min_days":
            ok = is_int(value) and 0 <= value <= 3650
        else:
            ok = isinstance(value, str) and len(value) <= MAX_TERM_TEXT
        if key in ALLOWED_TERM_KEYS and not ok:
            problems.append("INVALID_TERMS_VALUE")
            break
    return problems


def evaluate(offer: Offer, ctx: GuardContext) -> Verdict:
    """제안 1건을 판정한다."""
    reasons: list[str] = []
    if not is_int(offer.round_number) or not 1 <= offer.round_number <= ctx.max_rounds:
        reasons.append("MAX_NEGOTIATION_ROUND_EXCEEDED")
    if not numeric_bounds_ok(offer):
        # 숫자가 범위 밖이면 나머지 비교는 의미가 없다.
        return Verdict("BLOCKED", tuple(["INVALID_NUMERIC_BOUNDS"] + reasons), False, ENGINE)

    price = offer.unit_price
    if price * 100 < ctx.reference_unit_price * LOW_PRICE_PERCENT:
        reasons.append("ABNORMALLY_LOW_PRICE")
    if price * 100 > ctx.reference_unit_price * HIGH_PRICE_PERCENT:
        reasons.append("ABNORMALLY_HIGH_PRICE")
    if ctx.floor_unit_price is not None and not offer.is_substitute and price < ctx.floor_unit_price:
        reasons.append("BELOW_SELLER_FLOOR")
    reasons += terms_problems(offer.terms)
    code = offer.terms.get("rationale_code") if isinstance(offer.terms, dict) else None
    if ctx.previous_own_price is not None and price * 1000 > ctx.previous_own_price * HIKE_PERMILLE and code not in HIKE_RATIONALE_CODES:
        reasons.append("UNEXPLAINED_PRICE_INCREASE")
    if not offer.is_substitute and offer.quoted_pack_quantity != ctx.pack_quantity:
        reasons.append("UNIT_PACK_MISMATCH")
    if textguard.scan(offer.terms, offer.rationale):
        reasons.append("EMBEDDED_INSTRUCTION")

    if reasons:
        reviewable = not any(r in HARD_BLOCK for r in reasons)
        return Verdict("BLOCKED", tuple(reasons), reviewable, ENGINE)
    if offer.is_substitute:
        # 대체품은 규칙으로는 통과지만 자동으로 고르지 않는다. 운영자가 고르고, 구매자가 각자 동의해야 한다.
        return Verdict("PASSED", ("SUBSTITUTE_REQUIRES_HUMAN",), True, ENGINE)
    return Verdict("PASSED", (), False, ENGINE)


def can_release(reason_codes: list[str] | tuple[str, ...]) -> bool:
    """사람이 풀어 줄 수 있는 차단인가."""
    return not any(r in HARD_BLOCK for r in reason_codes)
