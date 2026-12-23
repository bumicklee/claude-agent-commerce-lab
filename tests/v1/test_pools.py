"""v1: 풀과 참여, 동시 참여. 수용 기준은 specs/v1-코어-거래.md."""

from datetime import timedelta

import psycopg
import pytest

from helpers import run_together
from moa import clock, errors
from moa.services import pools


def test_P1_join_raises_achievement(rt, world):
    sku = world.sku()
    pool = world.pool(sku)
    assert pool["achievement_bps"] == 0 and pool["expected_unit_price"] == 28_000 and pool["ceiling_unit_price"] == 24_500
    buyers = [world.buyer(f"카페 {i}") for i in range(3)]
    for b in buyers:
        world.mandate(b, sku)
    out = [world.join(b, pool, q) for b, q in zip(buyers, (20, 30, 10))]
    assert [o["pool"]["achievement_bps"] for o in out] == [2_000, 5_000, 6_000]
    assert out[-1]["pool"]["expected_unit_price"] == 26_000
    assert out[-1]["pool"]["next_tier"] == {"min_quantity": 100, "unit_price": 24_500}
    assert out[0]["participation"]["committed_unit_price"] == 24_500  # 성사됐을 때의 가장 비싼 단가


@pytest.mark.parametrize(
    "over,quantity,reason",
    [
        (dict(max_unit_price=24_000, max_order_amount=600_000), 5, "OVER_UNIT_PRICE"),
        (dict(max_order_amount=100_000, monthly_limit=1_500_000), 5, "OVER_ORDER_LIMIT"),  # 24,500 × 5
        (dict(max_lead_time_days=7), 2, "LEAD_TIME_TOO_LONG"),
        (dict(auto_approve=False), 2, "AUTO_APPROVE_OFF"),
    ],
)
def test_P2_join_over_mandate_is_rejected_with_reasons(world, over, quantity, reason):
    buyer, sku = world.buyer(), world.sku()
    world.mandate(buyer, sku, **over)
    pool = world.pool(sku)
    with pytest.raises(errors.MoaError) as exc:
        world.join(buyer, pool, quantity)
    assert exc.value.code == "needs_approval" and reason in exc.value.extra["reasons"]
    assert world.row("SELECT current_quantity FROM pools")["current_quantity"] == 0
    assert world.row("SELECT count(*) AS n FROM participations")["n"] == 0


def test_P2_monthly_limit_counts_other_pools(world):
    buyer, sku = world.buyer(), world.sku()
    world.mandate(buyer, sku, max_order_amount=300_000, monthly_limit=500_000)
    first, second = world.pool(sku), world.pool(sku)
    world.join(buyer, first, 12)  # 294,000
    with pytest.raises(errors.MoaError) as exc:
        world.join(buyer, second, 9)  # 220,500을 더하면 514,500
    assert exc.value.extra["reasons"] == ["OVER_MONTHLY_LIMIT"]
    world.join(buyer, second, 8)  # 196,000을 더하면 490,000


def test_P3_no_mandate_revoked_or_expired(rt, world):
    buyer, sku = world.buyer(), world.sku()
    pool = world.pool(sku)
    with pytest.raises(errors.MoaError) as exc:
        world.join(buyer, pool, 1)
    assert exc.value.code == "no_mandate"
    world.mandate(buyer, sku, expires_at=clock.now() + timedelta(hours=1))
    clock.advance(hours=2)
    with pytest.raises(errors.MoaError) as exc:
        world.join(buyer, pool, 1)
    assert exc.value.code == "mandate_denied" and exc.value.status == 403


@pytest.mark.parametrize("quantity", [0, -1, 1.5, True, "3"])
def test_P3_bad_quantity(world, quantity):
    buyer, sku = world.buyer(), world.sku()
    world.mandate(buyer, sku)
    with pytest.raises(errors.MoaError) as exc:
        world.join(buyer, world.pool(sku), quantity)
    assert exc.value.status == 422


def test_P4_closed_after_deadline_and_double_join(world):
    buyer, sku = world.buyer(), world.sku()
    world.mandate(buyer, sku)
    pool = world.pool(sku, deadline_at=clock.now() + timedelta(hours=1))
    world.join(buyer, pool, 2)
    with pytest.raises(errors.MoaError) as exc:
        world.join(buyer, pool, 2)
    assert exc.value.code == "already_joined"
    other = world.buyer("다른 카페")
    world.mandate(other, sku)
    clock.advance(hours=1)
    with pytest.raises(errors.MoaError) as exc:
        world.join(other, pool, 2)
    assert exc.value.code == "pool_closed"


