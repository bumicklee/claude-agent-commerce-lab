"""돈과 단위의 규칙. DB도 웹도 모른다. 정수만 다룬다.

- 금액은 모두 정수(원)다. 소수와 bool은 받지 않는다.
- 상품은 판매 단위(예: 20개입 1봉)와 기준 단위(예: 낱개 1개, 1g)를 함께 가진다.
- 가격을 비교할 때는 기준 단위로 바꿔서 본다. 12개입 1상자와 낱개 가격을 섞지 않기 위해서다.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

from moa.errors import RuleError, josa

MAX_WON = 10**12  # 1조 원. 이보다 큰 금액은 입력 실수로 본다.


def whole(value: object, name: str, minimum: int = 0, maximum: int = MAX_WON) -> int:
    """정수인지 확인한다. bool은 int의 한 종류라 따로 막는다. 12.0 같은 소수도 받지 않는다."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuleError(f"{josa(name, '은는')} 정수여야 합니다: {value!r}")
    if value < minimum:
        raise RuleError(f"{josa(name, '은는')} {minimum} 이상이어야 합니다: {value}")
    if value > maximum:
        raise RuleError(f"{josa(name, '은는')} {maximum} 이하여야 합니다: {value}")
    return value


def line_total(unit_price: int, quantity: int) -> int:
    """단가 × 수량. 둘 다 양의 정수여야 한다."""
    return whole(whole(unit_price, "단가", 1) * whole(quantity, "수량", 1), "합계", 1)


# ---------- 단위 환산 ----------


@dataclass(frozen=True)
class Pack:
    """판매 단위 1개에 기준 단위가 몇 개 들어 있는가. 예: 20개입 1봉은 Pack("ea", 20)."""

    base_unit: str  # "ea"(낱개) 또는 "g"
    quantity: int

    def __post_init__(self) -> None:
        if self.base_unit not in ("ea", "g"):
            raise RuleError(f"기준 단위는 ea 또는 g여야 합니다: {self.base_unit!r}")
        whole(self.quantity, "묶음 수량", 1)


def price_per_base(unit_price: int, pack: Pack) -> Fraction:
    """기준 단위 1개의 가격. 나누어떨어지지 않을 수 있어 분수로 돌려준다."""
    return Fraction(whole(unit_price, "단가", 1), pack.quantity)


def convert_unit_price(quoted_price: int, quoted: Pack, target: Pack) -> int:
    """다른 묶음으로 받은 견적 단가를 우리 판매 단위의 단가로 바꾼다.

    2가지 방법으로 계산해서 결과가 같을 때만 돌려준다(이중 계산).
    기준 단위가 다르거나 원 단위로 나누어떨어지지 않으면 거부한다. 반올림으로 맞추지 않는다.
    """
    if quoted.base_unit != target.base_unit:
        raise RuleError(f"기준 단위가 다릅니다: {quoted.base_unit}, {target.base_unit}")
    whole(quoted_price, "견적 단가", 1)
    # 방법 1: 기준 단위 가격을 거쳐서
    via_base = price_per_base(quoted_price, quoted) * target.quantity
    # 방법 2: 묶음의 비율로
    via_ratio = Fraction(quoted_price * target.quantity, quoted.quantity)
    if via_base != via_ratio:
        raise RuleError("단위 환산의 2가지 계산이 서로 다릅니다.")
    if via_base.denominator != 1:
        raise RuleError(
            f"단가 {quoted_price}원({quoted.quantity}{quoted.base_unit})을 "
            f"{target.quantity}{target.base_unit} 단위로 바꾸면 원 단위로 떨어지지 않습니다."
        )
    return whole(int(via_base), "환산 단가", 1)


def same_unit_price(price_a: int, pack_a: Pack, price_b: int, pack_b: Pack) -> bool:
    """두 견적이 기준 단위로 보면 같은 가격인가. 나눗셈 없이 곱셈으로 비교한다."""
    if pack_a.base_unit != pack_b.base_unit:
        return False
    return whole(price_a, "단가", 1) * pack_b.quantity == whole(price_b, "단가", 1) * pack_a.quantity


# ---------- 가격 단계 ----------


@dataclass(frozen=True)
class Tier:
    """모인 수량이 min_quantity 이상이면 단가가 unit_price원."""

    min_quantity: int
    unit_price: int


def validate_tiers(list_price: int, tiers: tuple[Tier, ...] | list[Tier]) -> tuple[Tier, ...]:
    whole(list_price, "정가", 1)
    previous: Tier | None = None
    for tier in tiers:
        whole(tier.min_quantity, "가격 단계의 수량", 1)
        whole(tier.unit_price, "가격 단계의 단가", 1)
        if tier.unit_price > list_price:
            raise RuleError("가격 단계의 단가가 정가보다 비쌉니다.")
        if previous is not None:
            if tier.min_quantity <= previous.min_quantity:
                raise RuleError("가격 단계의 수량은 뒤로 갈수록 많아져야 합니다.")
            if tier.unit_price >= previous.unit_price:
                raise RuleError("가격 단계의 단가는 뒤로 갈수록 싸져야 합니다.")
        previous = tier
    return tuple(tiers)


def unit_price_for(list_price: int, tiers: tuple[Tier, ...] | list[Tier], quantity: int) -> int:
    """모인 수량이 이만큼일 때의 단가. 어느 단계에도 못 미치면 정가."""
    whole(quantity, "수량", 0)
    price = list_price
    for tier in tiers:
        if quantity >= tier.min_quantity:
            price = tier.unit_price
    return price


def ceiling_unit_price(list_price: int, tiers: tuple[Tier, ...] | list[Tier], target_quantity: int) -> int:
    """성사됐을 때 낼 수 있는 가장 비싼 단가.

    성사되려면 목표 수량 이상이 모여야 하므로 최종 단가는 이 값을 넘지 않는다.
    위임 한도는 이 값으로 따진다. 다른 참여자가 빠져 단가가 올라도 한도를 넘지 않게.
    """
    return unit_price_for(list_price, tiers, whole(target_quantity, "목표 수량", 1))


def next_tier(tiers: tuple[Tier, ...] | list[Tier], quantity: int) -> Tier | None:
    """다음으로 단가가 내려가는 단계. 없으면 None."""
    for tier in tiers:
        if tier.min_quantity > quantity:
            return tier
    return None


def achievement_bps(current_quantity: int, target_quantity: int) -> int:
    """달성률(만분율, 내림). 100%를 넘으면 넘는 대로 돌려준다."""
    whole(current_quantity, "현재 수량", 0)
    whole(target_quantity, "목표 수량", 1)
    return current_quantity * 10_000 // target_quantity


def savings_bps(list_price: int, unit_price: int) -> int:
    """정가 대비 절감률(만분율, 내림)."""
    whole(list_price, "정가", 1)
    whole(unit_price, "단가", 1)
    if unit_price > list_price:
        return 0
    return (list_price - unit_price) * 10_000 // list_price


def landed_unit_price(unit_price: int, shipping_fee_total: int, quantity: int) -> int:
    """배송비를 수량으로 나눠 얹은 단가. 올림한다(내리면 걷은 돈이 배송비보다 모자란다)."""
    whole(unit_price, "단가", 1)
    whole(shipping_fee_total, "배송비", 0)
    whole(quantity, "수량", 1)
    return unit_price + -(-shipping_fee_total // quantity)


def fee_amount(amount: int, fee_bps: int) -> int:
    """수수료(내림). fee_bps는 만분율이다. 350이면 3.5%."""
    whole(amount, "금액", 0)
    whole(fee_bps, "수수료율", 0, 10_000)
    return amount * fee_bps // 10_000
