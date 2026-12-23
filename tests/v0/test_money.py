"""v0: 돈과 단위의 규칙. 수용 기준 번호는 specs/v0-도메인-규칙.md를 따른다."""

from fractions import Fraction

import pytest

from moa.domain.money import (
    Pack,
    Tier,
    achievement_bps,
    ceiling_unit_price,
    convert_unit_price,
    fee_amount,
    landed_unit_price,
    line_total,
    next_tier,
    price_per_base,
    same_unit_price,
    savings_bps,
    unit_price_for,
    validate_tiers,
    whole,
)
from moa.errors import RuleError

COFFEE = Pack("g", 1000)  # 커피 원두 1kg
GUM = Pack("ea", 20)  # 강아지 껌 20개입
TIERS = (Tier(50, 26_000), Tier(100, 24_500), Tier(200, 23_000))
LIST = 28_000


@pytest.mark.parametrize("value", [True, False, 12.0, 1.5, "12", None, [1]])
def test_M1_whole_rejects_non_integers(value):
    with pytest.raises(RuleError):
        whole(value, "금액")


@pytest.mark.parametrize("value,minimum,ok", [(0, 0, True), (-1, 0, False), (0, 1, False), (1, 1, True), (10**12, 0, True), (10**12 + 1, 0, False)])
def test_M1_whole_bounds(value, minimum, ok):
    if ok:
        assert whole(value, "금액", minimum) == value
    else:
        with pytest.raises(RuleError):
            whole(value, "금액", minimum)


@pytest.mark.parametrize("price,qty,total", [(1, 1, 1), (24_500, 3, 73_500), (23_000, 200, 4_600_000)])
def test_M2_line_total(price, qty, total):
    assert line_total(price, qty) == total


@pytest.mark.parametrize("price,qty", [(0, 1), (1, 0), (-5, 2), (2.5, 2), (100, True)])
def test_M2_line_total_rejects_bad_input(price, qty):
    with pytest.raises(RuleError):
        line_total(price, qty)


def test_M3_pack_validation():
    with pytest.raises(RuleError):
        Pack("box", 12)
    with pytest.raises(RuleError):
        Pack("ea", 0)


def test_M3_price_per_base_is_exact():
    assert price_per_base(12_000, GUM) == Fraction(600)
    assert price_per_base(10_000, Pack("ea", 3)) == Fraction(10_000, 3)


@pytest.mark.parametrize(
    "quoted_price,quoted_pack,expected",
    [
        (600, Pack("ea", 1), 12_000),  # 낱개 견적을 20개입 단가로
        (12_000, Pack("ea", 20), 12_000),  # 같은 묶음
        (144_000, Pack("ea", 240), 12_000),  # 20개입 12봉이 든 1상자 견적
        (6_000, Pack("ea", 10), 12_000),
    ],
)
def test_M4_convert_unit_price(quoted_price, quoted_pack, expected):
    assert convert_unit_price(quoted_price, quoted_pack, GUM) == expected


def test_M4_box_price_is_not_mistaken_for_unit_price():
    """12봉이 든 1상자 가격 144,000원을 1봉 가격으로 읽으면 12배 차이가 난다."""
    box = Pack("ea", 240)
    assert not same_unit_price(144_000, GUM, 144_000, box)
    assert same_unit_price(12_000, GUM, 144_000, box)


def test_M4_convert_rejects_inexact_and_mixed_units():
    with pytest.raises(RuleError):
        convert_unit_price(1_000, Pack("ea", 3), GUM)  # 원 단위로 떨어지지 않는다
    with pytest.raises(RuleError):
        convert_unit_price(26_000, COFFEE, GUM)  # g과 낱개를 섞었다
    assert not same_unit_price(26_000, COFFEE, 26_000, GUM)


@pytest.mark.parametrize(
    "quantity,expected",
    [(0, 28_000), (49, 28_000), (50, 26_000), (99, 26_000), (100, 24_500), (199, 24_500), (200, 23_000), (10_000, 23_000)],
)
def test_M5_unit_price_for_tier_boundaries(quantity, expected):
    assert unit_price_for(LIST, TIERS, quantity) == expected


def test_M5_no_tiers_means_list_price():
    assert unit_price_for(LIST, (), 500) == LIST


@pytest.mark.parametrize(
    "tiers",
    [
        (Tier(50, 29_000),),  # 정가보다 비싸다
        (Tier(50, 26_000), Tier(50, 25_000)),  # 수량이 늘지 않는다
        (Tier(50, 26_000), Tier(100, 26_000)),  # 단가가 내려가지 않는다
        (Tier(100, 24_500), Tier(50, 26_000)),  # 순서가 거꾸로다
        (Tier(0, 26_000),),
        (Tier(50, 0),),
    ],
)
def test_M6_validate_tiers_rejects(tiers):
    with pytest.raises(RuleError):
        validate_tiers(LIST, tiers)


def test_M6_validate_tiers_accepts():
    assert validate_tiers(LIST, TIERS) == TIERS


@pytest.mark.parametrize("target,expected", [(1, 28_000), (50, 26_000), (120, 24_500), (200, 23_000)])
def test_M7_ceiling_unit_price(target, expected):
    assert ceiling_unit_price(LIST, TIERS, target) == expected


@pytest.mark.parametrize("quantity,expected", [(0, TIERS[0]), (50, TIERS[1]), (150, TIERS[2]), (200, None)])
def test_M7_next_tier(quantity, expected):
    assert next_tier(TIERS, quantity) == expected


@pytest.mark.parametrize("current,target,expected", [(0, 100, 0), (1, 3, 3_333), (50, 100, 5_000), (100, 100, 10_000), (130, 100, 13_000)])
def test_M8_achievement_bps(current, target, expected):
    assert achievement_bps(current, target) == expected


@pytest.mark.parametrize("unit,expected", [(28_000, 0), (24_500, 1_250), (23_000, 1_785), (30_000, 0)])
def test_M8_savings_bps(unit, expected):
    assert savings_bps(LIST, unit) == expected


@pytest.mark.parametrize("unit,ship,qty,expected", [(24_000, 0, 100, 24_000), (24_000, 30_000, 100, 24_300), (24_000, 30_000, 101, 24_298), (24_000, 1, 100, 24_001)])
def test_M9_landed_unit_price_rounds_up(unit, ship, qty, expected):
    assert landed_unit_price(unit, ship, qty) == expected
    assert (expected - unit) * qty >= ship  # 올림이므로 걷은 돈이 배송비보다 모자라지 않는다


@pytest.mark.parametrize("amount,bps,expected", [(0, 350, 0), (100_000, 350, 3_500), (99_999, 350, 3_499), (1, 350, 0), (2_450_000, 0, 0)])
def test_M10_fee_amount_rounds_down(amount, bps, expected):
    assert fee_amount(amount, bps) == expected


def test_M10_fee_rate_bounds():
    with pytest.raises(RuleError):
        fee_amount(1_000, 10_001)
    with pytest.raises(RuleError):
        fee_amount(1_000, 3.5)
