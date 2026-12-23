"""v5: 결제. 공식 SDK가 127.0.0.1의 가짜 포트원 서버와 실제로 통신한다."""

from __future__ import annotations

import json

import psycopg
import pytest

from helpers import locked_pool, login, run_together
from moa import clock, errors
from moa.payments.fake_portone import FAKE_BILLING_KEY
from moa.services import approvals, ledger, mandates, payments

PRICE = 24_000


def gateway(world):
    return world.rt.extras["gateway"]


def checkout(world, buyer, part):
    return payments.prepare_checkout(world.rt, buyer, part["id"])


def pay_in_window(world, prepared, **over):
    """구매자가 결제창에서 결제한다(브라우저가 포트원과 직접 통신하는 자리)."""
    request = prepared["request"]
    args = dict(payment_id=request["paymentId"], total_amount=request["totalAmount"], order_name=request["orderName"], customer_id=request["customer"]["customerId"])
    args.update(over)
    return gateway(world).browser_pay(**args)


def part_status(world, part):
    return world.row("SELECT status FROM participations WHERE id = %s", (part["id"],))["status"]


def pay_row(world, part):
    return world.row("SELECT * FROM payments WHERE participation_id = %s", (part["id"],))


def identity(world, pool):
    with world.db.tx() as conn:
        return ledger.identity(conn, pool["id"])


# ---------- 결제창 경로 ----------


def test_checkout_happy_path_and_ledger(world):
    w = locked_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    prepared = checkout(world, buyer, part)
    assert prepared["amount"] == 60 * PRICE
    assert prepared["request"] == {
        "storeId": "FAKE-store-id", "channelKey": "FAKE-channel-key", "paymentId": payments.payment_id_for(part["id"], w["pool"]["offer_version"]),
        "orderName": "커피 원두 1kg 60개 공동구매", "totalAmount": 1_440_000, "currency": "CURRENCY_KRW", "payMethod": "CARD", "customer": {"customerId": buyer.org_id},
    }
    assert prepared["config"]["provider"] == "fake" and prepared["config"]["browser_sdk_url"] == "https://cdn.portone.io/v2/browser-sdk.js"
    assert checkout(world, buyer, part)["payment_id"] == prepared["payment_id"]  # 다시 준비해도 같은 결제 번호

    # 결제하기 전에 확인하면 아무 일도 일어나지 않는다
    assert payments.confirm(world.rt, prepared["payment_id"], actor=buyer)["status"] == "READY"
    pay_in_window(world, prepared)
    done = payments.confirm(world.rt, prepared["payment_id"], actor=buyer)
    assert done["status"] == "PAID" and part_status(world, part) == "PAID"
    assert payments.confirm(world.rt, prepared["payment_id"], actor=buyer)["status"] == "PAID"  # 여러 번 확인해도 같다

    entries = world.rows("SELECT entry_type, amount FROM ledger_entries WHERE pool_id = %s ORDER BY id", (w["pool"]["id"],))
    assert [(e["entry_type"], e["amount"]) for e in entries] == [("BUYER_CAPTURE", 1_440_000), ("SELLER_PAYABLE", 1_389_600), ("PLATFORM_FEE", 50_400)]
    assert identity(world, w["pool"]) == {"captured": 1_440_000, "refunded": 0, "seller_payable": 1_389_600, "platform_fee": 50_400, "platform_spread": 0, "seller_payout": 0, "difference": 0, "balanced": True}
    with pytest.raises(errors.MoaError) as again:
        checkout(world, buyer, part)
    assert again.value.code == "already_paid"


def test_checkout_amount_tampering_is_not_accepted(world):
    w = locked_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    prepared = checkout(world, buyer, part)
    pay_in_window(world, prepared, total_amount=1_000)  # 브라우저에서 금액을 바꿔 결제했다
    done = payments.confirm(world.rt, prepared["payment_id"], actor=buyer)
    assert done["status"] == "MISMATCH" and "AMOUNT_MISMATCH" in done["payment"]["failure"]
    assert part_status(world, part) == "CONFIRMED"
    assert world.row("SELECT count(*) AS n FROM ledger_entries")["n"] == 0
    assert world.row("SELECT count(*) AS n FROM audit_log WHERE action = 'payment.mismatch'")["n"] == 1


def test_checkout_failure_then_retry(world):
    w = locked_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    prepared = checkout(world, buyer, part)
    pay_in_window(world, prepared, outcome="FAILED")
    assert payments.confirm(world.rt, prepared["payment_id"], actor=buyer)["status"] == "FAILED"
    assert part_status(world, part) == "CONFIRMED"
    again = checkout(world, buyer, part)
    assert again["payment_id"] == prepared["payment_id"]
    pay_in_window(world, again)
    assert payments.confirm(world.rt, prepared["payment_id"], actor=buyer)["status"] == "PAID"


