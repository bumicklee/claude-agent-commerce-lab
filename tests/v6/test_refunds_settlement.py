"""v6: 환불, 분쟁과 정산 보류, 주문과 출고, 정산 승인과 지급 기록."""

from __future__ import annotations

import pytest

from helpers import locked_pool, login, paid_pool, run_together, shipped_pool
from moa import clock, errors
from moa.services import approvals, ledger, payments, refunds, safety, settlement

PRICE = 24_000


def gw(world):
    return world.rt.extras["gateway"]


def refund(world, part, actor=None, key="refund-0001", **kw):
    kw.setdefault("kind", "FULL")
    kw.setdefault("reason", "구매자 요청")
    return refunds.request_refund(world.rt, actor or world.operator(), part["id"], cancel_key=key, **kw)


def identity(world, pool=None):
    with world.db.tx() as conn:
        return ledger.identity(conn, pool["id"] if pool else None)


def sums(world, part):
    with world.db.tx() as conn:
        return ledger.sums(conn, participation_id=part["id"])


def item(world, part):
    return world.row("SELECT * FROM settlement_items WHERE participation_id = %s", (part["id"],))


def status_of(world, part):
    return world.row("SELECT status, quantity FROM participations WHERE id = %s", (part["id"],))


# ---------- 환불 ----------


def test_full_refund_before_order(world):
    w = paid_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    out = refund(world, part, actor=buyer)  # 주문 전에는 구매자가 스스로 전액 취소할 수 있다
    assert out["refund"]["status"] == "SUCCEEDED" and out["refund"]["amount"] == 60 * PRICE
    assert status_of(world, part)["status"] == "REFUNDED"
    pay = world.row("SELECT status, cancelled_amount FROM payments WHERE participation_id = %s", (part["id"],))
    assert (pay["status"], pay["cancelled_amount"]) == ("CANCELLED", 1_440_000)
    assert sums(world, part) == {"BUYER_CAPTURE": 1_440_000, "BUYER_REFUND": 1_440_000, "SELLER_PAYOUT": 0, "SELLER_PAYABLE": 0, "PLATFORM_FEE": 0, "PLATFORM_SPREAD": 0}
    assert identity(world, w["pool"])["balanced"] and item(world, part)["status"] == "VOID"
    assert world.row("SELECT current_quantity FROM pools WHERE id = %s", (w["pool"]["id"],))["current_quantity"] == 40
    assert payments.lookup(world.rt, w["payment_ids"][0]).cancelled == 1_440_000  # 결제사에서도 취소됐다


def test_refund_is_idempotent_by_cancel_key(world):
    w = paid_pool(world)
    part = w["parts"][0]
    first = refund(world, part, kind="AMOUNT", amount=10_000, key="refund-same")
    again = refund(world, part, kind="AMOUNT", amount=10_000, key="refund-same")
    assert again["replayed"] is True and again["refund"]["id"] == first["refund"]["id"]
    assert len([c for c in gw(world).calls if c[0] == "cancel"]) == 1
    with pytest.raises(errors.MoaError) as reused:
        refund(world, part, kind="AMOUNT", amount=20_000, key="refund-same")
    assert reused.value.code == "cancel_key_reused"
    assert world.row("SELECT cancelled_amount FROM payments WHERE participation_id = %s", (part["id"],))["cancelled_amount"] == 10_000


def test_quantity_refund_recomputes_allocation(world):
    w = paid_pool(world)
    part = w["parts"][0]
    out = refund(world, part, kind="QUANTITY", quantity=10, reason="10개 파손")
    assert out["refund"]["amount"] == 10 * PRICE
    assert status_of(world, part) == {"status": "PAID", "quantity": 50}
    assert sums(world, part) == {"BUYER_CAPTURE": 1_440_000, "BUYER_REFUND": 240_000, "SELLER_PAYOUT": 0, "SELLER_PAYABLE": 1_158_000, "PLATFORM_FEE": 42_000, "PLATFORM_SPREAD": 0}
    assert identity(world, w["pool"])["balanced"]
    with pytest.raises(errors.MoaError):
        refund(world, part, kind="QUANTITY", quantity=50, key="refund-0002")  # 전부는 FULL로
    with pytest.raises(errors.MoaError):
        refund(world, part, kind="QUANTITY", quantity=0, key="refund-0003")