def test_P5_withdraw_and_rejoin(rt, world):
    buyer, sku = world.buyer(), world.sku()
    world.mandate(buyer, sku)
    pool = world.pool(sku)
    part = world.join(buyer, pool, 10)["participation"]
    with rt.db.tx() as conn:
        out = pools.withdraw(conn, buyer, part["id"])
    assert out["pool"]["current_quantity"] == 0 and out["participation"]["status"] == "WITHDRAWN"
    with pytest.raises(errors.MoaError), rt.db.tx() as conn:
        pools.withdraw(conn, buyer, part["id"])
    again = world.join(buyer, pool, 4)
    assert again["participation"]["id"] == part["id"] and again["pool"]["current_quantity"] == 4


def test_P5_cannot_withdraw_someone_elses(rt, world):
    a, b, sku = world.buyer("A"), world.buyer("B"), world.sku()
    world.mandate(a, sku)
    part = world.join(a, world.pool(sku), 3)["participation"]
    with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
        pools.withdraw(conn, b, part["id"])
    assert exc.value.status == 404


def test_P6_capacity_is_enforced(world):
    sku = world.sku()
    pool = world.pool(sku, target_quantity=10, max_quantity=15)
    a, b = world.buyer("A"), world.buyer("B")
    world.mandate(a, sku)
    world.mandate(b, sku)
    world.join(a, pool, 12)
    with pytest.raises(errors.MoaError) as exc:
        world.join(b, pool, 4)
    assert exc.value.code == "over_capacity" and exc.value.extra["remaining"] == 3
    world.join(b, pool, 3)


def test_P6_database_refuses_quantity_over_capacity(rt, world):
    """코드가 검사를 빠뜨려도 DB의 제약 조건이 막는다."""
    pool = world.pool(world.sku(), target_quantity=10, max_quantity=15)
    with pytest.raises(psycopg.errors.CheckViolation), rt.db.tx() as conn:
        conn.execute("UPDATE pools SET current_quantity = 16 WHERE id = %s", (pool["id"],))
    with pytest.raises(psycopg.errors.CheckViolation), rt.db.tx() as conn:
        conn.execute("UPDATE pools SET current_quantity = -1 WHERE id = %s", (pool["id"],))


@pytest.mark.parametrize(
    "over",
    [
        dict(tiers=[{"min_quantity": 50, "unit_price": 30_000}]),
        dict(tiers=[{"min_quantity": 50, "unit_price": 26_000.5}]),
        dict(target_quantity=0),
        dict(target_quantity=100, max_quantity=50),
        dict(list_unit_price=0),
    ],
)
def test_P7_create_validation(world, over):
    with pytest.raises(errors.MoaError) as exc:
        world.pool(world.sku(), **over)
    assert exc.value.status == 422


def test_P7_only_operator_creates_and_manages(rt, world):
    buyer, sku = world.buyer(), world.sku()
    with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
        pools.create(conn, buyer, sku_id=sku["id"], region="KR-11", list_unit_price=28_000, tiers=[], target_quantity=10, deadline_at=clock.now() + timedelta(days=1))
    assert exc.value.code == "operator_only"
    pool = world.pool(sku)
    with pytest.raises(errors.MoaError), rt.db.tx() as conn:
        pools.cancel(conn, buyer, pool["id"], "임의 취소")


def test_P8_extend_and_cancel(rt, world):
    buyer, sku, op = world.buyer(), world.sku(), world.operator()
    world.mandate(buyer, sku)
    pool = world.pool(sku, deadline_at=clock.now() + timedelta(hours=2))
    world.join(buyer, pool, 5)
    with rt.db.tx() as conn:
        longer = pools.extend(conn, op, pool["id"], clock.now() + timedelta(days=2))
    assert longer["extended_count"] == 1 and longer["seconds_left"] > 86_400
    with pytest.raises(errors.MoaError), rt.db.tx() as conn:
        pools.extend(conn, op, pool["id"], clock.now() + timedelta(hours=1))
    with rt.db.tx() as conn:
        cancelled = pools.cancel(conn, op, pool["id"], "공급자 사정")
    assert cancelled["status"] == "CANCELLED" and cancelled["current_quantity"] == 0
    assert world.row("SELECT status FROM participations")["status"] == "EXCLUDED"


