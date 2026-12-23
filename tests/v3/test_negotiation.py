"""v3: 구조화 협상. 라운드, 종료 조건, 모델 실패, 추가만 가능한 기록, 조건 확정."""

from __future__ import annotations

from datetime import timedelta

import psycopg
import pytest

from moa import clock, errors
from moa.agents import orchestrator, seller_agent
from moa.agents.llm import FakeLLM, LLMError
from moa.domain.offer import Candidate, Offer, basic_verdict, pick_best
from moa.services import approvals, mandates, negotiation

TIERS = [{"min_quantity": 50, "unit_price": 24_800}, {"min_quantity": 100, "unit_price": 24_000}]


def product(world, seller, sku, **over):
    args = dict(sku_id=sku["id"], list_unit_price=26_000, tiers=TIERS, floor_unit_price=22_500, stock_cap=500, lead_time_days=5, concession_step=400)
    args.update(over)
    with world.db.tx() as conn:
        return negotiation.register_product(conn, seller, **args)


def gathered(world, quantities=(60, 40), **pool_over):
    """수량이 모인 풀과 참여자들."""
    sku = world.sku()
    pool = world.pool(sku, **pool_over)
    buyers = []
    for i, q in enumerate(quantities):
        buyer = world.buyer(f"카페 {i + 1}호점")
        world.mandate(buyer, sku, max_order_amount=3_000_000, monthly_limit=6_000_000)
        world.join(buyer, pool, q)
        buyers.append(buyer)
    return sku, pool, buyers


def open_and_run(world, pool, **kw):
    with world.db.tx() as conn:
        negotiation.open_negotiation(conn, world.operator(), pool["id"])
    return negotiation.run(world.rt, world.operator(), pool["id"], **kw)


def lock(world, pool, **kw):
    with world.db.tx() as conn:
        return negotiation.lock(conn, world.operator(), pool["id"], **kw)


# ---------- 순수 규칙 ----------


@pytest.mark.parametrize(
    "change, reasons",
    [
        ({}, ()),
        ({"unit_price": 0}, ("INVALID_NUMERIC_BOUNDS",)),
        ({"unit_price": -1}, ("INVALID_NUMERIC_BOUNDS",)),
        ({"unit_price": 24000.5}, ("INVALID_NUMERIC_BOUNDS",)),
        ({"unit_price": True}, ("INVALID_NUMERIC_BOUNDS",)),
        ({"min_moq": 0}, ("INVALID_NUMERIC_BOUNDS",)),
        ({"lead_time_days": -1}, ("INVALID_NUMERIC_BOUNDS",)),
        ({"shipping_fee_total": -1}, ("INVALID_NUMERIC_BOUNDS",)),
        ({"round_number": 4}, ("MAX_NEGOTIATION_ROUND_EXCEEDED",)),
        ({"round_number": 0}, ("MAX_NEGOTIATION_ROUND_EXCEEDED",)),
    ],
)
def test_basic_verdict(change, reasons):
    base = dict(round_number=1, sender_type="SELLER_AGENT", unit_price=24_000, min_moq=50, lead_time_days=5)
    verdict = basic_verdict(Offer(**{**base, **change}))
    assert verdict.reason_codes == reasons
    assert verdict.passed is (not reasons)


def cand(name, price, **over):
    args = dict(offer_id=name, seq=1, unit_price=price, shipping_fee_total=0, min_moq=50, lead_time_days=5, is_substitute=False, stock_cap=500)
    args.update(over)
    return Candidate(**args)


def test_pick_best_prefers_landed_price_then_lead_time_then_arrival():
    best, skipped = pick_best([cand("a", 24_000, shipping_fee_total=100_000), cand("b", 24_500)], quantity=100, max_lead_time_days=14)
    assert best.offer_id == "b" and skipped == {}  # a는 배송비를 얹으면 25,000원
    best, _ = pick_best([cand("a", 24_000, lead_time_days=7), cand("b", 24_000, lead_time_days=3)], quantity=100, max_lead_time_days=14)
    assert best.offer_id == "b"
    best, _ = pick_best([cand("a", 24_000, seq=9), cand("b", 24_000, seq=2)], quantity=100, max_lead_time_days=14)
    assert best.offer_id == "b"