def test_amount_refund_comes_out_of_the_seller_share(world):
    w = paid_pool(world)
    part = w["parts"][0]
    refund(world, part, kind="AMOUNT", amount=50_000, reason="포장 불량 보상")
    assert sums(world, part)["SELLER_PAYABLE"] == 1_389_600 - 50_000 and sums(world, part)["PLATFORM_FEE"] == 50_400
    assert identity(world, w["pool"])["balanced"]
    # 금액 환불 뒤의 수량 환불도 맞아떨어진다
    refund(world, part, kind="QUANTITY", quantity=20, key="refund-0002")
    s = sums(world, part)
    assert s["BUYER_REFUND"] == 50_000 + 480_000 and s["SELLER_PAYABLE"] + s["PLATFORM_FEE"] + s["PLATFORM_SPREAD"] == 1_440_000 - 530_000
    assert identity(world, w["pool"])["balanced"]
    # 남은 전부를 돌려주면 0으로 끝난다
    last = refund(world, part, key="refund-0003")
    assert last["refund"]["amount"] == 1_440_000 - 530_000 and sums(world, part)["SELLER_PAYABLE"] == 0 and identity(world, w["pool"])["difference"] == 0


def test_over_refund_is_blocked(world):
    w = paid_pool(world)
    part = w["parts"][0]
    with pytest.raises(errors.MoaError) as over:
        refund(world, part, kind="AMOUNT", amount=1_440_001)
    assert over.value.code == "over_refund" and over.value.extra["refundable"] == 1_440_000
    refund(world, part, kind="AMOUNT", amount=1_000_000, key="refund-0002")
    with pytest.raises(errors.MoaError) as second:
        refund(world, part, kind="AMOUNT", amount=440_001, key="refund-0003")
    assert second.value.code == "over_refund"
    assert len([c for c in gw(world).calls if c[0] == "cancel"]) == 1
    # DB도 막는다: 결제액보다 큰 취소 금액은 저장되지 않는다
    import psycopg

    with pytest.raises(psycopg.errors.CheckViolation), world.db.tx() as conn:
        conn.execute("UPDATE payments SET cancelled_amount = amount + 1 WHERE participation_id = %s", (part["id"],))


@pytest.mark.race
def test_concurrent_refunds_cannot_exceed_the_payment(world):
    w = paid_pool(world)
    part = w["parts"][0]
    jobs = [lambda i=i: refund(world, part, kind="AMOUNT", amount=400_000, key=f"refund-race-{i}") for i in range(8)]
    results = run_together(jobs)
    done = [r for r in results if isinstance(r, dict)]
    refused = [r for r in results if isinstance(r, errors.MoaError)]
    assert len(done) + len(refused) == 8 and 1 <= len(done) <= 3
    assert {r.code for r in refused} <= {"refund_in_progress", "over_refund"}
    pay = world.row("SELECT amount, cancelled_amount FROM payments WHERE participation_id = %s", (part["id"],))
    assert pay["cancelled_amount"] == 400_000 * len(done) <= pay["amount"]
    assert payments.lookup(world.rt, w["payment_ids"][0]).cancelled == pay["cancelled_amount"]
    assert sums(world, part)["BUYER_REFUND"] == pay["cancelled_amount"] and identity(world, w["pool"])["balanced"]


@pytest.mark.race
def test_same_cancel_key_at_the_same_time_refunds_once(world):
    w = paid_pool(world)
    part = w["parts"][0]
    results = run_together([lambda: refund(world, part, kind="AMOUNT", amount=100_000, key="refund-dup") for _ in range(6)])
    assert all(isinstance(r, dict) or r.code == "refund_in_progress" for r in results)
    assert len([c for c in gw(world).calls if c[0] == "cancel"]) == 1
    assert world.row("SELECT cancelled_amount FROM payments WHERE participation_id = %s", (part["id"],))["cancelled_amount"] == 100_000