def test_who_can_checkout_and_confirm(world):
    w = locked_pool(world)
    buyer, other, part = w["buyers"][0], w["buyers"][1], w["parts"][0]
    with world.db.tx() as conn:
        key = approvals.issue_key(conn, buyer, name="구매 에이전트")
        agent = approvals.actor_for_key(conn, key["key"])
    with pytest.raises(errors.MoaError) as human:
        checkout(world, agent, part)
    assert human.value.code == "human_only"
    with pytest.raises(errors.MoaError) as theirs:
        checkout(world, other, part)
    assert theirs.value.status == 404
    prepared = checkout(world, buyer, part)
    with pytest.raises(errors.MoaError) as hidden:
        payments.confirm(world.rt, prepared["payment_id"], actor=other)
    assert hidden.value.status == 404
    with pytest.raises(errors.MoaError):
        payments.confirm(world.rt, "moa-no-such-payment", actor=buyer)


def test_payment_after_exclusion_is_flagged_not_accepted(world):
    w = locked_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    prepared = checkout(world, buyer, part)
    with world.db.tx() as conn:
        conn.execute("UPDATE participations SET status = 'EXCLUDED' WHERE id = %s", (part["id"],))
    pay_in_window(world, prepared)
    done = payments.confirm(world.rt, prepared["payment_id"], actor=buyer)
    assert done["status"] == "MISMATCH" and done["payment"]["failure"].startswith("NOT_PAYABLE")


# ---------- 웹훅 ----------


def send_to(client):
    return lambda headers, body: client.post("/webhooks/portone", content=body.encode(), headers=headers)


def test_webhook_confirms_by_lookup_and_ignores_duplicates(client, world):
    w = locked_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    prepared = checkout(world, buyer, part)
    pay_in_window(world, prepared)
    g = gateway(world)
    [first] = g.deliver(send_to(client), keep=True)
    assert first.status_code == 200 and first.json() == {"status": "ok", "outcome": "PAID"}
    assert part_status(world, part) == "PAID"
    [second] = g.deliver(send_to(client))  # 같은 웹훅이 다시 온다
    assert second.json() == {"status": "duplicate"}
    assert world.row("SELECT count(*) AS n FROM ledger_entries WHERE entry_type = 'BUYER_CAPTURE'")["n"] == 1


def test_webhook_with_bad_signature_or_old_timestamp_is_rejected(client, world):
    w = locked_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    prepared = checkout(world, buyer, part)
    pay_in_window(world, prepared)
    g = gateway(world)
    body = g.outbox[0]["body"]
    forged = g.signed(body, secret="whsec_" + "QUJD" * 8)
    old = g.signed(body, timestamp=1_700_000_000)
    tampered = {"headers": g.outbox[0]["headers"], "body": body.replace(prepared["payment_id"], "moa-other")}
    missing = {"headers": {"content-type": "application/json"}, "body": body}
    for item in (forged, old, tampered, missing):
        answer = client.post("/webhooks/portone", content=item["body"].encode(), headers=item["headers"])
        assert answer.status_code == 401 and answer.json()["error"] == "webhook_rejected"
    assert part_status(world, part) == "CONFIRMED"
    assert world.row("SELECT count(*) AS n FROM audit_log WHERE action = 'webhook.rejected'")["n"] == 4


def test_webhooks_out_of_order_do_not_undo_a_payment(client, world):
    w = locked_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    prepared = checkout(world, buyer, part)
    pay_in_window(world, prepared, outcome="FAILED")
    pay_in_window(world, prepared)  # 다시 시도해 성공
    g = gateway(world)
    failed, paid = g.outbox
    g.outbox.clear()
    assert send_to(client)(paid["headers"], paid["body"]).json()["outcome"] == "PAID"
    late = send_to(client)(failed["headers"], failed["body"])  # 실패 웹훅이 뒤늦게 온다
    assert late.status_code == 200 and late.json()["outcome"] == "PAID"  # 웹훅의 내용이 아니라 조회한 사실을 따른다
    assert part_status(world, part) == "PAID"


def test_webhook_for_unknown_payment_is_recorded(client, world):
    g = gateway(world)
    g.browser_pay(payment_id="someone-elses-payment", total_amount=5_000)
    [answer] = g.deliver(send_to(client))
    assert answer.json() == {"status": "ok", "outcome": "UNKNOWN_PAYMENT"}
    assert world.row("SELECT outcome FROM webhook_events")["outcome"] == "UNKNOWN_PAYMENT"


