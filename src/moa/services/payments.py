"""v5: 결제. 결제사 호출의 결과가 아니라 「조회한 사실」로 상태를 정한다.

결제 경로는 2가지다.
- 결제창(CHECKOUT, 기본): 조건이 확정되면 구매자가 결제창에서 직접 결제한다. 서버는 조회로 금액과 상태를 확인한다.
- 빌링키(BILLING_KEY, 정기 구매에만): 구매자가 등록해 둔 결제 수단으로, 위임 검사를 지난 뒤 서버가 결제한다.

규칙
- 결제 번호(paymentId)는 참여 ID와 확정 조건의 버전으로 정해진다. 같은 참여에 결제 번호가 2개 생기지 않는다.
- 결제사를 부르는 동안에는 트랜잭션을 열어 두지 않는다.
- 응답을 못 받았으면(시간 초과) 다시 결제하지 않는다. 조회로 확인한다.
- 웹훅의 내용은 믿지 않는다. 웹훅은 「조회하러 가라」는 신호로만 쓴다.
- 결제가 확인되면 같은 트랜잭션에서 원장에 적는다.
"""

from __future__ import annotations

import uuid
from typing import Any, Mapping

from moa import auth, clock, crypto, errors, hooks
from moa.auth import Actor, require_human, require_org
from moa.db.core import Conn, all_, one
from moa.payments.provider import PaymentView, ProviderError, WebhookRejected
from moa.runtime import Runtime
from moa.services import audit, ledger, mandates, pools

CAPTURED = ("PAID", "PARTIAL_CANCELLED", "CANCELLED")


def payment_id_for(participation_id: object, offer_version: int) -> str:
    """결제 번호. 참여와 확정 조건이 같으면 언제 만들어도 같은 값이다."""
    return f"moa-{uuid.UUID(str(participation_id)).hex}-v{int(offer_version)}"


def _order_name(conn: Conn, pool: dict[str, Any], quantity: int) -> str:
    sku = one(conn, "SELECT name FROM skus WHERE id = %s", (pool["sku_id"],))
    return f"{sku['name']} {quantity}개 공동구매"


def _guard(conn: Conn, what: str) -> None:
    for check in hooks.handlers("payments.guard"):  # v6: 긴급 정지
        check(conn, what)


def _provider(rt: Runtime) -> Any:
    if rt.provider is None:
        raise errors.MoaError("provider_not_configured", 503, "결제사가 설정되지 않았습니다.")
    return rt.provider


def _payable(part: dict[str, Any], pool: dict[str, Any]) -> None:
    if part["status"] == "PAID":
        raise errors.conflict("already_paid", "이미 결제한 참여입니다.")
    if part["status"] != "CONFIRMED" or pool["status"] != "LOCKED":
        raise errors.conflict("not_payable", "조건이 확정된 참여만 결제할 수 있습니다.")
    if part["committed_unit_price"] != pool["buyer_unit_price"]:
        raise errors.conflict("price_changed", "참여의 단가가 확정 조건과 다릅니다.")


def _ensure_row(conn: Conn, rt: Runtime, part: dict[str, Any], pool: dict[str, Any], path: str) -> dict[str, Any]:
    """참여의 결제 행을 잠그고 돌려준다. 없으면 만든다."""
    pid = payment_id_for(part["id"], pool["offer_version"])
    now = clock.now()
    conn.execute(
        "INSERT INTO payments (payment_id, participation_id, pool_id, buyer_org_id, path, amount, fee_bps, status, order_name, created_at, updated_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,'READY',%s,%s,%s) ON CONFLICT (participation_id) DO NOTHING",
        (pid, part["id"], pool["id"], part["buyer_org_id"], path, part["quantity"] * pool["buyer_unit_price"], rt.settings.fee_bps, _order_name(conn, pool, part["quantity"]), now, now),
    )
    return one(conn, "SELECT * FROM payments WHERE participation_id = %s FOR UPDATE", (part["id"],))


# ---------- 결제창 경로 ----------