def test_pick_best_skips_with_reasons():
    best, skipped = pick_best(
        [cand("sub", 20_000, is_substitute=True), cand("moq", 21_000, min_moq=300), cand("stock", 21_500, stock_cap=80), cand("slow", 22_000, lead_time_days=30)],
        quantity=100,
        max_lead_time_days=14,
    )
    assert best is None
    assert skipped == {"sub": "SUBSTITUTE_NEEDS_HUMAN", "moq": "BELOW_MOQ", "stock": "OVER_STOCK_CAP", "slow": "LEAD_TIME_TOO_LONG"}


CTX = {"round_number": 2, "max_rounds": 3, "reference_unit_price": 26_000, "quantity": 100, "last_seller_price": 24_000, "last_target_price": 22_880}


@pytest.mark.parametrize(
    "answer, problem",
    [
        ({"target_unit_price": 23_400, "rationale_code": "VOLUME"}, None),
        ({"target_unit_price": 24_000, "rationale_code": "VOLUME"}, "TARGET_NOT_BELOW_SELLER_PRICE"),
        ({"target_unit_price": 12_999, "rationale_code": "VOLUME"}, "TARGET_BELOW_HALF_OF_REFERENCE"),
        ({"target_unit_price": "23400", "rationale_code": "VOLUME"}, "TARGET_NOT_POSITIVE_INTEGER"),
        ({"target_unit_price": 23_400, "rationale_code": "BECAUSE"}, "UNKNOWN_RATIONALE_CODE"),
        ({"target_unit_price": 23_400, "rationale_code": "VOLUME", "auto_approve": True}, "UNEXPECTED_KEYS"),
        ("23400", "NOT_AN_OBJECT"),
    ],
)
def test_validate_counter(answer, problem):
    problems = orchestrator.validate_counter(answer, CTX)
    assert problems == ([problem] if problem else [])


def test_counter_falls_back_to_rule_when_model_fails_or_is_out_of_range():
    rule = orchestrator.rule_counter(CTX)
    counter, origin = orchestrator.propose_counter(FakeLLM(script=[LLMError("시간 초과")]), CTX)
    assert counter == rule and origin["source"] == "rule"
    counter, origin = orchestrator.propose_counter(FakeLLM(script=[{"target_unit_price": 1, "rationale_code": "VOLUME"}]), CTX)
    assert counter == rule and origin["problems"] == ["TARGET_BELOW_HALF_OF_REFERENCE"]
    counter, origin = orchestrator.propose_counter(FakeLLM(script=[{"target_unit_price": 23_000, "rationale_code": "COMPETING_QUOTE"}]), CTX)
    assert counter["target_unit_price"] == 23_000 and origin["source"] == "model"


def test_rule_reply_never_goes_below_floor_and_concedes_by_step():
    ctx = dict(list_unit_price=26_000, tiers=TIERS, floor_unit_price=23_800, concession_step=400, quantity=100, round_number=1, target_unit_price=22_880, last_own_price=None)
    first = seller_agent.rule_reply(ctx)
    assert first == {"unit_price": 24_000, "accepts": False, "decline": False}
    second = seller_agent.rule_reply({**ctx, "round_number": 2, "target_unit_price": 23_440, "last_own_price": 24_000})
    assert second["unit_price"] == 23_800  # 400원을 내리면 23,600원이지만 하한가에서 멈춘다
    third = seller_agent.rule_reply({**ctx, "round_number": 3, "target_unit_price": 23_900, "last_own_price": 23_800})
    assert third == {"unit_price": 23_900, "accepts": True, "decline": False} or third["unit_price"] >= 23_800


# ---------- 공급자 상품 ----------


def test_register_product_rules(world):
    sku, seller = world.sku(), world.seller()
    row = product(world, seller, sku)
    assert row["floor_unit_price"] == 22_500 and row["reply_mode"] == "RULE"
    with pytest.raises(errors.MoaError) as dup:
        product(world, seller, sku)
    assert dup.value.code == "product_exists"
    other = world.seller("가상 원두상사")
    with pytest.raises(errors.MoaError):
        product(world, other, sku, floor_unit_price=24_500)  # 하한가가 가장 낮은 단가보다 높다
    with pytest.raises(errors.MoaError):
        product(world, other, sku, min_moq=600)
    with pytest.raises(errors.MoaError):
        product(world, world.buyer(), sku)  # 구매자는 공급 상품을 등록할 수 없다


# ---------- 협상 ----------