def test_refund_rejected_by_provider_changes_nothing(world):
    w = paid_pool(world)
    part = w["parts"][0]
    gw(world).fail_next_cancel = "CANCEL_REFUSED"
    with pytest.raises(errors.MoaError) as failed:
        refund(world, part)
    assert failed.value.code == "refund_failed"
    assert world.row("SELECT status FROM refunds")["status"] == "FAILED" and status_of(world, part)["status"] == "PAID"
    assert sums(world, part)["BUYER_REFUND"] == 0
    assert refund(world, part, key="refund-0002")["refund"]["status"] == "SUCCEEDED"  # 새 키로 다시 할 수 있다


def test_refund_timeout_is_resolved_by_lookup(world):
    w = paid_pool(world)
    a, b = w["parts"]
    gw(world).hang_next = "after"  # 취소는 됐는데 응답이 없다
    assert refund(world, a, kind="AMOUNT", amount=30_000)["refund"]["status"] == "SUCCEEDED"
    gw(world).hang_next = "before"  # 취소가 되지 않았다
    out = refund(world, b, kind="AMOUNT", amount=30_000, key="refund-0002")
    assert out["refund"]["status"] == "FAILED" and out["refund"]["failure"] == "NOT_CANCELLED_AT_PROVIDER"
    assert sums(world, a)["BUYER_REFUND"] == 30_000 and sums(world, b)["BUYER_REFUND"] == 0
    assert len([c for c in gw(world).calls if c[0] == "cancel"]) == 1 and identity(world, w["pool"])["balanced"]


def test_who_can_refund(world):
    w = paid_pool(world)
    buyer, other, part = w["buyers"][0], w["buyers"][1], w["parts"][0]
    with world.db.tx() as conn:
        key = approvals.issue_key(conn, buyer, name="구매 에이전트")
        agent = approvals.actor_for_key(conn, key["key"])
    for actor, code in ((agent, "human_only"), (other, "not_found"), (w["seller"], "not_found")):
        with pytest.raises(errors.MoaError) as denied:
            refund(world, part, actor=actor)
        assert denied.value.code == code
    with pytest.raises(errors.MoaError) as partial:
        refund(world, part, actor=buyer, kind="AMOUNT", amount=1_000)  # 구매자는 부분 환불을 스스로 할 수 없다
    assert partial.value.code == "operator_only"
    with world.db.tx() as conn:
        settlement.place_order(conn, world.operator(), w["pool"]["id"])
    with pytest.raises(errors.MoaError) as late:
        refund(world, part, actor=buyer)  # 주문이 들어간 뒤에는 분쟁 절차로
    assert late.value.code == "operator_only"
    with pytest.raises(errors.MoaError):
        refund(world, part, reason=" ")
    unpaid = locked_pool(world, sku_code="CATFOOD-2KG", unit_price=20_000, buyers=w["buyers"])
    with pytest.raises(errors.MoaError) as nothing:
        refund(world, unpaid["parts"][0])
    assert nothing.value.code == "not_refundable"


def test_cancel_locked_pool_refunds_everyone(world):
    w = paid_pool(world, quantities=(60, 40, 20))
    out = refunds.cancel_locked_pool(world.rt, world.operator(), w["pool"]["id"], reason="공급자 재고 사고")
    assert out == {"refunded": 3, "failed": []}
    assert {p["status"] for p in world.rows("SELECT status FROM participations WHERE pool_id = %s", (w["pool"]["id"],))} == {"REFUNDED"}
    assert identity(world, w["pool"]) == {"captured": 2_880_000, "refunded": 2_880_000, "seller_payable": 0, "platform_fee": 0, "platform_spread": 0, "seller_payout": 0, "difference": 0, "balanced": True}
    with pytest.raises(errors.MoaError):
        refunds.cancel_locked_pool(world.rt, world.operator(), w["pool"]["id"], reason="다시")


