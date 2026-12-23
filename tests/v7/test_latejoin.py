"""v7: 후발 참여와 차익."""

from __future__ import annotations

import pytest

from helpers import locked_pool, login, paid_pool, run_together
from moa import clock, errors
from moa.services import approvals, latejoin, ledger, payments, refunds, settlement

# 공급자의 가격 단계: 50개 24,800원, 100개 24,000원, 150개 23,200원
TIERS = [{"min_quantity": 50, "unit_price": 24_800}, {"min_quantity": 100, "unit_price": 24_000}, {"min_quantity": 150, "unit_price": 23_200}]


def gw(world):
    return world.rt.extras["gateway"]


def late(world, buyer, pool, quantity, **kw):
    with world.db.tx() as conn:
        return latejoin.join(conn, buyer, pool["id"], quantity, **kw)


def newcomer(world, sku, name="늦은 카페", **mandate):
    buyer = world.buyer(name)
    world.mandate(buyer, sku, **{"max_order_amount": 5_000_000, "monthly_limit": 20_000_000, **mandate})
    return buyer


def pool_row(world, pool):
    return world.row("SELECT * FROM pools WHERE id = %s", (pool["id"],))


def pay(world, buyer, part_id):
    prepared = payments.prepare_checkout(world.rt, buyer, part_id)
    gw(world).browser_pay(payment_id=prepared["payment_id"], total_amount=prepared["amount"])
    assert payments.confirm(world.rt, prepared["payment_id"])["status"] == "PAID"
    return prepared


def identity(world, pool):
    with world.db.tx() as conn:
        return ledger.identity(conn, pool["id"])


def test_lock_opens_the_late_join_window(world):
    w = locked_pool(world, tiers=TIERS)
    row = pool_row(world, w["pool"])
    assert row["locked_quantity"] == 100 and row["locked_seller_unit_price"] == 24_000 and row["late_join_until"] > clock.now()
    with world.db.tx() as conn:
        [listed] = latejoin.list_open(conn)
    assert listed["unit_price"] == 24_000 and listed["remaining_quantity"] == 400 and "stock_cap" not in listed


def test_late_joiner_pays_the_same_price_and_spread_goes_to_platform(world):
    w = paid_pool(world, tiers=TIERS)
    buyer = newcomer(world, w["sku"])
    out = late(world, buyer, w["pool"], 50)
    assert out["participation"]["status"] == "CONFIRMED" and out["participation"]["unit_price"] == 24_000 and out["participation"]["amount"] == 1_200_000
    assert "차이는 플랫폼의 수익" in out["notice"]
    row = pool_row(world, w["pool"])
    assert (row["buyer_unit_price"], row["seller_unit_price"], row["current_quantity"]) == (24_000, 23_200, 150)  # 150개 단계로 내려갔다
    # 먼저 결제한 100개의 배분이 다시 맞춰진다: 개당 800원이 공급자 몫에서 차익으로 옮겨 간다
    check = identity(world, w["pool"])
    assert check["platform_spread"] == 100 * 800 and check["platform_fee"] == 84_000 and check["seller_payable"] == 2_400_000 - 84_000 - 80_000 and check["balanced"]
    pay(world, buyer, out["participation"]["id"])
    check = identity(world, w["pool"])
    assert check["captured"] == 3_600_000 and check["platform_spread"] == 150 * 800 and check["balanced"]
    with world.db.tx() as conn:
        report = latejoin.spread_report(conn, world.operator(), w["pool"]["id"])
    assert report["spread_per_unit"] == 800 and report["expected_spread"] == report["ledger_spread"] == 120_000
    assert world.row("SELECT detail FROM audit_log WHERE action = 'pool.reprice'")["detail"] == {"from": 24_000, "to": 23_200, "quantity": 150, "spread_moved": 80_000}


