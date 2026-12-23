"""v7: 정기 재주문. 두 번째 주기가 사람 손 없이 돈다."""

from __future__ import annotations

import pytest

from helpers import login, run_together
from moa import clock, errors
from moa.payments.fake_portone import FAKE_BILLING_KEY
from moa.services import approvals, ledger, mandates, negotiation, payments, reorder


def gw(world):
    return world.rt.extras["gateway"]


def subscriber(world, sku, name="카페 모아", key=True, **mandate):
    buyer = world.buyer(name)
    world.mandate(buyer, sku, **{"max_order_amount": 5_000_000, "monthly_limit": 20_000_000, "expires_at": clock.now().replace(year=clock.now().year + 2), **mandate})
    if key:
        payments.register_billing_key(world.rt, buyer, FAKE_BILLING_KEY)
    return buyer


def subscribe(world, buyer, sku, quantity=60, interval_days=30, **kw):
    with world.db.tx() as conn:
        return reorder.create(conn, buyer, sku_id=sku["id"], quantity=quantity, interval_days=interval_days, **kw)


def seller_for(world, sku):
    seller = world.seller("가상 로스터리")
    with world.db.tx() as conn:
        negotiation.register_product(conn, seller, sku_id=sku["id"], list_unit_price=26_000, tiers=[{"min_quantity": 50, "unit_price": 24_800}, {"min_quantity": 100, "unit_price": 24_000}], floor_unit_price=22_000, stock_cap=500, lead_time_days=5)
    return seller


def negotiate_and_lock(world, pool_id, price=24_000):
    with world.db.tx() as conn:
        negotiation.open_negotiation(conn, world.operator(), pool_id, force=True)
    negotiation.run(world.rt, world.operator(), pool_id, seller_reply=lambda mode, ctx, rfq: {"unit_price": price, "accepts": True, "decline": False})
    with world.db.tx() as conn:
        return negotiation.lock(conn, world.operator(), pool_id)


def sub_row(world, sub):
    return world.row("SELECT * FROM subscriptions WHERE id = %s", (sub["id"],))


def test_subscription_needs_owner_mandate_and_billing_key(world):
    sku = world.sku()
    with pytest.raises(errors.MoaError) as no_mandate:
        subscribe(world, world.buyer("위임장 없는 카페"), sku)
    assert no_mandate.value.code == "no_mandate"
    without_key = subscriber(world, sku, "결제 수단 없는 카페", key=False)
    with pytest.raises(errors.MoaError) as no_key:
        subscribe(world, without_key, sku)
    assert no_key.value.code == "no_billing_key"
    buyer = subscriber(world, sku)
    with world.db.tx() as conn:
        agent = approvals.actor_for_key(conn, approvals.issue_key(conn, buyer, name="구매 에이전트")["key"])
    with pytest.raises(errors.MoaError) as human:
        subscribe(world, agent, sku)
    assert human.value.code == "human_only"
    for bad in (dict(quantity=0), dict(interval_days=3), dict(interval_days=365)):
        with pytest.raises(errors.MoaError):
            subscribe(world, buyer, sku, **bad)
    sub = subscribe(world, buyer, sku)
    assert sub["status"] == "ACTIVE" and sub["cycle_no"] == 0
    with pytest.raises(errors.MoaError) as dup:
        subscribe(world, buyer, sku)
    assert dup.value.code == "subscription_exists"


