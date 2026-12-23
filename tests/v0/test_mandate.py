"""v0: 위임 검사. 수용 기준 번호는 specs/v0-도메인-규칙.md를 따른다."""

from datetime import datetime, timedelta, timezone

import pytest

from moa.domain.fingerprint import canonical_json, fingerprint
from moa.domain.mandate import Mandate, check_mandate, terms_hash, validate_mandate
from moa.errors import RuleError

NOW = datetime(2027, 1, 15, 9, 0, tzinfo=timezone.utc)
BASE = Mandate(max_unit_price=25_000, max_order_amount=300_000, monthly_limit=600_000, expires_at=NOW + timedelta(days=30))


def check(mandate=BASE, **kw):
    args = dict(unit_price=24_500, quantity=10, month_spent=0, now=NOW)
    args.update(kw)
    return check_mandate(mandate, **args)


def test_D1_within_all_limits_is_allowed():
    d = check()
    assert d.outcome == "ALLOW" and d.reasons == () and d.allowed


@pytest.mark.parametrize(
    "kw,reason",
    [
        (dict(unit_price=25_001), "OVER_UNIT_PRICE"),
        (dict(quantity=13), "OVER_ORDER_LIMIT"),  # 24,500 × 13 = 318,500
        (dict(month_spent=400_000), "OVER_MONTHLY_LIMIT"),  # 400,000 + 245,000
        (dict(is_substitute=True), "SUBSTITUTE_NOT_ALLOWED"),
        (dict(lead_time_days=15), "LEAD_TIME_TOO_LONG"),
    ],
)
def test_D2_each_limit_needs_approval(kw, reason):
    d = check(**kw)
    assert d.outcome == "NEEDS_APPROVAL"
    assert reason in d.reasons


@pytest.mark.parametrize(
    "kw",
    [
        dict(unit_price=25_000),  # 상한 단가와 같다
        dict(unit_price=25_000, quantity=12),  # 정확히 300,000
        dict(month_spent=355_000),  # 355,000 + 245,000 = 600,000
        dict(lead_time_days=14),
    ],
)
def test_D2_boundaries_are_inclusive(kw):
    assert check(**kw).outcome == "ALLOW"


def test_D3_several_reasons_are_all_reported():
    d = check(unit_price=26_000, quantity=20, month_spent=500_000)
    assert d.outcome == "NEEDS_APPROVAL"
    assert set(d.reasons) == {"OVER_UNIT_PRICE", "OVER_ORDER_LIMIT", "OVER_MONTHLY_LIMIT"}


def test_D4_substitute_always_asks_even_when_allowed():
    allowing = Mandate(25_000, 300_000, 600_000, allow_substitute=True)
    d = check(allowing, is_substitute=True)
    assert d.outcome == "NEEDS_APPROVAL" and d.reasons == ("SUBSTITUTE_NEEDS_CONSENT",)


def test_D5_auto_approve_off_always_asks():
    manual = Mandate(25_000, 300_000, 600_000, auto_approve=False)
    assert check(manual).reasons == ("AUTO_APPROVE_OFF",)


@pytest.mark.parametrize(
    "mandate,now,reason",
    [
        (Mandate(25_000, 300_000, 600_000, status="REVOKED"), NOW, "MANDATE_REVOKED"),
        (BASE, NOW + timedelta(days=30), "MANDATE_EXPIRED"),  # 만료 시각과 같으면 만료
        (BASE, NOW + timedelta(days=31), "MANDATE_EXPIRED"),
    ],
)
def test_D6_revoked_or_expired_is_denied(mandate, now, reason):
    d = check(mandate, now=now, unit_price=99_999)
    assert d.outcome == "DENY" and d.reasons == (reason,)


def test_D6_one_second_before_expiry_is_still_valid():
    assert check(now=NOW + timedelta(days=30) - timedelta(seconds=1)).outcome == "ALLOW"


@pytest.mark.parametrize("kw", [dict(unit_price=0), dict(quantity=0), dict(month_spent=-1), dict(unit_price=24_500.0), dict(now=datetime(2027, 1, 15))])
def test_D7_bad_input_raises(kw):
    with pytest.raises(RuleError):
        check(**kw)


@pytest.mark.parametrize(
    "mandate",
    [
        Mandate(0, 300_000, 600_000),
        Mandate(25_000, 700_000, 600_000),  # 1회 한도가 월 한도보다 크다
        Mandate(400_000, 300_000, 600_000),  # 상한 단가가 1회 한도보다 크다
        Mandate(25_000, 300_000, 600_000, max_lead_time_days=0),
        Mandate(25_000, 300_000, 600_000, expires_at=datetime(2027, 2, 1)),  # 시간대가 없다
    ],
)
def test_D8_validate_mandate_rejects(mandate):
    with pytest.raises(RuleError):
        validate_mandate(mandate)


def test_D9_terms_hash_changes_with_any_term():
    h = terms_hash(BASE, buyer_org_id="org-1", sku_code="COFFEE-1KG")
    assert len(h) == 64
    assert h == terms_hash(BASE, buyer_org_id="org-1", sku_code="COFFEE-1KG")
    changed = Mandate(25_001, 300_000, 600_000, expires_at=BASE.expires_at)
    assert h != terms_hash(changed, buyer_org_id="org-1", sku_code="COFFEE-1KG")
    assert h != terms_hash(BASE, buyer_org_id="org-2", sku_code="COFFEE-1KG")
    assert h != terms_hash(BASE, buyer_org_id="org-1", sku_code="CATFOOD-2KG")


def test_D9_status_is_not_part_of_signed_terms():
    revoked = Mandate(25_000, 300_000, 600_000, expires_at=BASE.expires_at, status="REVOKED")
    assert terms_hash(BASE, buyer_org_id="o", sku_code="s") == terms_hash(revoked, buyer_org_id="o", sku_code="s")


def test_D10_fingerprint_ignores_key_order():
    assert fingerprint({"a": 1, "b": [1, 2]}) == fingerprint({"b": [1, 2], "a": 1})
    assert canonical_json({"b": 1, "a": "가"}) == '{"a":"가","b":1}'
    assert fingerprint({"a": 1}) != fingerprint({"a": 2})