# ---------- 주문, 출고, 수령 ----------


def test_order_excludes_unpaid_and_checks_moq(world):
    w = locked_pool(world, quantities=(60, 40))
    a, b = w["parts"]
    with pytest.raises(errors.MoaError) as none, world.db.tx() as conn:
        settlement.place_order(conn, world.operator(), w["pool"]["id"])
    assert none.value.code == "nothing_paid"
    prepared = payments.prepare_checkout(world.rt, w["buyers"][1], b["id"])
    gw(world).browser_pay(payment_id=prepared["payment_id"], total_amount=prepared["amount"])
    payments.confirm(world.rt, prepared["payment_id"])
    with world.db.tx() as conn:
        out = settlement.place_order(conn, world.operator(), w["pool"]["id"])
    assert out["ordered_quantity"] == 40 and out["excluded"] == 1 and out["pool"]["status"] == "ORDERED"
    assert status_of(world, a)["status"] == "EXCLUDED"
    with pytest.raises(errors.MoaError), world.db.tx() as conn:
        settlement.place_order(conn, world.operator(), w["pool"]["id"])


def test_order_stops_below_moq_unless_forced(world):
    w = locked_pool(world, quantities=(60, 40))
    with world.db.tx() as conn:
        conn.execute("ALTER TABLE negotiation_offers DISABLE TRIGGER negotiation_offers_append_only")
        conn.execute("UPDATE negotiation_offers SET min_moq = 80 WHERE id = %s", (w["pool"]["locked_offer_id"],))
        conn.execute("ALTER TABLE negotiation_offers ENABLE TRIGGER negotiation_offers_append_only")
    prepared = payments.prepare_checkout(world.rt, w["buyers"][0], w["parts"][0]["id"])
    gw(world).browser_pay(payment_id=prepared["payment_id"], total_amount=prepared["amount"])
    payments.confirm(world.rt, prepared["payment_id"])
    with pytest.raises(errors.MoaError) as below, world.db.tx() as conn:
        settlement.place_order(conn, world.operator(), w["pool"]["id"])
    assert below.value.code == "below_moq" and below.value.extra == {"paid_quantity": 60, "min_moq": 80}
    with world.db.tx() as conn:
        assert settlement.place_order(conn, world.operator(), w["pool"]["id"], force=True)["ordered_quantity"] == 60


def test_order_waits_for_unknown_payments(world):
    w = paid_pool(world)
    with world.db.tx() as conn:
        conn.execute("UPDATE payments SET status = 'UNKNOWN' WHERE participation_id = %s", (w["parts"][1]["id"],))
    with pytest.raises(errors.MoaError) as wait, world.db.tx() as conn:
        settlement.place_order(conn, world.operator(), w["pool"]["id"])
    assert wait.value.code == "payments_unsettled"


def test_shipping_and_receipt_rules(world):
    w = paid_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    with pytest.raises(errors.MoaError), world.db.tx() as conn:
        settlement.mark_shipped(conn, w["seller"], w["pool"]["id"], carrier="가상택배", tracking_no="FAKE-1")  # 주문 전
    with world.db.tx() as conn:
        settlement.place_order(conn, world.operator(), w["pool"]["id"])
    other_seller = world.seller("가상 원두상사")
    with pytest.raises(errors.MoaError) as hidden, world.db.tx() as conn:
        settlement.mark_shipped(conn, other_seller, w["pool"]["id"], carrier="가상택배", tracking_no="FAKE-1")
    assert hidden.value.status == 404
    with pytest.raises(errors.MoaError), world.db.tx() as conn:
        settlement.confirm_receipt(conn, buyer, part["id"])  # 출고 전
    with world.db.tx() as conn:
        assert settlement.mark_shipped(conn, w["seller"], w["pool"]["id"], carrier="가상택배", tracking_no="FAKE-1")["status"] == "FULFILLING"
        key = approvals.issue_key(conn, buyer, name="구매 에이전트")
        agent = approvals.actor_for_key(conn, key["key"])
    with pytest.raises(errors.MoaError) as human, world.db.tx() as conn:
        settlement.confirm_receipt(conn, agent, part["id"])  # 수령 확인은 돈을 풀어 주는 일이라 사람만 한다
    assert human.value.code == "human_only"
    assert item(world, part)["status"] == "PENDING"
    with world.db.tx() as conn:
        assert settlement.confirm_receipt(conn, buyer, part["id"])["status"] == "RECEIVED"
    assert item(world, part)["status"] == "RELEASABLE"