def test_open_requires_demand_and_sellers(world):
    sku = world.sku()
    pool = world.pool(sku)
    buyer = world.buyer()
    world.mandate(buyer, sku, max_order_amount=3_000_000, monthly_limit=6_000_000)
    world.join(buyer, pool, 60)
    with pytest.raises(errors.MoaError) as few, world.db.tx() as conn:
        negotiation.open_negotiation(conn, world.operator(), pool["id"])
    assert few.value.code == "not_enough_demand"
    with pytest.raises(errors.MoaError) as none, world.db.tx() as conn:
        negotiation.open_negotiation(conn, world.operator(), pool["id"], force=True)
    assert none.value.code == "no_sellers"
    product(world, world.seller(), sku)
    with pytest.raises(errors.MoaError), world.db.tx() as conn:
        negotiation.open_negotiation(conn, buyer, pool["id"], force=True)  # 운영자만
    with world.db.tx() as conn:
        out = negotiation.open_negotiation(conn, world.operator(), pool["id"], force=True)
    assert len(out["rfqs"]) == 1 and out["rfqs"][0]["requested_quantity"] == 60
    assert world.row("SELECT status FROM pools WHERE id = %s", (pool["id"],))["status"] == "NEGOTIATING"
    # 협상이 시작되면 새 참여를 받지 않는다
    late = world.buyer("늦은 카페")
    world.mandate(late, sku)
    with pytest.raises(errors.MoaError) as closed:
        world.join(late, pool, 10)
    assert closed.value.code == "pool_closed"


def test_rounds_stop_at_three_and_every_offer_is_recorded(world):
    sku, pool, _ = gathered(world)
    product(world, world.seller(), sku, floor_unit_price=23_900, concession_step=50)
    result = open_and_run(world, pool)
    offers = result["offers"]
    assert [(o["round_number"], o["sender_type"]) for o in offers] == [
        (1, "ORCHESTRATOR"), (1, "SELLER_AGENT"), (2, "ORCHESTRATOR"), (2, "SELLER_AGENT"), (3, "ORCHESTRATOR"), (3, "SELLER_AGENT"),
    ]
    seller_prices = [o["unit_price"] for o in offers if o["sender_type"] == "SELLER_AGENT"]
    assert seller_prices == [24_000, 23_950, 23_900]
    assert all(o["verdict_status"] == "PASSED" for o in offers if o["sender_type"] == "SELLER_AGENT")
    assert all(o["verdict_status"] is None for o in offers if o["sender_type"] == "ORCHESTRATOR")
    assert result["rfqs"][0]["status"] == "CLOSED"
    # 다시 돌려도 4번째 라운드는 생기지 않는다
    again = negotiation.run(world.rt, world.operator(), pool["id"])
    assert len(again["offers"]) == 6


def test_stops_early_when_seller_accepts(world):
    sku, pool, _ = gathered(world)
    product(world, world.seller(), sku, floor_unit_price=22_000, concession_step=2_000)
    result = open_and_run(world, pool)
    assert result["rfqs"][0]["status"] == "ACCEPTED"
    last = result["offers"][-1]
    assert last["accepts"] is True and last["round_number"] == 2


def test_offers_and_verdicts_are_append_only(world):
    sku, pool, _ = gathered(world)
    product(world, world.seller(), sku)
    open_and_run(world, pool)
    for sql in (
        "UPDATE negotiation_offers SET unit_price = 1",
        "DELETE FROM negotiation_offers",
        "UPDATE offer_verdicts SET status = 'PASSED'",
        "DELETE FROM offer_verdicts",
    ):
        with pytest.raises(psycopg.errors.RestrictViolation), world.db.tx() as conn:
            conn.execute(sql)


def test_model_failure_does_not_stop_negotiation(world):
    sku, pool, _ = gathered(world)
    product(world, world.seller(), sku, reply_mode="MODEL")
    world.rt.llm = FakeLLM(script=[LLMError("모델 응답 없음"), LLMError("모델 응답 없음")])
    result = open_and_run(world, pool)
    assert result["offers"][0]["unit_price"] == 22_880  # 규칙으로 만든 첫 목표 단가: 26,000원의 88%
    assert result["offers"][1]["rationale"] == "rule"
    audit = world.row("SELECT detail FROM audit_log WHERE action = 'offer.counter' ORDER BY id LIMIT 1")["detail"]
    assert audit["source"] == "rule" and audit["problems"][0].startswith("MODEL_ERROR")