def prepare_checkout(rt: Runtime, actor: Actor, participation_id: object) -> dict[str, Any]:
    """구매자 화면이 결제창을 열 때 쓰는 값을 돌려준다. 금액은 서버가 정한다."""
    org_id = require_org(actor, "BUYER")
    require_human(actor, "결제창 결제")
    with rt.db.tx() as conn:
        _guard(conn, "checkout")
        peek = one(conn, "SELECT pool_id FROM participations WHERE id = %s AND buyer_org_id = %s", (participation_id, org_id))
        if peek is None:
            raise errors.not_found("참여")
        pool = pools.get(conn, peek["pool_id"], for_update=True)
        part = one(conn, "SELECT * FROM participations WHERE id = %s FOR UPDATE", (participation_id,))
        _payable(part, pool)
        pay = _ensure_row(conn, rt, part, pool, "CHECKOUT")
        if pay["status"] in ("REQUESTED", "UNKNOWN"):
            raise errors.conflict("payment_in_progress", "이 참여의 결제를 확인하고 있습니다. 잠시 뒤에 다시 보세요.")
        audit.record(conn, actor, "payment.checkout_prepared", "payment", pay["payment_id"], {"amount": pay["amount"]})
        config = _provider(rt).checkout_config()
        return {
            "payment_id": pay["payment_id"],
            "amount": pay["amount"],
            "order_name": pay["order_name"],
            "config": config,
            # 브라우저에서 PortOne.requestPayment(...)에 그대로 넘기는 값
            "request": {
                "storeId": config["store_id"], "channelKey": config["channel_key"], "paymentId": pay["payment_id"], "orderName": pay["order_name"],
                "totalAmount": pay["amount"], "currency": "CURRENCY_KRW", "payMethod": "CARD", "customer": {"customerId": str(org_id)},
            },
        }


# ---------- 조회로 확인하기 ----------


def _apply(conn: Conn, rt: Runtime, pay: dict[str, Any], part: dict[str, Any], pool: dict[str, Any], view: PaymentView) -> str:
    """결제사에서 조회한 사실을 우리 쪽 상태에 반영한다. 여러 번 불러도 결과가 같다."""
    now = clock.now()
    if pay["status"] in CAPTURED:
        if view.status in CAPTURED and view.cancelled != pay["cancelled_amount"]:
            for seen in hooks.handlers("payments.cancel_seen"):  # v6: 우리가 모르는 취소
                seen(conn, pay, view)
        return pay["status"]
    if view.status in CAPTURED:
        problem = ""
        if view.total != pay["amount"]:
            problem = f"AMOUNT_MISMATCH: 결제사 {view.total}원, 주문 {pay['amount']}원"
        elif part["status"] != "CONFIRMED" or pool["status"] != "LOCKED":
            problem = f"NOT_PAYABLE: 참여 {part['status']}, 공동구매 {pool['status']}"
        if problem:
            # 돈은 결제사에서 움직였는데 우리 주문과 맞지 않는다. 결제 완료로 치지 않고 사람에게 넘긴다.
            conn.execute("UPDATE payments SET status = 'MISMATCH', failure = %s, provider_tx_id = %s, updated_at = %s WHERE id = %s", (problem, view.transaction_id, now, pay["id"]))
            audit.record(conn, auth.SYSTEM, "payment.mismatch", "payment", pay["payment_id"], {"problem": problem, "provider_total": view.total})
            return "MISMATCH"
        conn.execute("UPDATE payments SET status = 'PAID', paid_at = %s, provider_tx_id = %s, failure = '', updated_at = %s WHERE id = %s", (now, view.transaction_id, now, pay["id"]))
        conn.execute("UPDATE participations SET status = 'PAID', updated_at = %s WHERE id = %s", (now, part["id"]))
        ledger.post(conn, ref=f"capture:{pay['payment_id']}", pool_id=pool["id"], participation_id=part["id"], payment_id=pay["payment_id"], entry_type="BUYER_CAPTURE", amount=pay["amount"], memo="구매자 결제")
        target = ledger.allocation(part["quantity"], pool["buyer_unit_price"], pool["seller_unit_price"], pay["fee_bps"])
        ledger.align(conn, pool_id=pool["id"], participation_id=part["id"], target=target, ref=f"alloc:{pay['payment_id']}", memo="결제액 배분")
        audit.record(conn, auth.SYSTEM, "payment.paid", "payment", pay["payment_id"], {"amount": pay["amount"], "path": pay["path"], "transaction_id": view.transaction_id})
        paid = {**pay, "status": "PAID"}
        for after in hooks.handlers("payments.paid"):
            after(conn, paid, part, pool)
        if view.cancelled:
            for seen in hooks.handlers("payments.cancel_seen"):
                seen(conn, paid, view)
        return "PAID"
    if view.status == "FAILED":
        conn.execute("UPDATE payments SET status = 'FAILED', failure = %s, updated_at = %s WHERE id = %s", (view.failure or "FAILED", now, pay["id"]))
        if pay["status"] != "FAILED":
            audit.record(conn, auth.SYSTEM, "payment.failed", "payment", pay["payment_id"], {"failure": view.failure})
        return "FAILED"
    if view.status in ("READY", "NOT_FOUND") and pay["status"] in ("UNKNOWN", "REQUESTED"):
        # 결제사에 결제된 흔적이 없다. 다시 시도해도 안전하다.
        conn.execute("UPDATE payments SET status = 'READY', updated_at = %s WHERE id = %s", (now, pay["id"]))
        audit.record(conn, auth.SYSTEM, "payment.resolved_not_paid", "payment", pay["payment_id"], {"was": pay["status"]})
        return "READY"
    return pay["status"]