def test_P9_merge_moves_participations(rt, world):
    sku, op = world.sku(), world.operator()
    small, big = world.pool(sku), world.pool(sku)
    a, b = world.buyer("A"), world.buyer("B")
    world.mandate(a, sku)
    world.mandate(b, sku, max_order_amount=1_000_000, monthly_limit=2_000_000)
    world.join(a, small, 10)
    world.join(b, small, 5)
    world.join(b, big, 20)
    with rt.db.tx() as conn:
        merged = pools.merge(conn, op, small["id"], big["id"])
    assert merged["current_quantity"] == 35
    assert world.row("SELECT status, merged_into FROM pools WHERE id = %s", (small["id"],)) == {"status": "MERGED", "merged_into": big["id"]}
    total = world.row("SELECT sum(quantity) AS q FROM participations WHERE pool_id = %s AND status = 'JOINED'", (big["id"],))["q"]
    assert total == 35


def test_P9_merge_requires_same_terms(rt, world):
    sku, op = world.sku(), world.operator()
    one, two = world.pool(sku), world.pool(sku, list_unit_price=29_000)
    with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
        pools.merge(conn, op, one["id"], two["id"])
    assert exc.value.code == "different_terms"


# ---------- 경쟁 조건 ----------


@pytest.mark.race
def test_R1_concurrent_joins_never_exceed_capacity(rt, world):
    """8명이 동시에 10개씩 참여한다. 재고 한도는 35개다. 3명만 성공해야 한다."""
    sku = world.sku()
    pool = world.pool(sku, target_quantity=10, max_quantity=35)
    buyers = [world.buyer(f"카페 {i}") for i in range(8)]
    for b in buyers:
        world.mandate(b, sku)
    results = run_together([lambda b=b: world.join(b, pool, 10) for b in buyers])
    ok = [r for r in results if isinstance(r, dict)]
    failed = [r for r in results if isinstance(r, errors.MoaError)]
    assert len(ok) == 3 and len(failed) == 5 and all(f.code == "over_capacity" for f in failed)
    state = world.row("SELECT current_quantity FROM pools WHERE id = %s", (pool["id"],))
    joined = world.row("SELECT COALESCE(sum(quantity), 0) AS q FROM participations WHERE status = 'JOINED'")
    assert state["current_quantity"] == joined["q"] == 30


@pytest.mark.race
def test_R2_concurrent_joins_do_not_lose_updates(rt, world):
    """한도 없이 12명이 동시에 참여한다. 풀의 수량은 참여 수량의 합과 같아야 한다."""
    sku = world.sku()
    pool = world.pool(sku)
    buyers = [world.buyer(f"카페 {i}") for i in range(12)]
    for b in buyers:
        world.mandate(b, sku)
    results = run_together([lambda b=b, q=i + 1: world.join(b, pool, q) for i, b in enumerate(buyers)])
    assert all(isinstance(r, dict) for r in results), results
    assert world.row("SELECT current_quantity FROM pools WHERE id = %s", (pool["id"],))["current_quantity"] == sum(range(1, 13))


@pytest.mark.race
def test_R3_same_buyer_cannot_pass_monthly_limit_through_two_pools(rt, world):
    """같은 구매자가 2개의 풀에 동시에 참여한다. 월 한도는 1건만 허용한다."""
    buyer, sku = world.buyer(), world.sku()
    world.mandate(buyer, sku, max_order_amount=300_000, monthly_limit=400_000)
    first, second = world.pool(sku), world.pool(sku)
    results = run_together([lambda: world.join(buyer, first, 12), lambda: world.join(buyer, second, 12)])
    ok = [r for r in results if isinstance(r, dict)]
    failed = [r for r in results if isinstance(r, errors.MoaError)]
    assert len(ok) == 1 and len(failed) == 1
    assert failed[0].code == "needs_approval" and failed[0].extra["reasons"] == ["OVER_MONTHLY_LIMIT"]


@pytest.mark.race
def test_R4_double_submit_creates_one_participation(rt, world):
    buyer, sku = world.buyer(), world.sku()
    world.mandate(buyer, sku)
    pool = world.pool(sku)
    results = run_together([lambda: world.join(buyer, pool, 5) for _ in range(4)])
    assert sum(isinstance(r, dict) for r in results) == 1
    assert world.row("SELECT count(*) AS n FROM participations")["n"] == 1
    assert world.row("SELECT current_quantity FROM pools")["current_quantity"] == 5