def test_small_late_join_does_not_change_the_supplier_price(world):
    w = paid_pool(world, tiers=TIERS)
    out = late(world, newcomer(world, w["sku"]), w["pool"], 10)
    assert out["participation"]["status"] == "CONFIRMED"
    assert pool_row(world, w["pool"])["seller_unit_price"] == 24_000 and identity(world, w["pool"])["platform_spread"] == 0


def test_supplier_price_never_goes_below_floor_or_above_locked(world):
    w = locked_pool(world, tiers=TIERS, unit_price=21_500)  # 하한가 20,500원, 단계 차이는 800원
    late(world, newcomer(world, w["sku"]), w["pool"], 50)
    assert pool_row(world, w["pool"])["seller_unit_price"] == 20_700
    # 하한가에 걸리는 경우
    w2 = locked_pool(world, tiers=TIERS, unit_price=21_500, sku_code="CATFOOD-2KG")
    with world.db.tx() as conn:
        conn.execute("UPDATE seller_products SET floor_unit_price = 21200 WHERE seller_org_id = %s", (w2["seller"].org_id,))
    late(world, newcomer(world, w2["sku"], "늦은 카페 2"), w2["pool"], 50)
    assert pool_row(world, w2["pool"])["seller_unit_price"] == 21_200
    # 공급 단가가 구매 단가보다 높아지는 일은 DB가 막는다
    import psycopg

    with pytest.raises(psycopg.errors.CheckViolation), world.db.tx() as conn:
        conn.execute("UPDATE pools SET seller_unit_price = buyer_unit_price + 1 WHERE id = %s", (w["pool"]["id"],))


def test_stock_cap_is_enforced(world):
    w = locked_pool(world, tiers=TIERS, stock_cap=130)
    buyer = newcomer(world, w["sku"])
    with pytest.raises(errors.MoaError) as over:
        late(world, buyer, w["pool"], 31)
    assert over.value.code == "over_stock_cap" and over.value.extra["remaining"] == 30
    assert late(world, buyer, w["pool"], 30)["participation"]["status"] == "CONFIRMED"
    with pytest.raises(errors.MoaError) as full:
        late(world, newcomer(world, w["sku"], "더 늦은 카페"), w["pool"], 1)
    assert full.value.extra["remaining"] == 0


@pytest.mark.race
def test_concurrent_late_joins_never_exceed_stock_cap(world):
    w = locked_pool(world, tiers=TIERS, stock_cap=150)  # 남은 수량 50개
    buyers = [newcomer(world, w["sku"], f"늦은 카페 {i}") for i in range(8)]
    results = run_together([lambda b=b: late(world, b, w["pool"], 20) for b in buyers])
    joined = [r for r in results if isinstance(r, dict)]
    refused = [r for r in results if isinstance(r, errors.MoaError)]
    assert len(joined) == 2 and len(refused) == 6 and {r.code for r in refused} == {"over_stock_cap"}
    assert pool_row(world, w["pool"])["current_quantity"] == 140
    total = world.row("SELECT SUM(quantity)::int AS q FROM participations WHERE pool_id = %s AND status = 'CONFIRMED'", (w["pool"]["id"],))["q"]
    assert total == 140