def test_seller_agent_crash_closes_only_that_rfq(world):
    sku, pool, _ = gathered(world)
    good, bad = world.seller("가상 로스터리"), world.seller("가상 원두상사")
    product(world, good, sku)
    product(world, bad, sku)

    def reply(mode, ctx, rfq):
        if str(rfq["seller_org_id"]) == bad.org_id:
            raise TimeoutError("응답 없음")
        return seller_agent.reply(world.rt.llm, mode, ctx)

    result = open_and_run(world, pool, seller_reply=reply)
    by_seller = {str(r["seller_org_id"]): r["status"] for r in result["rfqs"]}
    assert by_seller[bad.org_id] == "EXPIRED" and by_seller[good.org_id] in ("CLOSED", "ACCEPTED")
    out = lock(world, pool)
    assert out["terms"]["seller_org_id"] == good.org_id


def test_invalid_offer_is_recorded_blocked_and_never_locked(world):
    sku, pool, _ = gathered(world)
    product(world, world.seller(), sku)

    def reply(mode, ctx, rfq):
        return {"unit_price": -5, "accepts": True, "decline": False}

    result = open_and_run(world, pool, seller_reply=reply)
    blocked = [o for o in result["offers"] if o["sender_type"] == "SELLER_AGENT"]
    assert len(blocked) == 3 and all(o["verdict_status"] == "BLOCKED" and o["reason_codes"] == ["INVALID_NUMERIC_BOUNDS"] for o in blocked)
    with pytest.raises(errors.MoaError) as none:
        lock(world, pool)
    assert none.value.code == "no_eligible_offer"
    assert world.row("SELECT status FROM pools WHERE id = %s", (pool["id"],))["status"] == "NEGOTIATING"


def test_manual_seller_answers_by_hand(world):
    sku, pool, _ = gathered(world)
    seller = world.seller()
    product(world, seller, sku, reply_mode="MANUAL")
    result = open_and_run(world, pool)
    assert [o["sender_type"] for o in result["offers"]] == ["ORCHESTRATOR"]
    rfq_id = result["rfqs"][0]["id"]
    other = world.seller("가상 원두상사")
    with pytest.raises(errors.MoaError), world.db.tx() as conn:
        negotiation.submit_seller_offer(conn, other, rfq_id, unit_price=23_000, lead_time_days=4)  # 남의 견적 요청
    with world.db.tx() as conn:
        out = negotiation.submit_seller_offer(conn, seller, rfq_id, unit_price=23_900, lead_time_days=4, accepts=True, terms={"return_policy": "7일 안에 미개봉 반품"})
    assert out["rfq_status"] == "ACCEPTED" and out["verdict"]["status"] == "PASSED"
    with pytest.raises(errors.MoaError) as closed, world.db.tx() as conn:
        negotiation.submit_seller_offer(conn, seller, rfq_id, unit_price=23_000, lead_time_days=4)
    assert closed.value.code == "rfq_closed"
    assert lock(world, pool)["pool"]["buyer_unit_price"] == 23_900


def test_declined_rfq_is_not_a_candidate(world):
    sku, pool, _ = gathered(world)
    seller = world.seller()
    product(world, seller, sku, reply_mode="MANUAL")
    result = open_and_run(world, pool)
    with world.db.tx() as conn:
        out = negotiation.submit_seller_offer(conn, seller, result["rfqs"][0]["id"], unit_price=23_900, lead_time_days=4, decline=True)
    assert out["rfq_status"] == "DECLINED"
    with pytest.raises(errors.MoaError) as none:
        lock(world, pool)
    assert none.value.code == "no_eligible_offer"


# ---------- 조건 확정 ----------


def test_lock_picks_cheapest_landed_price_and_confirms(world):
    sku, pool, buyers = gathered(world)
    cheap, pricey = world.seller("가상 로스터리"), world.seller("가상 원두상사")
    product(world, cheap, sku, floor_unit_price=23_000, shipping_fee_total=20_000)
    product(world, pricey, sku, floor_unit_price=23_800)
    open_and_run(world, pool)
    out = lock(world, pool)
    locked = out["pool"]
    assert out["terms"]["seller_org_id"] == cheap.org_id
    offer = world.row("SELECT * FROM negotiation_offers WHERE id = %s", (locked["locked_offer_id"],))
    assert locked["buyer_unit_price"] == offer["unit_price"] + 200  # 배송비 20,000원을 100개로 나눠 얹는다
    assert locked["status"] == "LOCKED" and locked["offer_version"] == offer["seq"]
    assert out["participations"]["CONFIRMED"] == 2
    parts = world.rows("SELECT status, committed_unit_price FROM participations WHERE pool_id = %s", (pool["id"],))
    assert all(p["status"] == "CONFIRMED" and p["committed_unit_price"] == locked["buyer_unit_price"] for p in parts)
    with pytest.raises(errors.MoaError) as twice:
        lock(world, pool)
    assert twice.value.code == "bad_status"
    logged = world.row("SELECT detail FROM audit_log WHERE action = 'pool.lock'")["detail"]
    assert logged["fingerprint"] == locked["locked_terms_fingerprint"]