def test_two_cycles_run_without_a_human(world):
    sku = world.sku()
    seller_for(world, sku)
    a, b = subscriber(world, sku, "카페 1호점"), subscriber(world, sku, "카페 2호점")
    first_pool = world.pool(sku)
    sub_a, sub_b = subscribe(world, a, sku, quantity=60), subscribe(world, b, sku, quantity=40)

    # 첫 번째 주기
    joined = reorder.run_due(world.rt)
    assert [(j["cycle"], j["outcome"]) for j in joined] == [(1, "JOINED"), (1, "JOINED")]
    assert {str(j["pool_id"]) for j in joined} == {str(first_pool["id"])}
    assert reorder.run_due(world.rt) == []  # 같은 주기는 다시 돌지 않는다
    assert reorder.charge_due(world.rt) == []  # 조건이 확정되기 전에는 결제하지 않는다
    negotiate_and_lock(world, first_pool["id"])
    charged = reorder.charge_due(world.rt)
    assert [c["outcome"] for c in charged] == ["PAID", "PAID"]
    assert reorder.charge_due(world.rt) == []
    first_payments = {r["payment_id"] for r in world.rows("SELECT payment_id FROM payments")}

    # 두 번째 주기: 30일 뒤. 모집 중인 공동구매가 없으면 직전 조건으로 새로 연다
    clock.advance(days=30, minutes=1)
    joined = reorder.run_due(world.rt)
    assert [(j["cycle"], j["outcome"]) for j in joined] == [(2, "JOINED"), (2, "JOINED")]
    second_pool = joined[0]["pool_id"]
    assert str(second_pool) != str(first_pool["id"]) and joined[1]["pool_id"] == second_pool
    assert world.row("SELECT status, current_quantity, target_quantity FROM pools WHERE id = %s", (second_pool,)) == {"status": "OPEN", "current_quantity": 100, "target_quantity": 100}
    negotiate_and_lock(world, second_pool, price=23_800)
    charged = reorder.charge_due(world.rt)
    assert [c["outcome"] for c in charged] == ["PAID", "PAID"]
    all_payments = world.rows("SELECT payment_id, path, amount, status FROM payments ORDER BY created_at")
    assert len(all_payments) == 4 and {p["path"] for p in all_payments} == {"BILLING_KEY"} and {p["status"] for p in all_payments} == {"PAID"}
    assert len({p["payment_id"] for p in all_payments} - first_payments) == 2  # 주기마다 결제 번호가 다르다
    assert sorted(p["amount"] for p in all_payments) == [40 * 23_800, 40 * 24_000, 60 * 23_800, 60 * 24_000]
    with world.db.tx() as conn:
        assert ledger.identity(conn)["balanced"] and ledger.identity(conn)["captured"] == 100 * 24_000 + 100 * 23_800
        assert [r["outcome"] for r in reorder.runs(conn, a, sub_a["id"])] == ["JOINED", "JOINED"]
    assert sub_row(world, sub_b)["cycle_no"] == 2
    assert len([c for c in gw(world).calls if c[0] == "charge"]) == 4


def test_skip_pause_resume_cancel(world):
    sku = world.sku()
    buyer = subscriber(world, sku)
    world.pool(sku)
    sub = subscribe(world, buyer, sku)
    with world.db.tx() as conn:
        agent = approvals.actor_for_key(conn, approvals.issue_key(conn, buyer, name="구매 에이전트")["key"])
        assert reorder.change(conn, agent, sub["id"], "skip")["skip_next"] is True  # 건너뛰기는 에이전트도 할 수 있다
    assert [j["outcome"] for j in reorder.run_due(world.rt)] == ["SKIPPED"]
    row = sub_row(world, sub)
    assert row["cycle_no"] == 1 and row["skip_next"] is False and world.row("SELECT count(*) AS n FROM participations")["n"] == 0
    with world.db.tx() as conn:
        assert reorder.change(conn, agent, sub["id"], "pause")["status"] == "PAUSED"
        with pytest.raises(errors.MoaError) as human:
            reorder.change(conn, agent, sub["id"], "resume")  # 다시 시작은 사람만
        assert human.value.code == "human_only"
    clock.advance(days=31)
    assert reorder.run_due(world.rt) == []  # 멈춘 동안에는 돌지 않는다
    with world.db.tx() as conn:
        assert reorder.change(conn, buyer, sub["id"], "resume")["status"] == "ACTIVE"
        with pytest.raises(errors.MoaError):
            reorder.change(conn, buyer, sub["id"], "explode")
        with pytest.raises(errors.MoaError):
            reorder.change(conn, world.buyer("남의 카페"), sub["id"], "cancel")
        assert reorder.change(conn, buyer, sub["id"], "cancel")["status"] == "CANCELLED"
        with pytest.raises(errors.MoaError):
            reorder.change(conn, buyer, sub["id"], "resume")
    assert reorder.run_due(world.rt) == []


def test_revoked_mandate_pauses_the_subscription(world):
    sku = world.sku()
    buyer = subscriber(world, sku)
    world.pool(sku)
    sub = subscribe(world, buyer, sku)
    with world.db.tx() as conn:
        mandates.revoke(conn, buyer, mandates.list_for_org(conn, buyer)[0]["id"])
    assert [j["outcome"] for j in reorder.run_due(world.rt)] == ["NO_MANDATE"]
    row = sub_row(world, sub)
    assert row["status"] == "PAUSED" and row["pause_reason"] == "MANDATE"
    with pytest.raises(errors.MoaError) as no_mandate, world.db.tx() as conn:
        reorder.change(conn, buyer, sub["id"], "resume")
    assert no_mandate.value.code == "no_mandate"


