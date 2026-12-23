"""v6: 대사. 불일치 유형 7가지를 하나씩 만들어 넣고, 유형마다 정해진 처리가 되는지 본다."""

from __future__ import annotations

import pytest

from helpers import locked_pool, login, paid_pool, shipped_pool
from moa import clock, errors
from moa.payments.fake_portone import FAKE_BILLING_KEY
from moa.services import ledger, payments, reconcile, refunds, safety, settlement


def gw(world):
    return world.rt.extras["gateway"]


def recon(world):
    return reconcile.run(world.rt, world.operator())


def codes(result):
    return [(a["code"], a["action"]) for a in result["anomalies"]]


def item(world, part):
    return world.row("SELECT status, hold_reason FROM settlement_items WHERE participation_id = %s", (part["id"],))


def test_clean_books_have_no_anomalies(world):
    w = shipped_pool(world)
    refunds.request_refund(world.rt, world.operator(), w["parts"][0]["id"], kind="AMOUNT", amount=10_000, reason="보상", cancel_key="r-1")
    out = recon(world)
    assert out["checked"] == 2 and out["found"] == 0 and out["anomalies"] == [] and out["kill_switch"]["enabled"] is False
    with pytest.raises(errors.MoaError):
        reconcile.run(world.rt, w["buyers"][0])  # 운영자와 시스템만


def test_rec01_lost_webhook_is_recovered(world):
    w = locked_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    prepared = payments.prepare_checkout(world.rt, buyer, part["id"])
    gw(world).browser_pay(payment_id=prepared["payment_id"], total_amount=prepared["amount"])
    gw(world).outbox.clear()  # 웹훅이 오지 않았고, 구매자는 창을 닫았다
    assert world.row("SELECT status FROM participations WHERE id = %s", (part["id"],))["status"] == "CONFIRMED"
    out = recon(world)
    assert codes(out) == [("REC-01", "RECOVERED")]
    assert world.row("SELECT status FROM participations WHERE id = %s", (part["id"],))["status"] == "PAID"
    with world.db.tx() as conn:
        assert ledger.identity(conn, w["pool"]["id"])["captured"] == prepared["amount"]
        assert reconcile.list_anomalies(conn, world.operator()) == []  # 복구된 것은 열린 채로 남지 않는다
    assert recon(world)["found"] == 0  # 다시 돌리면 깨끗하다


def test_rec02_unknown_outcome_without_payment_goes_back_to_ready(world):
    w = locked_pool(world, via="REORDER")
    payments.register_billing_key(world.rt, w["buyers"][0], FAKE_BILLING_KEY)
    part = w["parts"][0]
    with world.db.tx() as conn:  # 결제 요청 직후 서버가 죽은 상황
        pay = payments._ensure_row(conn, world.rt, part, w["pool"], "BILLING_KEY")
        conn.execute("UPDATE payments SET status = 'REQUESTED' WHERE id = %s", (pay["id"],))
    assert recon(world)["found"] == 0  # 방금 요청한 것은 건드리지 않는다
    clock.advance(minutes=3)
    out = recon(world)
    assert codes(out) == [("REC-02", "RECOVERED")]
    assert world.row("SELECT status FROM payments WHERE id = %s", (pay["id"],))["status"] == "READY"
    assert payments.charge(world.rt, world.operator(), part["id"])["status"] == "PAID"


def test_rec03_amount_mismatch_is_held_not_fixed(world):
    w = shipped_pool(world)
    part = w["parts"][0]
    gw(world).payments[w["payment_ids"][0]]["total"] = 1_000_000  # 결제사의 금액이 우리 기록과 다르다
    out = recon(world)
    assert ("REC-03", "HELD") in codes(out)
    assert item(world, part) == {"status": "HELD", "hold_reason": "REC-03"}
    assert world.row("SELECT amount, status FROM payments WHERE participation_id = %s", (part["id"],)) == {"amount": 1_440_000, "status": "PAID"}  # 고치지 않는다
    # 보류된 참여는 수령 확인을 해도 정산으로 나가지 않는다
    with world.db.tx() as conn:
        settlement.confirm_receipt(conn, w["buyers"][0], part["id"])
        settlement.confirm_receipt(conn, w["buyers"][1], w["parts"][1]["id"])
        approved = settlement.approve_payout(conn, world.operator(), w["pool"]["id"])
    assert list(approved["items"]) == [str(w["parts"][1]["id"])]


def test_rec03_unpaid_side_mismatch(world):
    w = locked_pool(world)
    prepared = payments.prepare_checkout(world.rt, w["buyers"][0], w["parts"][0]["id"])
    gw(world).browser_pay(payment_id=prepared["payment_id"], total_amount=1_000)
    out = recon(world)
    assert codes(out) == [("REC-03", "HELD")]
    assert world.row("SELECT status FROM payments WHERE payment_id = %s", (prepared["payment_id"],))["status"] == "MISMATCH"