def lookup(rt: Runtime, payment_id: str) -> PaymentView:
    try:
        return _provider(rt).get_payment(payment_id)
    except ProviderError as exc:
        if exc.code == "PAYMENT_NOT_FOUND":
            return PaymentView(payment_id, "NOT_FOUND")
        raise errors.MoaError("provider_unavailable", 503, f"결제사에 조회하지 못했습니다({exc.code}). 잠시 뒤에 다시 하세요.") from None


def confirm(rt: Runtime, payment_id: str, *, actor: Actor | None = None) -> dict[str, Any]:
    """결제 1건을 결제사에 조회해 상태를 맞춘다. 결제창에서 돌아온 직후, 웹훅, 대사, 시간 초과 뒤에 모두 이 함수를 쓴다."""
    with rt.db.tx() as conn:
        peek = one(conn, "SELECT participation_id, pool_id, buyer_org_id FROM payments WHERE payment_id = %s", (payment_id,))
    if peek is None or (actor is not None and not actor.is_operator and actor.kind != "system" and str(peek["buyer_org_id"]) != actor.org_id):
        raise errors.not_found("결제")
    view = lookup(rt, payment_id)  # 트랜잭션 밖에서 부른다
    with rt.db.tx() as conn:
        pool = pools.get(conn, peek["pool_id"], for_update=True)
        part = one(conn, "SELECT * FROM participations WHERE id = %s FOR UPDATE", (peek["participation_id"],))
        pay = one(conn, "SELECT * FROM payments WHERE payment_id = %s FOR UPDATE", (payment_id,))
        status = _apply(conn, rt, pay, part, pool, view)
        return {"payment": public(one(conn, "SELECT * FROM payments WHERE id = %s", (pay["id"],))), "status": status, "provider_status": view.status}


def public(pay: dict[str, Any]) -> dict[str, Any]:
    keys = ("payment_id", "participation_id", "pool_id", "path", "amount", "status", "cancelled_amount", "failure", "attempts", "created_at", "paid_at")
    return {k: pay[k] for k in keys}


def list_payments(conn: Conn, actor: Actor, *, pool_id: object | None = None) -> list[dict[str, Any]]:
    if actor.is_operator:
        rows = all_(conn, "SELECT * FROM payments WHERE (%s::uuid IS NULL OR pool_id = %s::uuid) ORDER BY created_at", (pool_id, pool_id))
    else:
        rows = all_(conn, "SELECT * FROM payments WHERE buyer_org_id = %s ORDER BY created_at", (require_org(actor, "BUYER"),))
    return [public(r) for r in rows]