def test_lock_below_moq_keeps_pool_open_for_decision(world):
    sku, pool, _ = gathered(world, quantities=(50, 35))
    product(world, world.seller(), sku, min_moq=100)
    open_and_run(world, pool)
    with pytest.raises(errors.MoaError) as below:
        lock(world, pool)
    assert below.value.code == "below_moq"
    assert world.row("SELECT status FROM pools WHERE id = %s", (pool["id"],))["status"] == "NEGOTIATING"


def test_substitute_is_never_picked_automatically(world):
    sku, pool, _ = gathered(world)
    seller = world.seller()
    product(world, seller, sku, reply_mode="MANUAL")
    result = open_and_run(world, pool)
    other_sku = world.sku("CATFOOD-2KG")
    with world.db.tx() as conn:
        out = negotiation.submit_seller_offer(conn, seller, result["rfqs"][0]["id"], unit_price=20_000, lead_time_days=4, accepts=True, is_substitute=True, substitute_sku_id=other_sku["id"])
    with pytest.raises(errors.MoaError) as none:
        lock(world, pool)
    assert none.value.code == "no_eligible_offer" and list(none.value.extra["skipped"].values()) == ["SUBSTITUTE_NEEDS_HUMAN"]
    # 운영자가 직접 골라도 위임장이 대체품을 허용하지 않으면 주인의 승인이 필요하다
    locked = lock(world, pool, offer_id=out["offer"]["id"])
    assert locked["participations"] == {"CONFIRMED": 0, "PENDING_APPROVAL": 2, "EXCLUDED": 0, "WITHDRAWN": 0}


def test_lock_rechecks_mandates(world):
    sku = world.sku()
    pool = world.pool(sku)
    within, over, revoked, pending = world.buyer("카페 1호점"), world.buyer("카페 2호점"), world.buyer("카페 3호점"), world.buyer("카페 4호점")
    world.mandate(within, sku, max_order_amount=3_000_000, monthly_limit=6_000_000)
    world.mandate(over, sku, max_order_amount=3_000_000, monthly_limit=6_000_000)
    gone = world.mandate(revoked, sku, max_order_amount=3_000_000, monthly_limit=6_000_000)
    world.mandate(pending, sku, max_unit_price=20_000, max_order_amount=3_000_000, monthly_limit=6_000_000)
    world.join(within, pool, 40)
    world.join(over, pool, 40)
    world.join(revoked, pool, 20)
    with world.db.tx() as conn:
        asked = approvals.join_or_ask(conn, pending, pool["id"], 10, via="USER")
    assert asked["participation"]["status"] == "PENDING_APPROVAL"
    # 참여한 뒤에 조건이 바뀐다: 한 곳은 한도를 낮춰 다시 서명하고, 한 곳은 위임을 끊는다
    world.mandate(over, sku, max_unit_price=23_000, max_order_amount=3_000_000, monthly_limit=6_000_000, replace=True)
    with world.db.tx() as conn:
        mandates.revoke(conn, revoked, gone["id"])
    product(world, world.seller(), sku, floor_unit_price=23_900)
    open_and_run(world, pool)
    out = lock(world, pool)
    assert out["participations"] == {"CONFIRMED": 1, "PENDING_APPROVAL": 1, "EXCLUDED": 1, "WITHDRAWN": 1}
    assert out["pool"]["current_quantity"] == 80  # 끊긴 20개가 빠진다
    request = world.row("SELECT * FROM approval_requests WHERE status = 'PENDING'")
    assert request["stage"] == "LOCK" and request["reasons"] == ["OVER_UNIT_PRICE"]
    assert world.row("SELECT status FROM approval_requests WHERE stage = 'JOIN'")["status"] == "EXPIRED"

    # 확정 단계의 승인: 주인이 승인하면 결제 대기로 간다
    with world.db.tx() as conn:
        done = approvals.decide(conn, over, request["id"], approve=True)
    assert done["participation"]["status"] == "CONFIRMED" and done["participation"]["committed_unit_price"] == out["pool"]["buyer_unit_price"]