def test_late_join_rules(world):
    w = locked_pool(world, tiers=TIERS)
    sku = w["sku"]
    with pytest.raises(errors.MoaError) as dup:
        late(world, w["buyers"][0], w["pool"], 5)
    assert dup.value.code == "already_joined"
    with pytest.raises(errors.MoaError) as no_mandate:
        late(world, world.buyer("위임장 없는 카페"), w["pool"], 5)
    assert no_mandate.value.code == "no_mandate"
    with pytest.raises(errors.MoaError):
        late(world, newcomer(world, sku, "수량 0"), w["pool"], 0)
    # 위임 범위를 넘으면 승인 대기. 수량은 잡아 두고, 주인이 승인해야 결제 대기로 간다
    tight = newcomer(world, sku, "한도가 낮은 카페", max_unit_price=23_000)
    out = late(world, tight, w["pool"], 10)
    assert out["participation"]["status"] == "PENDING_APPROVAL" and out["decision"]["reasons"] == ["OVER_UNIT_PRICE"]
    assert pool_row(world, w["pool"])["current_quantity"] == 110
    with pytest.raises(errors.MoaError):
        payments.prepare_checkout(world.rt, tight, out["participation"]["id"])
    with world.db.tx() as conn:
        done = approvals.decide(conn, tight, out["approval"]["id"], approve=True)
    assert done["participation"]["status"] == "CONFIRMED"
    # 거부하면 잡아 둔 수량이 풀린다
    other = newcomer(world, sku, "한도가 낮은 카페 2", max_unit_price=23_000)
    out2 = late(world, other, w["pool"], 10)
    with world.db.tx() as conn:
        approvals.decide(conn, other, out2["approval"]["id"], approve=False, note="비쌈")
    assert pool_row(world, w["pool"])["current_quantity"] == 110
    # 창이 닫히면 받지 않는다
    clock.advance(hours=49)
    with pytest.raises(errors.MoaError) as closed:
        late(world, newcomer(world, sku, "너무 늦은 카페"), w["pool"], 5)
    assert closed.value.code == "late_join_closed"


def test_operator_can_close_the_window_and_order_freezes_the_price(world):
    w = paid_pool(world, tiers=TIERS)
    buyer = newcomer(world, w["sku"])
    out = late(world, buyer, w["pool"], 50)
    assert pool_row(world, w["pool"])["seller_unit_price"] == 23_200
    # 늦게 온 참여자가 결제하지 않은 채로 주문 시점이 왔다: 100개만 주문되고, 공급 단가는 100개 기준으로 돌아간다
    with world.db.tx() as conn:
        with pytest.raises(errors.MoaError):
            latejoin.close_window(conn, buyer, w["pool"]["id"])
        latejoin.close_window(conn, world.operator(), w["pool"]["id"])
        placed = settlement.place_order(conn, world.operator(), w["pool"]["id"])
    assert placed["ordered_quantity"] == 100 and placed["excluded"] == 1
    row = pool_row(world, w["pool"])
    assert row["seller_unit_price"] == 24_000
    check = identity(world, w["pool"])
    assert check["platform_spread"] == 0 and check["seller_payable"] == 2_316_000 and check["balanced"]
    assert world.row("SELECT status FROM participations WHERE id = %s", (out["participation"]["id"],))["status"] == "EXCLUDED"
    with pytest.raises(errors.MoaError):
        late(world, newcomer(world, w["sku"], "주문 뒤"), w["pool"], 5)


def test_refund_before_order_moves_the_price_back(world):
    w = paid_pool(world, tiers=TIERS)
    buyer = newcomer(world, w["sku"])
    out = late(world, buyer, w["pool"], 50)
    pay(world, buyer, out["participation"]["id"])
    assert identity(world, w["pool"])["platform_spread"] == 120_000
    refunds.request_refund(world.rt, buyer, out["participation"]["id"], kind="FULL", reason="마음이 바뀜", cancel_key="late-refund")
    row = pool_row(world, w["pool"])
    assert (row["current_quantity"], row["seller_unit_price"]) == (100, 24_000)
    check = identity(world, w["pool"])
    assert check["platform_spread"] == 0 and check["captured"] - check["refunded"] == 2_400_000 and check["balanced"]