def test_mandate_revoked_after_join_stops_the_charge(world):
    sku = world.sku()
    seller_for(world, sku)
    buyer, other = subscriber(world, sku, "카페 1호점"), subscriber(world, sku, "카페 2호점")
    pool = world.pool(sku)
    subscribe(world, buyer, sku, quantity=60)
    subscribe(world, other, sku, quantity=40)
    reorder.run_due(world.rt)
    with world.db.tx() as conn:
        mandates.revoke(conn, buyer, mandates.list_for_org(conn, buyer)[0]["id"])
    out = negotiate_and_lock(world, pool["id"])
    assert out["participations"]["EXCLUDED"] == 1  # 확정할 때 이미 걸러진다
    assert [c["outcome"] for c in reorder.charge_due(world.rt)] == ["PAID"]
    assert world.row("SELECT count(*) AS n FROM payments WHERE buyer_org_id = %s", (buyer.org_id,))["n"] == 0


def test_over_mandate_cycle_waits_for_the_owner(world):
    sku = world.sku()
    seller_for(world, sku)
    buyer = subscriber(world, sku, max_unit_price=23_500)  # 모집 단계의 최대 단가 24,500원보다 낮다
    pool = world.pool(sku)
    subscribe(world, buyer, sku, quantity=100)
    joined = reorder.run_due(world.rt)
    assert joined[0]["outcome"] == "PENDING_APPROVAL"
    with world.db.tx() as conn:
        request = approvals.list_requests(conn, buyer)[0]
        approvals.decide(conn, buyer, request["id"], approve=True)
    out = negotiate_and_lock(world, pool["id"], price=24_000)
    assert out["participations"]["PENDING_APPROVAL"] == 1  # 확정 단가도 상한을 넘는다: 다시 묻는다
    assert reorder.charge_due(world.rt) == []
    with world.db.tx() as conn:
        request = approvals.list_requests(conn, buyer)[0]
        approvals.decide(conn, buyer, request["id"], approve=True)
    assert [c["outcome"] for c in reorder.charge_due(world.rt)] == ["PAID"]


def test_declined_card_is_retried_up_to_three_times(world):
    sku = world.sku()
    seller_for(world, sku)
    buyer = subscriber(world, sku)
    pool = world.pool(sku)
    subscribe(world, buyer, sku, quantity=100)
    reorder.run_due(world.rt)
    negotiate_and_lock(world, pool["id"])
    for _ in range(3):
        gw(world).fail_next_charge = "CARD_DECLINED"
        assert [c["outcome"] for c in reorder.charge_due(world.rt)] == ["payment_failed"]
    assert reorder.charge_due(world.rt) == []  # 3번 실패하면 더 시도하지 않는다. 주문 때 제외된다
    assert world.row("SELECT attempts, status FROM payments") == {"attempts": 3, "status": "FAILED"}


@pytest.mark.race
def test_concurrent_schedulers_run_a_cycle_once(world):
    sku = world.sku()
    buyers = [subscriber(world, sku, f"카페 {i}호점") for i in range(4)]
    world.pool(sku, target_quantity=100, max_quantity=1000)
    for buyer in buyers:
        subscribe(world, buyer, sku, quantity=10)
    results = run_together([lambda: reorder.run_due(world.rt) for _ in range(6)])
    done = [j for r in results for j in r]
    assert len(done) == 4 and {j["outcome"] for j in done} == {"JOINED"}
    assert world.row("SELECT count(*) AS n, SUM(quantity)::int AS q FROM participations") == {"n": 4, "q": 40}
    assert world.row("SELECT count(*) AS n FROM subscription_runs")["n"] == 4


def test_api_subscriptions(client, world):
    sku = world.sku()
    seller_for(world, sku)
    buyer = subscriber(world, sku)
    pool = world.pool(sku)
    h, op = login(client, world, buyer), login(client, world, world.operator())
    made = client.post("/v1/subscriptions", json={"sku_id": str(sku["id"]), "quantity": 100, "interval_days": 30}, headers=h)
    assert made.status_code == 201
    assert client.post("/v1/subscriptions", json={"sku_id": str(sku["id"]), "quantity": 100.5, "interval_days": 30}, headers=h).status_code == 422
    assert client.post("/v1/reorder/run", headers=h).status_code == 403
    ran = client.post("/v1/reorder/run", headers=op).json()
    assert [j["outcome"] for j in ran["joined"]] == ["JOINED"] and ran["charged"] == []
    negotiate_and_lock(world, pool["id"])
    assert [c["outcome"] for c in client.post("/v1/reorder/run", headers=op).json()["charged"]] == ["PAID"]
    listed = client.get("/v1/subscriptions", headers=h).json()
    assert listed[0]["sku_code"] == "COFFEE-1KG" and listed[0]["cycle_no"] == 1
    assert [r["outcome"] for r in client.get(f"/v1/subscriptions/{listed[0]['id']}/runs", headers=h).json()] == ["JOINED"]
    assert client.post(f"/v1/subscriptions/{listed[0]['id']}/pause", headers=h).json()["status"] == "PAUSED"