def test_mismatch_is_cleared_by_returning_the_money(client, world):
    w = locked_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    prepared = payments.prepare_checkout(world.rt, buyer, part["id"])
    gw(world).browser_pay(payment_id=prepared["payment_id"], total_amount=prepared["amount"] - 1_000)
    assert payments.confirm(world.rt, prepared["payment_id"])["status"] == "MISMATCH"
    other = payments.prepare_checkout(world.rt, w["buyers"][1], w["parts"][1]["id"])
    gw(world).browser_pay(payment_id=other["payment_id"], total_amount=other["amount"])
    payments.confirm(world.rt, other["payment_id"])
    assert codes(recon(world)) == [("REC-03", "HELD")]
    with pytest.raises(errors.MoaError) as blocked, world.db.tx() as conn:
        settlement.place_order(conn, world.operator(), w["pool"]["id"], force=True)
    assert blocked.value.code == "payments_unsettled"

    with pytest.raises(errors.MoaError):
        refunds.void_mismatch(world.rt, buyer, prepared["payment_id"], reason="내가 정리")  # 운영자만
    with pytest.raises(errors.MoaError) as wrong:
        refunds.void_mismatch(world.rt, world.operator(), other["payment_id"], reason="정상 결제")
    assert wrong.value.code == "bad_status"
    gw(world).fail_next_cancel = "PG_PROVIDER"
    with pytest.raises(errors.MoaError) as down:
        refunds.void_mismatch(world.rt, world.operator(), prepared["payment_id"], reason="금액 불일치")
    assert down.value.status == 503 and world.row("SELECT status FROM payments WHERE payment_id = %s", (prepared["payment_id"],))["status"] == "MISMATCH"

    op = login(client, world, world.operator())
    done = client.post(f"/v1/payments/{prepared['payment_id']}/void-mismatch", json={"reason": "금액 불일치"}, headers=op).json()
    assert done["returned"] == prepared["amount"] - 1_000 and done["payment"]["status"] == "FAILED"
    provider = gw(world).payments[prepared["payment_id"]]
    assert provider["cancelled"] == provider["total"]  # 결제사에 남은 돈이 없다
    assert world.row("SELECT status FROM participations WHERE id = %s", (part["id"],))["status"] == "EXCLUDED"
    assert world.row("SELECT status FROM recon_anomalies WHERE payment_id = %s", (prepared["payment_id"],))["status"] == "RESOLVED"
    with world.db.tx() as conn:
        assert ledger.identity(conn, w["pool"]["id"])["captured"] == other["amount"]  # 원장에는 적힌 적이 없다
        placed = settlement.place_order(conn, world.operator(), w["pool"]["id"], force=True)
    assert placed["ordered_quantity"] == 40
    assert recon(world)["found"] == 0  # 닫은 건을 다시 불일치로 잡지 않는다


def test_rec04_paid_here_but_missing_at_provider(world):
    w = shipped_pool(world)
    del gw(world).payments[w["payment_ids"][1]]
    out = recon(world)
    assert codes(out) == [("REC-04", "HELD")]
    assert item(world, w["parts"][1])["hold_reason"] == "REC-04" and item(world, w["parts"][0])["status"] == "PENDING"
    # 운영자가 확인하고 닫는다. 보류도 함께 푼다.
    with world.db.tx() as conn:
        [open_one] = reconcile.list_anomalies(conn, world.operator())
        with pytest.raises(errors.MoaError):
            reconcile.resolve_anomaly(conn, world.operator(), open_one["id"], note="")
        with pytest.raises(errors.MoaError):
            reconcile.resolve_anomaly(conn, w["buyers"][0], open_one["id"], note="내가 닫음")
        done = reconcile.resolve_anomaly(conn, world.operator(), open_one["id"], note="결제사 콘솔에서 결제 확인. 조회 지연이었음", release_hold=True)
        assert done["status"] == "RESOLVED"
    assert item(world, w["parts"][1])["status"] == "PENDING"


def test_rec05_cancel_made_outside_is_held(world):
    w = shipped_pool(world)
    gw(world).cancel(w["payment_ids"][0], {"amount": 100_000, "reason": "콘솔에서 직접 취소"})  # 우리 서비스를 거치지 않은 취소
    out = recon(world)
    assert codes(out) == [("REC-05", "HELD")]
    assert out["anomalies"][0]["detail"] == {"ours": 0, "provider": 100_000}
    assert item(world, w["parts"][0])["hold_reason"] == "REC-05"