def test_spread_survives_refunds_and_settlement(world):
    w = paid_pool(world, tiers=TIERS)
    buyer = newcomer(world, w["sku"])
    out = late(world, buyer, w["pool"], 50)
    pay(world, buyer, out["participation"]["id"])
    with world.db.tx() as conn:
        settlement.place_order(conn, world.operator(), w["pool"]["id"])
        settlement.mark_shipped(conn, w["seller"], w["pool"]["id"], carrier="가상택배", tracking_no="FAKE-1")
    refunds.request_refund(world.rt, world.operator(), w["parts"][0]["id"], kind="QUANTITY", quantity=10, reason="10개 파손", cancel_key="q-refund")
    assert pool_row(world, w["pool"])["seller_unit_price"] == 23_200  # 주문 뒤에는 단가가 바뀌지 않는다
    check = identity(world, w["pool"])
    assert check["platform_spread"] == 140 * 800 and check["balanced"]
    with world.db.tx() as conn:
        for b, p in zip(w["buyers"], w["parts"]):
            settlement.confirm_receipt(conn, b, p["id"])
        settlement.confirm_receipt(conn, buyer, out["participation"]["id"])
        approved = settlement.approve_payout(conn, world.operator(), w["pool"]["id"])
    assert approved["payout"]["amount"] == check["seller_payable"] == 140 * 23_200 - 140 * 24_000 * 350 // 10_000


def test_api_and_agent_late_join(client, world):
    w = locked_pool(world, tiers=TIERS)
    buyer = newcomer(world, w["sku"])
    h, op = login(client, world, buyer), login(client, world, world.operator())
    listed = client.get("/v1/late-joinable", headers=h).json()
    assert len(listed) == 1 and listed[0]["remaining_quantity"] == 400
    key = client.post("/v1/agent-keys", json={"name": "구매 에이전트"}, headers=h).json()["key"]
    agent = {"Authorization": f"Bearer {key}"}
    assert len(client.get("/agent/v1/late-joinable", headers=agent).json()["pools"]) == 1
    joined = client.post(f"/agent/v1/pools/{w['pool']['id']}/late-join", json={"quantity": 50}, headers=agent)
    assert joined.status_code == 201 and joined.json()["participation"]["status"] == "CONFIRMED" and "_repriced" not in joined.json()
    assert client.post(f"/agent/v1/pools/{w['pool']['id']}/late-join", json={"quantity": 1.5}, headers=agent).status_code == 422
    # 에이전트는 참여까지만 한다. 결제창 준비는 사람만 할 수 있다
    part_id = joined.json()["participation"]["id"]
    assert client.post(f"/v1/participations/{part_id}/checkout", headers=agent).status_code == 403
    assert client.post(f"/v1/participations/{part_id}/checkout", headers=h).status_code == 200
    assert client.get(f"/v1/pools/{w['pool']['id']}/spread", headers=h).status_code == 403
    assert client.get(f"/v1/pools/{w['pool']['id']}/spread", headers=op).json()["spread_per_unit"] == 800
    calls = [c["tool"] for c in client.get("/v1/agent-calls", headers=h).json()]
    assert "late_join_pool" in calls
    assert client.post(f"/v1/pools/{w['pool']['id']}/late-join-window", json={}, headers=op).status_code == 200
    assert client.get("/v1/late-joinable", headers=h).json() == []


def test_mcp_has_late_join_tools_but_no_payment_or_approval_tool(world):
    import asyncio

    from mcp import Client

    from moa.mcp.server import build_server

    w = locked_pool(world, tiers=TIERS)
    buyer = newcomer(world, w["sku"])
    with world.db.tx() as conn:
        key = approvals.issue_key(conn, buyer, name="구매 에이전트")["key"]

    async def scenario():
        async with Client(build_server(world.rt, key)) as session:
            names = sorted(t.name for t in (await session.list_tools()).tools)
            result = await session.call_tool("late_join_pool", {"pool_id": str(w["pool"]["id"]), "quantity": 50})
            return names, result.content[0].text

    names, text = asyncio.run(scenario())
    assert "late_join_pool" in names and "search_late_joinable" in names
    assert not [n for n in names if any(word in n for word in ("approve", "pay", "charge", "refund", "mandate_sign"))]
    assert '"status": "CONFIRMED"' in text and "플랫폼의 수익" in text