# ---------- 빌링키 경로(정기 구매에만) ----------


def register_billing_key(rt: Runtime, actor: Actor, billing_key: str) -> dict[str, Any]:
    """구매자가 결제창에서 발급받은 빌링키를 등록한다. 결제사에 조회해 살아 있는 키인지 확인한 뒤 암호화해 저장한다."""
    org_id = require_org(actor, "BUYER")
    require_human(actor, "결제 수단 등록")
    if actor.role != "OWNER":
        raise errors.forbidden("owner_only", "결제 수단은 조직의 대표 계정만 등록할 수 있습니다.")
    if not isinstance(billing_key, str) or not 8 <= len(billing_key) <= 200:
        raise errors.invalid("빌링키의 모양이 맞지 않습니다.")
    try:
        info = _provider(rt).get_billing_key(billing_key)
    except ProviderError as exc:
        if exc.code == "BILLING_KEY_NOT_FOUND":
            raise errors.invalid("결제사에 없는 빌링키입니다.", code="billing_key_not_found") from None
        raise errors.MoaError("provider_unavailable", 503, f"결제사에 조회하지 못했습니다({exc.code}).") from None
    if info["status"] != "ISSUED":
        raise errors.invalid("쓸 수 없는 빌링키입니다.", code="billing_key_not_usable")
    now = clock.now()
    with rt.db.tx() as conn:
        conn.execute("UPDATE billing_keys SET status = 'DELETED', deleted_at = %s WHERE buyer_org_id = %s AND status = 'ACTIVE'", (now, org_id))
        row = one(
            conn,
            "INSERT INTO billing_keys (buyer_org_id, key_cipher, key_hint, created_by, created_at) VALUES (%s,%s,%s,%s,%s) RETURNING id, key_hint, status, created_at",
            (org_id, crypto.seal(rt.settings.data_key, billing_key), billing_key[-4:], actor.id, now),
        )
        audit.record(conn, actor, "billing_key.register", "billing_key", row["id"], {"hint": row["key_hint"]})
        return row


def list_billing_keys(conn: Conn, actor: Actor) -> list[dict[str, Any]]:
    return all_(conn, "SELECT id, key_hint, status, created_at, deleted_at FROM billing_keys WHERE buyer_org_id = %s ORDER BY created_at DESC", (require_org(actor, "BUYER"),))


def delete_billing_key(conn: Conn, actor: Actor, key_id: object) -> None:
    org_id = require_org(actor, "BUYER")
    require_human(actor, "결제 수단 삭제")
    done = one(conn, "UPDATE billing_keys SET status = 'DELETED', deleted_at = %s WHERE id = %s AND buyer_org_id = %s AND status = 'ACTIVE' RETURNING id", (clock.now(), key_id, org_id))
    if done is None:
        raise errors.not_found("결제 수단")
    audit.record(conn, actor, "billing_key.delete", "billing_key", key_id)