def test_webhook_is_retried_when_lookup_fails(client, world, fake_portone):
    w = locked_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    prepared = checkout(world, buyer, part)
    pay_in_window(world, prepared)
    g = gateway(world)
    good = world.rt.provider
    world.rt.provider = fake_portone.provider(api_secret="FAKE-wrong-secret")  # 조회가 실패하는 상황
    [answer] = g.deliver(send_to(client), keep=True)
    assert answer.status_code == 503 and part_status(world, part) == "CONFIRMED"
    world.rt.provider = good
    [again] = g.deliver(send_to(client))  # 결제사가 같은 웹훅을 다시 보낸다
    assert again.json()["outcome"] == "PAID"


# ---------- 빌링키 경로(정기 구매) ----------


def recurring(world, **kw):
    w = locked_pool(world, via="REORDER", **kw)
    for buyer in w["buyers"]:
        payments.register_billing_key(world.rt, buyer, FAKE_BILLING_KEY)
    return w


def charge(world, part, actor=None):
    return payments.charge(world.rt, actor or world.operator(), part["id"])


def test_billing_key_registration(world):
    buyer = world.buyer()
    row = payments.register_billing_key(world.rt, buyer, FAKE_BILLING_KEY)
    assert row["key_hint"] == "0001"
    stored = world.row("SELECT key_cipher FROM billing_keys WHERE id = %s", (row["id"],))["key_cipher"]
    assert FAKE_BILLING_KEY not in stored  # 원문은 저장하지 않는다
    assert FAKE_BILLING_KEY not in json.dumps(world.rows("SELECT detail FROM audit_log"), default=str)
    with pytest.raises(errors.MoaError) as unknown:
        payments.register_billing_key(world.rt, buyer, "FAKE-billing-key-unknown")
    assert unknown.value.code == "billing_key_not_found"
    with world.db.tx() as conn:
        key = approvals.issue_key(conn, buyer, name="구매 에이전트")
        agent = approvals.actor_for_key(conn, key["key"])
    with pytest.raises(errors.MoaError):
        payments.register_billing_key(world.rt, agent, FAKE_BILLING_KEY)
    # 새 키를 등록하면 앞의 키는 지워진다
    newer = gateway(world).issue_billing_key()
    payments.register_billing_key(world.rt, buyer, newer)
    with world.db.tx() as conn:
        listed = payments.list_billing_keys(conn, buyer)
        assert [k["status"] for k in listed] == ["ACTIVE", "DELETED"]
        payments.delete_billing_key(conn, buyer, listed[0]["id"])
        with pytest.raises(errors.MoaError):
            payments.delete_billing_key(conn, buyer, listed[0]["id"])


def test_billing_key_is_only_for_recurring_purchases(world):
    w = locked_pool(world)  # 1회 구매
    payments.register_billing_key(world.rt, w["buyers"][0], FAKE_BILLING_KEY)
    with pytest.raises(errors.MoaError) as once:
        charge(world, w["parts"][0])
    assert once.value.code == "not_recurring"
    assert gateway(world).calls == []


def test_recurring_charge_happy_path(world):
    w = recurring(world)
    done = charge(world, w["parts"][0])
    assert done["status"] == "PAID" and done["payment"]["path"] == "BILLING_KEY"
    assert part_status(world, w["parts"][0]) == "PAID" and identity(world, w["pool"])["balanced"]
    again = charge(world, w["parts"][0])
    assert again["already"] is True
    assert [c for c in gateway(world).calls if c[0] == "charge"] == [("charge", done["payment"]["payment_id"])]


def test_charge_requires_billing_key_and_live_mandate(world):
    w = locked_pool(world, via="REORDER")
    a, b = w["buyers"]
    with pytest.raises(errors.MoaError) as nokey:
        charge(world, w["parts"][0])
    assert nokey.value.code == "no_billing_key"
    payments.register_billing_key(world.rt, a, FAKE_BILLING_KEY)
    payments.register_billing_key(world.rt, b, FAKE_BILLING_KEY)
    with world.db.tx() as conn:
        active = mandates.list_for_org(conn, a)[0]
        mandates.revoke(conn, a, active["id"])
    with pytest.raises(errors.MoaError) as revoked:
        charge(world, w["parts"][0])
    assert revoked.value.code == "mandate_denied"
    # 위임장이 만료된 경우
    clock.advance(days=91)
    with pytest.raises(errors.MoaError) as expired:
        charge(world, w["parts"][1])
    assert expired.value.code == "mandate_denied"
    assert gateway(world).calls == [] and world.row("SELECT count(*) AS n FROM ledger_entries")["n"] == 0