def test_lock_stage_rejection_removes_quantity(world):
    sku = world.sku()
    pool = world.pool(sku)
    a, b = world.buyer("카페 1호점"), world.buyer("카페 2호점")
    world.mandate(a, sku, max_order_amount=3_000_000, monthly_limit=6_000_000)
    world.mandate(b, sku, max_order_amount=3_000_000, monthly_limit=6_000_000, auto_approve=False)
    world.join(a, pool, 60)
    with world.db.tx() as conn:
        approvals.join_or_ask(conn, b, pool["id"], 40, via="USER")
        request = approvals.list_requests(conn, b)[0]
        approvals.decide(conn, b, request["id"], approve=True)
    product(world, world.seller(), sku)
    open_and_run(world, pool)
    out = lock(world, pool)
    assert out["participations"]["PENDING_APPROVAL"] == 1  # 자동 승인을 꺼 둔 조직은 확정 때도 묻는다
    with world.db.tx() as conn:
        request = approvals.list_requests(conn, b)[0]
        approvals.decide(conn, b, request["id"], approve=False, note="이번에는 건너뜀")
    assert world.row("SELECT current_quantity FROM pools WHERE id = %s", (pool["id"],))["current_quantity"] == 60
    assert world.row("SELECT status FROM participations WHERE buyer_org_id = %s", (b.org_id,))["status"] == "EXCLUDED"


def test_lock_approval_expires_and_agent_cannot_approve(world):
    sku, pool, buyers = gathered(world)
    world.mandate(buyers[1], sku, max_unit_price=23_000, max_order_amount=3_000_000, monthly_limit=6_000_000, replace=True)
    product(world, world.seller(), sku, floor_unit_price=23_900)
    open_and_run(world, pool)
    lock(world, pool)
    with world.db.tx() as conn:
        key = approvals.issue_key(conn, buyers[1], name="구매 에이전트")
        agent = approvals.actor_for_key(conn, key["key"])
        request = approvals.list_requests(conn, buyers[1])[0]
    with pytest.raises(errors.MoaError), world.db.tx() as conn:
        approvals.decide(conn, agent, request["id"], approve=True)
    clock.advance(hours=25)
    with world.db.tx() as conn:
        assert approvals.expire_due(conn) == 1
    assert world.row("SELECT status FROM participations WHERE buyer_org_id = %s", (buyers[1].org_id,))["status"] == "EXCLUDED"
    assert world.row("SELECT current_quantity FROM pools WHERE id = %s", (pool["id"],))["current_quantity"] == 60


# ---------- API ----------


def test_api_flow(client, world):
    sku, pool, _ = gathered(world)
    seller = world.seller()

    def token(actor):
        return client.post("/v1/login", json={"email": world.email_of(actor), "password": "FAKE-password-for-lab"}).json()["token"]

    seller_h = {"Authorization": f"Bearer {token(seller)}"}
    op_h = {"Authorization": f"Bearer {token(world.operator())}"}
    body = dict(sku_id=str(sku["id"]), list_unit_price=26_000, tiers=TIERS, floor_unit_price=23_000, stock_cap=500, lead_time_days=5)
    assert client.post("/v1/seller/products", json=body, headers=seller_h).status_code == 201
    assert client.post("/v1/seller/products", json={**body, "floor_unit_price": 23000.5}, headers=seller_h).status_code == 422
    assert client.post(f"/v1/pools/{pool['id']}/negotiation/open", json={}, headers=seller_h).status_code == 403
    assert client.post(f"/v1/pools/{pool['id']}/negotiation/open", json={}, headers=op_h).status_code == 200
    ran = client.post(f"/v1/pools/{pool['id']}/negotiation/run", headers=op_h)
    assert ran.status_code == 200 and len(ran.json()["offers"]) >= 2
    assert client.get(f"/v1/pools/{pool['id']}/negotiation", headers=seller_h).status_code == 403
    mine = client.get("/v1/seller/rfqs", headers=seller_h).json()
    assert len(mine) == 1 and len(mine[0]["offers"]) >= 2
    locked = client.post(f"/v1/pools/{pool['id']}/lock", json={}, headers=op_h)
    assert locked.status_code == 200 and locked.json()["pool"]["status"] == "LOCKED"
    assert client.post(f"/v1/pools/{pool['id']}/lock", json={}, headers=op_h).status_code == 409