def charge(rt: Runtime, actor: Actor, participation_id: object) -> dict[str, Any]:
    """정기 구매의 참여를 등록된 빌링키로 결제한다. 부르는 쪽: 시스템(재주문 일정), 운영자, 구매자 조직의 사람."""
    if actor.is_agent:
        raise errors.forbidden("human_only", "에이전트는 결제를 실행할 수 없습니다. 결제는 위임 검사를 지난 뒤 플랫폼이 실행합니다.")
    with rt.db.tx() as conn:
        peek = one(conn, "SELECT pa.pool_id, pa.buyer_org_id, p.sku_id FROM participations pa JOIN pools p ON p.id = pa.pool_id WHERE pa.id = %s", (participation_id,))
        if peek is None or (actor.kind == "user" and not actor.is_operator and str(peek["buyer_org_id"]) != actor.org_id):
            raise errors.not_found("참여")
        _guard(conn, "charge")
        # 잠금 순서: 위임장 → 풀 → 참여 → 결제
        mandate_row = mandates.active_for_update(conn, str(peek["buyer_org_id"]), peek["sku_id"])
        pool = pools.get(conn, peek["pool_id"], for_update=True)
        part = one(conn, "SELECT * FROM participations WHERE id = %s FOR UPDATE", (participation_id,))
        existing = one(conn, "SELECT * FROM payments WHERE participation_id = %s FOR UPDATE", (participation_id,))
        if existing and existing["status"] in CAPTURED:
            return {"payment": public(existing), "status": existing["status"], "already": True}
        _payable(part, pool)
        if part["joined_via"] != "REORDER":
            raise errors.conflict("not_recurring", "빌링키 결제는 정기 구매에만 씁니다. 1회 구매는 결제창에서 결제합니다.")
        if mandate_row is None:
            raise errors.forbidden("mandate_denied", "위임장이 끊겼습니다. 자동 결제를 하지 않습니다.")
        decision = pools.decide(conn, mandate_row, unit_price=pool["buyer_unit_price"], quantity=part["quantity"], now=clock.now(), exclude_participation=part["id"])
        if decision.outcome == "DENY":
            raise errors.forbidden("mandate_denied", "위임장이 끊겼거나 만료됐습니다. 자동 결제를 하지 않습니다.")
        if decision.outcome == "NEEDS_APPROVAL":
            approved = one(conn, "SELECT 1 FROM approval_requests WHERE participation_id = %s AND stage = 'LOCK' AND status = 'APPROVED'", (part["id"],))
            if approved is None:
                raise errors.conflict("needs_approval", "위임 범위를 넘는 결제입니다. 주인의 승인이 필요합니다.", reasons=list(decision.reasons))
        key_row = one(conn, "SELECT * FROM billing_keys WHERE buyer_org_id = %s AND status = 'ACTIVE'", (part["buyer_org_id"],))
        if key_row is None:
            raise errors.conflict("no_billing_key", "등록된 결제 수단이 없습니다.")
        pay = _ensure_row(conn, rt, part, pool, "BILLING_KEY")
        if pay["status"] == "REQUESTED":
            raise errors.conflict("payment_in_progress", "이 참여의 결제가 진행 중입니다.")
        if pay["status"] == "UNKNOWN":
            raise errors.conflict("outcome_unknown", "앞선 결제 요청의 결과를 아직 모릅니다. 다시 결제하지 않고 조회로 확인합니다.", payment_id=pay["payment_id"])
        if pay["status"] == "MISMATCH":
            raise errors.conflict("payment_mismatch", "금액이 맞지 않는 결제가 있습니다. 운영자가 확인해야 합니다.")
        conn.execute("UPDATE payments SET status = 'REQUESTED', path = 'BILLING_KEY', attempts = attempts + 1, updated_at = %s WHERE id = %s", (clock.now(), pay["id"]))
        audit.record(conn, actor, "payment.charge_requested", "payment", pay["payment_id"], {"amount": pay["amount"], "attempt": pay["attempts"] + 1})
        billing_key = crypto.unseal(rt.settings.data_key, key_row["key_cipher"])
        request = dict(payment_id=pay["payment_id"], billing_key=billing_key, order_name=pay["order_name"], amount=pay["amount"], customer_id=str(part["buyer_org_id"]))

    # 여기부터는 트랜잭션 밖이다. 결제사가 느려도 DB의 잠금을 붙잡지 않는다.
    try:
        _provider(rt).pay_with_billing_key(**request)
    except ProviderError as exc:
        if exc.code == "ALREADY_PAID":
            return confirm(rt, request["payment_id"])
        if exc.outcome_unknown:
            _set_status(rt, request["payment_id"], "UNKNOWN", exc.code)
            try:
                return confirm(rt, request["payment_id"])  # 한 번 조회해 본다. 실패하면 UNKNOWN으로 남고 대사가 이어받는다.
            except errors.MoaError:
                raise errors.MoaError("outcome_unknown", 504, "결제사의 응답을 받지 못했습니다. 결과를 모르는 상태로 두고, 조회로 확인합니다.", payment_id=request["payment_id"]) from None
        _set_status(rt, request["payment_id"], "FAILED", f"{exc.code}: {exc.message}"[:200])
        raise errors.MoaError("payment_failed", 402, f"결제가 거절됐습니다({exc.code}).", payment_id=request["payment_id"]) from None
    except BaseException:
        _set_status(rt, request["payment_id"], "UNKNOWN", "INTERNAL")
        raise
    return confirm(rt, request["payment_id"])