def test_rec05_refund_with_unknown_outcome_is_recovered(world):
    w = paid_pool(world)
    part = w["parts"][0]
    good = world.rt.provider

    class LookupDown:
        def __getattr__(self, name):
            return getattr(good, name)

        def get_payment(self, payment_id):
            from moa.payments.provider import ProviderError

            raise ProviderError("NETWORK", "조회 실패", outcome_unknown=True)

    world.rt.provider = LookupDown()
    gw(world).hang_next = "after"
    out = refunds.request_refund(world.rt, world.operator(), part["id"], kind="AMOUNT", amount=50_000, reason="보상", cancel_key="r-unknown")
    assert out["unresolved"] is True and out["refund"]["status"] == "UNKNOWN"
    with pytest.raises(errors.MoaError) as busy:
        refunds.request_refund(world.rt, world.operator(), part["id"], kind="AMOUNT", amount=50_000, reason="보상", cancel_key="r-second")
    assert busy.value.code == "refund_in_progress"
    assert recon(world)["unreachable"] == 2  # 결제사에 닿지 못하면 다음 대사로 넘긴다
    world.rt.provider = good
    clock.advance(minutes=3)
    result = recon(world)
    assert codes(result) == [("REC-05", "RECOVERED")]
    assert world.row("SELECT status FROM refunds")["status"] == "SUCCEEDED"
    assert world.row("SELECT cancelled_amount FROM payments WHERE participation_id = %s", (part["id"],))["cancelled_amount"] == 50_000
    with world.db.tx() as conn:
        assert ledger.identity(conn, w["pool"]["id"])["balanced"]


def test_rec06_and_rec07_broken_ledger_trips_the_kill_switch(world):
    w = shipped_pool(world)
    part = w["parts"][0]
    with world.db.tx() as conn:  # 원장에 결제 줄이 1번 더 적혔다(버그나 수작업 실수)
        ledger.post(conn, ref="test:double-capture", pool_id=w["pool"]["id"], participation_id=part["id"], entry_type="BUYER_CAPTURE", amount=1_440_000)
    out = recon(world)
    assert codes(out) == [("REC-06", "HELD"), ("REC-07", "KILL_SWITCH")]
    assert out["kill_switch"]["enabled"] is True and "항등식" in out["kill_switch"]["reason"]
    assert item(world, part)["hold_reason"] == "REC-06"
    with world.db.tx() as conn:
        settlement.confirm_receipt(conn, w["buyers"][1], w["parts"][1]["id"])
        with pytest.raises(errors.MoaError) as stopped:
            settlement.approve_payout(conn, world.operator(), w["pool"]["id"])
        assert stopped.value.code == "kill_switch"
        # 운영자가 바로잡는 줄을 적는다. 긴급 정지 중에만 된다.
        fixed = reconcile.post_adjustment(conn, world.operator(), pool_id=w["pool"]["id"], participation_id=part["id"], entry_type="BUYER_CAPTURE", amount=-1_440_000, memo="중복 기록 취소")
        assert fixed["balanced"] is True
        assert safety.turn_off(conn, world.operator(), "원장 바로잡음")["enabled"] is False
        with pytest.raises(errors.MoaError) as normal:
            reconcile.post_adjustment(conn, world.operator(), pool_id=w["pool"]["id"], entry_type="PLATFORM_FEE", amount=1, memo="평소에는 안 됨")
        assert normal.value.code == "kill_switch_required"
    again = recon(world)
    assert again["found"] == 0 and again["kill_switch"]["enabled"] is False


def test_rec07_payout_larger_than_payable(world):
    w = shipped_pool(world)
    with world.db.tx() as conn:
        ledger.post(conn, ref="test:overpay", pool_id=w["pool"]["id"], entry_type="SELLER_PAYOUT", amount=9_999_999)
    out = recon(world)
    assert codes(out) == [("REC-07", "KILL_SWITCH")] and out["kill_switch"]["enabled"]


def test_unknown_webhook_payments_are_counted(client, world):
    g = gw(world)
    g.browser_pay(payment_id="not-ours-0001", total_amount=5_000)
    g.deliver(lambda headers, body: client.post("/webhooks/portone", content=body.encode(), headers=headers))
    assert recon(world)["unknown_webhook_payments"] == 1


def test_api_recon_and_anomalies(client, world):
    w = shipped_pool(world)
    del gw(world).payments[w["payment_ids"][0]]
    op, buyer = login(client, world, world.operator()), login(client, world, w["buyers"][0])
    assert client.post("/v1/recon/run", headers=buyer).status_code == 403
    ran = client.post("/v1/recon/run", headers=op).json()
    assert ran["found"] == 1
    listed = client.get("/v1/recon/anomalies", headers=op).json()
    assert [a["code"] for a in listed] == ["REC-04"]
    done = client.post(f"/v1/recon/anomalies/{listed[0]['id']}/resolve", json={"note": "확인함", "release_hold": True}, headers=op)
    assert done.status_code == 200 and client.get("/v1/recon/anomalies", headers=op).json() == []
    assert client.post(f"/v1/pools/{w['pool']['id']}/ledger/adjust", json={"entry_type": "PLATFORM_FEE", "amount": 1, "memo": "시험"}, headers=op).status_code == 409