# ---------- 정산 ----------


def receive(world, w, index):
    with world.db.tx() as conn:
        settlement.confirm_receipt(conn, w["buyers"][index], w["parts"][index]["id"])


def approve(world, w):
    with world.db.tx() as conn:
        return settlement.approve_payout(conn, world.operator(), w["pool"]["id"])


def pay_out(world, payout, ref="FAKE-transfer-0001"):
    with world.db.tx() as conn:
        return settlement.record_payout(conn, world.operator(), payout["id"], transfer_ref=ref)


def test_settlement_pays_only_received_items(world):
    w = shipped_pool(world)
    with pytest.raises(errors.MoaError) as nothing:
        approve(world, w)
    assert nothing.value.code == "nothing_to_settle"
    receive(world, w, 0)
    out = approve(world, w)
    assert out["payout"]["amount"] == 1_389_600 and out["payout"]["status"] == "APPROVED"
    done = pay_out(world, out["payout"])
    assert done["payout"]["status"] == "PAID" and done["pool_status"] == "FULFILLING"  # 아직 1건이 남았다
    assert identity(world, w["pool"])["seller_payout"] == 1_389_600
    with pytest.raises(errors.MoaError):
        pay_out(world, out["payout"])  # 같은 지급을 2번 기록할 수 없다
    receive(world, w, 1)
    second = approve(world, w)
    assert second["payout"]["amount"] == 926_400
    assert pay_out(world, second["payout"], "FAKE-transfer-0002")["pool_status"] == "SETTLED"
    check = identity(world, w["pool"])
    assert check["seller_payout"] == check["seller_payable"] == 2_316_000 and check["balanced"]


def test_auto_release_after_seven_days(world):
    w = shipped_pool(world)
    with world.db.tx() as conn:
        assert settlement.auto_release(conn) == 0
    clock.advance(days=7, minutes=1)
    with world.db.tx() as conn:
        assert settlement.auto_release(conn) == 2
    assert approve(world, w)["payout"]["amount"] == 2_316_000


def test_dispute_holds_only_that_participation(world):
    w = shipped_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    receive(world, w, 0)
    receive(world, w, 1)
    with world.db.tx() as conn:
        dispute = refunds.open_dispute(conn, buyer, part["id"], reason="절반이 젖어서 왔습니다")
        with pytest.raises(errors.MoaError):
            refunds.open_dispute(conn, buyer, part["id"], reason="한 번 더")
    assert item(world, part)["status"] == "HELD" and item(world, part)["hold_reason"] == "DISPUTE"
    out = approve(world, w)
    assert out["payout"]["amount"] == 926_400 and list(out["items"]) == [str(w["parts"][1]["id"])]  # 분쟁이 없는 참여만 나간다
    # 운영자가 일부 보상으로 끝낸다
    done = refunds.resolve_dispute(world.rt, world.operator(), dispute["id"], outcome="REFUND_AMOUNT", amount=200_000, note="사진 확인, 20만 원 보상으로 합의")
    assert done["status"] == "REFUNDED" and item(world, part)["status"] == "RELEASABLE"
    assert approve(world, w)["payout"]["amount"] == 1_389_600 - 200_000
    assert identity(world, w["pool"])["balanced"]
    with pytest.raises(errors.MoaError):
        refunds.resolve_dispute(world.rt, world.operator(), dispute["id"], outcome="REJECT", note="다시")