def _set_status(rt: Runtime, payment_id: str, status: str, failure: str) -> None:
    with rt.db.tx() as conn:
        done = one(conn, "UPDATE payments SET status = %s, failure = %s, updated_at = %s WHERE payment_id = %s AND status = 'REQUESTED' RETURNING id", (status, failure, clock.now(), payment_id))
        if done:
            audit.record(conn, auth.SYSTEM, f"payment.{status.lower()}", "payment", payment_id, {"failure": failure})


# ---------- 웹훅 ----------


def handle_webhook(rt: Runtime, raw_body: str, headers: Mapping[str, str]) -> dict[str, Any]:
    """포트원 웹훅. 서명을 확인하고, 중복을 거르고, 결제 번호로 조회해서 상태를 맞춘다."""
    try:
        event = _provider(rt).verify_webhook(raw_body, headers)
    except WebhookRejected as exc:
        with rt.db.tx() as conn:
            audit.record(conn, auth.SYSTEM, "webhook.rejected", "webhook", str(headers.get("webhook-id", ""))[:80], {"reason": exc.reason})
        raise errors.MoaError("webhook_rejected", 401, "웹훅의 서명이나 시각이 맞지 않습니다.") from None
    with rt.db.tx() as conn:
        first = one(conn, "INSERT INTO webhook_events (webhook_id, type, payment_id, received_at) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING webhook_id", (event.webhook_id, event.type, event.payment_id, clock.now()))
        if first is None:
            return {"status": "duplicate"}
        known = event.payment_id and one(conn, "SELECT 1 FROM payments WHERE payment_id = %s", (event.payment_id,))
    outcome = "IGNORED"
    if event.payment_id and not known:
        outcome = "UNKNOWN_PAYMENT"  # 우리가 만든 적 없는 결제 번호. 대사가 본다.
    elif event.payment_id:
        try:
            outcome = confirm(rt, event.payment_id)["status"]
        except errors.MoaError:
            # 조회에 실패했다. 기록을 지워 결제사의 재전송을 다시 처리할 수 있게 한다.
            with rt.db.tx() as conn:
                conn.execute("DELETE FROM webhook_events WHERE webhook_id = %s", (event.webhook_id,))
            raise
    with rt.db.tx() as conn:
        conn.execute("UPDATE webhook_events SET outcome = %s WHERE webhook_id = %s", (outcome, event.webhook_id))
    return {"status": "ok", "outcome": outcome}


# ---------- 실행 환경에 결제사 연결 ----------


def make_provider(settings: Any) -> Any:
    """설정에 따라 결제사를 만든다. fake면 127.0.0.1에 가짜 포트원 서버를 띄우고, 같은 어댑터를 그쪽으로 연결한다."""
    from moa.payments.portone import PortOneProvider

    if settings.payment_provider == "portone":
        missing = settings.portone_missing()
        if missing:
            raise RuntimeError("포트원 연결에 필요한 값이 없습니다: " + ", ".join(missing) + ". docs/portone-setup.md를 보세요.")
        return PortOneProvider(api_secret=settings.portone_api_secret, store_id=settings.portone_store_id, channel_key=settings.portone_channel_key, webhook_secret=settings.portone_webhook_secret, base_url=settings.portone_api_base)
    if settings.payment_provider != "fake":
        raise RuntimeError("PAYMENT_PROVIDER는 fake 또는 portone이어야 합니다.")
    if settings.is_production:
        raise RuntimeError("운영 환경에서는 가짜 결제사를 쓸 수 없습니다.")
    from moa.payments.fake_portone import FakePortOneServer

    server = FakePortOneServer(webhook_secret=settings.fake_webhook_secret).start()
    provider = server.provider(timeout_seconds=5.0)
    provider.fake_server = server
    return provider


hooks.register("runtime.provider", make_provider)