def test_charge_over_mandate_needs_owner_approval(world):
    w = recurring(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    world.mandate(buyer, w["sku"], max_unit_price=23_000, max_order_amount=5_000_000, monthly_limit=20_000_000, replace=True)  # 확정 뒤에 상한을 낮췄다
    with pytest.raises(errors.MoaError) as over:
        charge(world, part)
    assert over.value.code == "needs_approval" and over.value.extra["reasons"] == ["OVER_UNIT_PRICE"]
    assert gateway(world).calls == []


def test_agent_cannot_charge(world):
    w = recurring(world)
    with world.db.tx() as conn:
        key = approvals.issue_key(conn, w["buyers"][0], name="구매 에이전트")
        agent = approvals.actor_for_key(conn, key["key"])
    with pytest.raises(errors.MoaError) as denied:
        charge(world, w["parts"][0], actor=agent)
    assert denied.value.code == "human_only"
    with pytest.raises(errors.MoaError) as theirs:
        charge(world, w["parts"][0], actor=w["buyers"][1])
    assert theirs.value.status == 404


def test_declined_charge_can_be_retried_with_the_same_payment_id(world):
    w = recurring(world)
    part = w["parts"][0]
    gateway(world).fail_next_charge = "CARD_DECLINED"
    with pytest.raises(errors.MoaError) as declined:
        charge(world, part)
    assert declined.value.code == "payment_failed" and declined.value.status == 402
    row = pay_row(world, part)
    assert row["status"] == "FAILED" and "PG_PROVIDER" in row["failure"] and part_status(world, part) == "CONFIRMED"
    done = charge(world, part)
    assert done["status"] == "PAID" and done["payment"]["payment_id"] == row["payment_id"] and done["payment"]["attempts"] == 2


def test_timeout_after_processing_is_resolved_by_lookup_not_by_paying_again(world):
    w = recurring(world)
    part = w["parts"][0]
    gateway(world).hang_next = "after"  # 결제는 됐는데 응답이 오지 않는다
    done = charge(world, part)
    assert done["status"] == "PAID"
    assert len([c for c in gateway(world).calls if c[0] == "charge"]) == 1
    assert world.row("SELECT count(*) AS n FROM ledger_entries WHERE entry_type = 'BUYER_CAPTURE'")["n"] == 1


def test_timeout_before_processing_goes_back_to_ready(world):
    w = recurring(world)
    part = w["parts"][0]
    gateway(world).hang_next = "before"  # 요청이 처리되지 않았다
    done = charge(world, part)
    assert done["status"] == "READY" and part_status(world, part) == "CONFIRMED"
    assert charge(world, part)["status"] == "PAID"


def test_unknown_outcome_blocks_a_second_charge_until_lookup(world, fake_portone):
    w = recurring(world)
    part = w["parts"][0]
    g = gateway(world)
    good = world.rt.provider

    class Flaky:
        """결제 요청은 보내지만, 그 뒤의 조회는 실패하는 결제사."""

        def __getattr__(self, name):
            return getattr(good, name)

        def get_payment(self, payment_id):
            from moa.payments.provider import ProviderError

            raise ProviderError("NETWORK", "조회 실패", outcome_unknown=True)

    world.rt.provider = Flaky()
    g.hang_next = "after"
    with pytest.raises(errors.MoaError) as unknown:
        charge(world, part)
    assert unknown.value.code == "outcome_unknown" and unknown.value.status == 504
    assert pay_row(world, part)["status"] == "UNKNOWN" and part_status(world, part) == "CONFIRMED"
    world.rt.provider = good
    with pytest.raises(errors.MoaError) as blocked:
        charge(world, part)  # 결과를 모르는 동안에는 다시 결제하지 않는다
    assert blocked.value.code == "outcome_unknown"
    assert len([c for c in g.calls if c[0] == "charge"]) == 1
    assert payments.confirm(world.rt, pay_row(world, part)["payment_id"])["status"] == "PAID"


@pytest.mark.race
def test_concurrent_charges_pay_exactly_once(world):
    w = recurring(world)
    part = w["parts"][0]
    g = gateway(world)
    g.charge_delay = 0.15
    results = run_together([lambda: charge(world, part) for _ in range(8)])
    paid = [r for r in results if isinstance(r, dict) and r["status"] == "PAID"]
    refused = [r for r in results if isinstance(r, errors.MoaError)]
    assert len(paid) >= 1 and len(paid) + len(refused) == 8
    assert {r.code for r in refused} <= {"payment_in_progress", "already_paid"}
    assert len([c for c in g.calls if c[0] == "charge"]) == 1  # 결제사에는 1번만 갔다
    assert world.row("SELECT count(*) AS n FROM ledger_entries WHERE entry_type = 'BUYER_CAPTURE'")["n"] == 1
    assert identity(world, w["pool"])["captured"] == 60 * PRICE


@pytest.mark.race
def test_concurrent_confirms_write_the_ledger_once(world):
    w = locked_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    prepared = checkout(world, buyer, part)
    pay_in_window(world, prepared)
    results = run_together([lambda: payments.confirm(world.rt, prepared["payment_id"]) for _ in range(8)])
    assert all(isinstance(r, dict) and r["status"] == "PAID" for r in results)
    assert world.row("SELECT count(*) AS n FROM ledger_entries")["n"] == 3
    assert world.row("SELECT count(*) AS n FROM audit_log WHERE action = 'payment.paid'")["n"] == 1


def test_ledger_is_append_only(world):
    w = recurring(world)
    charge(world, w["parts"][0])
    for sql in ("UPDATE ledger_entries SET amount = 1", "DELETE FROM ledger_entries"):
        with pytest.raises(psycopg.errors.RestrictViolation), world.db.tx() as conn:
            conn.execute(sql)


# ---------- API ----------


def test_api_checkout_and_charge_with_idempotency_key(client, world):
    w = recurring(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    h = login(client, world, buyer)
    op = login(client, world, world.operator())
    assert client.get("/v1/payments/config", headers=h).json()["provider"] == "fake"
    url = f"/v1/participations/{part['id']}/charge"
    assert client.post(url, headers=op).status_code == 422  # 키가 없다
    first = client.post(url, headers={**op, "Idempotency-Key": "charge-2026-12-0001"})
    assert first.status_code == 200 and first.json()["status"] == "PAID" and first.headers["Idempotent-Replayed"] == "false"
    second = client.post(url, headers={**op, "Idempotency-Key": "charge-2026-12-0001"})
    assert second.json() == first.json() and second.headers["Idempotent-Replayed"] == "true"
    assert len([c for c in gateway(world).calls if c[0] == "charge"]) == 1
    mine = client.get("/v1/payments", headers=h).json()
    assert len(mine) == 1 and mine[0]["status"] == "PAID" and "provider_tx_id" not in mine[0]
    assert client.get(f"/v1/pools/{w['pool']['id']}/ledger", headers=h).status_code == 403
    book = client.get(f"/v1/pools/{w['pool']['id']}/ledger", headers=op).json()
    assert book["identity"]["balanced"] is True and len(book["entries"]) == 3
    assert client.get("/v1/ledger/identity", headers=op).json()["difference"] == 0

    # 결제창 경로: 다른 참여자가 화면에서 결제한다
    other, other_part = w["buyers"][1], w["parts"][1]
    oh = login(client, world, other)
    prepared = client.post(f"/v1/participations/{other_part['id']}/checkout", headers=oh).json()
    assert prepared["request"]["totalAmount"] == 40 * PRICE
    pay_in_window(world, prepared)
    assert client.post(f"/v1/payments/{prepared['payment_id']}/confirm", headers=h).status_code == 404  # 남의 결제
    assert client.post(f"/v1/payments/{prepared['payment_id']}/confirm", headers=oh).json()["status"] == "PAID"
    assert client.get("/v1/ledger/identity", headers=op).json() == {"captured": 2_400_000, "refunded": 0, "seller_payable": 2_316_000, "platform_fee": 84_000, "platform_spread": 0, "seller_payout": 0, "difference": 0, "balanced": True}


def test_fake_checkout_page_is_served_by_the_fake_gateway(world, fake_portone):
    import httpx

    w = locked_pool(world)
    prepared = checkout(world, w["buyers"][0], w["parts"][0])
    page = httpx.get(prepared["config"]["mock_checkout_url"], params={"paymentId": prepared["payment_id"], "totalAmount": prepared["amount"], "orderName": prepared["order_name"]})
    assert page.status_code == 200 and "가짜 결제창" in page.text and "1,440,000원" in page.text
    paid = httpx.post(f"{fake_portone.base_url}/_fake/browser/pay", data={"paymentId": prepared["payment_id"], "totalAmount": prepared["amount"], "orderName": prepared["order_name"], "outcome": "PAID"})
    assert paid.status_code == 200
    assert payments.confirm(world.rt, prepared["payment_id"])["status"] == "PAID"