def test_dispute_outcomes_reject_and_full_refund(world):
    w = shipped_pool(world)
    with world.db.tx() as conn:
        d1 = refunds.open_dispute(conn, w["buyers"][0], w["parts"][0]["id"], reason="수량 부족")
        d2 = refunds.open_dispute(conn, w["buyers"][1], w["parts"][1]["id"], reason="다른 상품이 옴")
    with pytest.raises(errors.MoaError):
        refunds.resolve_dispute(world.rt, w["buyers"][0], d1["id"], outcome="REFUND_FULL", note="내가 처리")  # 운영자만
    assert refunds.resolve_dispute(world.rt, world.operator(), d1["id"], outcome="REJECT", note="운송장 무게와 수량이 맞음")["status"] == "REJECTED"
    assert item(world, w["parts"][0])["status"] == "PENDING"  # 수령 확인 전이므로 대기로 돌아간다
    assert refunds.resolve_dispute(world.rt, world.operator(), d2["id"], outcome="REFUND_FULL", note="오배송 확인")["status"] == "REFUNDED"
    assert item(world, w["parts"][1])["status"] == "VOID" and status_of(world, w["parts"][1])["status"] == "REFUNDED"


def test_dispute_after_payout_is_refused_and_refund_too(world):
    w = shipped_pool(world)
    receive(world, w, 0)
    out = approve(world, w)
    with pytest.raises(errors.MoaError) as settled, world.db.tx() as conn:
        refunds.open_dispute(conn, w["buyers"][0], w["parts"][0]["id"], reason="뒤늦은 문제")
    assert settled.value.code == "already_settled"
    with pytest.raises(errors.MoaError) as blocked:
        refund(world, w["parts"][0])
    assert blocked.value.code == "already_settled"
    # 지급을 멈추면 다시 환불할 수 있다
    with world.db.tx() as conn:
        assert settlement.stop_payout(conn, world.operator(), out["payout"]["id"], reason="환불 요청 접수")["status"] == "STOPPED"
    assert refund(world, w["parts"][0])["refund"]["status"] == "SUCCEEDED"


def test_payout_amount_changed_after_approval_is_stopped(world):
    w = shipped_pool(world)
    receive(world, w, 0)
    out = approve(world, w)
    with world.db.tx() as conn:  # 승인 뒤에 누군가 원장에 조정 줄을 넣었다
        ledger.post(conn, ref="test:tamper", pool_id=w["pool"]["id"], participation_id=w["parts"][0]["id"], entry_type="SELLER_PAYABLE", amount=-1_000)
    with pytest.raises(errors.MoaError) as changed:
        pay_out(world, out["payout"])
    assert changed.value.code == "amount_changed"
    assert identity(world, w["pool"])["seller_payout"] == 0  # 지급 줄은 적히지 않았다


def test_kill_switch_stops_money(world):
    w = shipped_pool(world)
    receive(world, w, 0)
    with world.db.tx() as conn:
        assert safety.turn_on(conn, world.operator(), "점검")["enabled"] is True
    with pytest.raises(errors.MoaError) as stopped:
        approve(world, w)
    assert stopped.value.code == "kill_switch" and stopped.value.status == 503
    other = locked_pool(world, sku_code="CATFOOD-2KG", unit_price=20_000, buyers=w["buyers"])
    with pytest.raises(errors.MoaError) as no_checkout:
        payments.prepare_checkout(world.rt, w["buyers"][0], other["parts"][0]["id"])
    assert no_checkout.value.code == "kill_switch"
    with world.db.tx() as conn:
        with pytest.raises(errors.MoaError):
            safety.turn_off(conn, w["buyers"][0], "내가 끔")  # 운영자만
        with pytest.raises(errors.MoaError):
            safety.turn_off(conn, world.operator(), "")
        assert safety.turn_off(conn, world.operator(), "점검 끝")["enabled"] is False
    assert approve(world, w)["payout"]["amount"] == 1_389_600
    actions = [r["action"] for r in world.rows("SELECT action FROM audit_log WHERE action LIKE 'kill_switch.%%' ORDER BY id")]
    assert actions == ["kill_switch.on", "kill_switch.off"]


def test_approval_with_broken_identity_trips_the_kill_switch(world):
    w = shipped_pool(world)
    receive(world, w, 0)
    with world.db.tx() as conn:
        ledger.post(conn, ref="test:broken", pool_id=w["pool"]["id"], entry_type="PLATFORM_FEE", amount=777)
    out = approve(world, w)
    assert out["error"] == "identity_broken" and out["difference"] == -777
    with world.db.tx() as conn:
        assert safety.is_on(conn)
        with pytest.raises(errors.MoaError) as locked:
            safety.turn_off(conn, world.operator(), "그냥 끔")  # 항등식이 맞기 전에는 끌 수 없다
    assert locked.value.code == "identity_broken"


# ---------- API ----------


def test_api_refund_dispute_settlement(client, world):
    w = shipped_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    h, op, sh = login(client, world, buyer), login(client, world, world.operator()), login(client, world, w["seller"])
    url = f"/v1/participations/{part['id']}/refunds"
    body = {"kind": "AMOUNT", "amount": 10_000, "reason": "포장 불량 보상"}
    assert client.post(url, json=body, headers=op).status_code == 422  # 멱등성 키가 없다
    first = client.post(url, json=body, headers={**op, "Idempotency-Key": "refund-key-0001"})
    assert first.status_code == 200 and first.json()["refund"]["status"] == "SUCCEEDED"
    again = client.post(url, json=body, headers={**op, "Idempotency-Key": "refund-key-0001"})
    assert again.headers["Idempotent-Replayed"] == "true" and again.json() == first.json()
    other = client.post(url, json={**body, "amount": 20_000}, headers={**op, "Idempotency-Key": "refund-key-0001"})
    assert other.status_code == 409 and other.json()["error"] == "idempotency_key_reused"  # 같은 키, 다른 본문
    assert client.post(url, json={**body, "amount": 10000.5}, headers={**op, "Idempotency-Key": "refund-key-0002"}).status_code == 422
    assert client.post(url, json=body, headers={**sh, "Idempotency-Key": "refund-key-0003"}).status_code == 404
    assert len(client.get("/v1/refunds", headers=h).json()) == 1

    assert client.post(f"/v1/participations/{part['id']}/receipt", headers=h).status_code == 200
    dispute = client.post(f"/v1/participations/{part['id']}/disputes", json={"reason": "일부 파손"}, headers=h)
    assert dispute.status_code == 201
    assert client.post(f"/v1/pools/{w['pool']['id']}/settlement/approve", headers=op).status_code == 409  # 보류 중이라 정산할 것이 없다
    resolved = client.post(f"/v1/disputes/{dispute.json()['id']}/resolve", json={"outcome": "REJECT", "note": "사진으로 확인되지 않음"}, headers=op)
    assert resolved.status_code == 200
    assert client.post(f"/v1/pools/{w['pool']['id']}/settlement/approve", headers=h).status_code == 403
    approved = client.post(f"/v1/pools/{w['pool']['id']}/settlement/approve", headers=op).json()
    assert approved["payout"]["amount"] == 1_389_600 - 10_000
    paid = client.post(f"/v1/payouts/{approved['payout']['id']}/paid", json={"transfer_ref": "FAKE-transfer-0001"}, headers=op)
    assert paid.status_code == 200 and paid.json()["payout"]["status"] == "PAID"
    summary = client.get(f"/v1/pools/{w['pool']['id']}/settlement", headers=op).json()
    assert summary["identity"]["balanced"] is True and {i["status"] for i in summary["items"]} == {"PAID", "PENDING"}
    assert client.post("/v1/kill-switch", json={"enabled": True, "reason": "훈련"}, headers=op).json()["enabled"] is True
    assert client.post("/v1/kill-switch", json={"enabled": False, "reason": "끔"}, headers=h).status_code == 403
    assert client.get("/v1/kill-switch", headers=op).json()["reason"] == "훈련"
