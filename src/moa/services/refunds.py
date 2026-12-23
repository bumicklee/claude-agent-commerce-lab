"""v6: 환불(전액, 수량, 금액)과 분쟁.

- 환불 합계는 결제액을 넘을 수 없다. 3곳에서 막는다: 여기의 계산, DB의 CHECK, 결제사의 취소 가능 금액 검증.
- 결제 1건에 진행 중인 환불은 1개뿐이다(DB의 부분 유일 인덱스). 동시에 2건이 들어오면 1건만 간다.
- 결제사를 부르는 동안에는 트랜잭션을 열어 두지 않는다. 응답을 못 받으면 조회로 확인한다.
- 환불이 확인되면 같은 트랜잭션에서 원장에 환불 줄을 적고, 배분(공급자 몫, 수수료, 차익)을 다시 맞춘다.
"""

from __future__ import annotations

from typing import Any

from moa import auth, clock, errors, hooks
from moa.auth import Actor, require_human, require_operator, require_org
from moa.db.core import Conn, all_, is_unique_violation, one
from moa.payments.provider import ProviderError
from moa.runtime import Runtime
from moa.services import audit, ledger, payments, pools, safety, settlement

REFUNDABLE_POOL = ("LOCKED", "ORDERED", "FULFILLING", "CANCELLED")
VOIDED = "VOIDED_MISMATCH"  # 금액이 맞지 않아 결제사에서 모두 취소한 결제의 표시


def _plan(part: dict[str, Any], pool: dict[str, Any], pay: dict[str, Any], kind: str, quantity: int | None, amount: int | None) -> tuple[int, int | None]:
    """환불 금액과 수량을 정한다."""
    left = pay["amount"] - pay["cancelled_amount"]
    if kind == "FULL":
        return left, None
    if kind == "QUANTITY":
        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
            raise errors.invalid("환불할 수량은 1 이상의 정수여야 합니다.")
        if quantity >= part["quantity"]:
            raise errors.invalid("전부를 돌려줄 때는 전액 환불(FULL)을 쓰세요.")
        return quantity * pool["buyer_unit_price"], quantity
    if kind == "AMOUNT":
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise errors.invalid("환불할 금액은 1원 이상의 정수여야 합니다.")
        return amount, None
    raise errors.invalid("환불 종류는 FULL, QUANTITY, AMOUNT 가운데 하나여야 합니다.")


def request_refund(rt: Runtime, actor: Actor, participation_id: object, *, kind: str, reason: str, cancel_key: str, quantity: int | None = None, amount: int | None = None) -> dict[str, Any]:
    """환불한다. cancel_key가 같으면 같은 환불이다(다시 불러도 돈은 1번만 돌아간다)."""
    if actor.is_agent:
        raise errors.forbidden("human_only", "에이전트는 환불을 실행할 수 없습니다.")
    if not reason.strip():
        raise errors.invalid("환불 이유를 적어야 합니다.")
    if not cancel_key or len(cancel_key) > 200:
        raise errors.invalid("환불 키가 필요합니다.")
    try:
        with rt.db.tx() as conn:
            peek = one(conn, "SELECT pool_id, buyer_org_id FROM participations WHERE id = %s", (participation_id,))
            mine = peek is not None and actor.kind == "user" and str(peek["buyer_org_id"]) == actor.org_id
            if peek is None or not (actor.is_operator or actor.kind == "system" or mine):
                raise errors.not_found("참여")
            if not actor.is_operator and actor.kind != "system":
                safety.require_off(conn, "환불 요청")
            pool = pools.get(conn, peek["pool_id"], for_update=True)
            part = one(conn, "SELECT * FROM participations WHERE id = %s FOR UPDATE", (participation_id,))
            pay = one(conn, "SELECT * FROM payments WHERE participation_id = %s FOR UPDATE", (participation_id,))
            same = one(conn, "SELECT * FROM refunds WHERE cancel_key = %s", (cancel_key,))
            if same is not None:
                if (str(same["participation_id"]), same["kind"], same["quantity"]) != (str(participation_id), kind, quantity if kind == "QUANTITY" else None) or (kind == "AMOUNT" and same["amount"] != amount):
                    raise errors.conflict("cancel_key_reused", "같은 환불 키로 다른 환불 요청이 왔습니다.")
                if same["status"] in ("SUCCEEDED", "FAILED"):
                    return {"refund": same, "replayed": True}
                raise errors.conflict("refund_in_progress", "이 환불을 처리하고 있습니다.", refund_id=str(same["id"]))
            if pay is None or pay["status"] not in ("PAID", "PARTIAL_CANCELLED"):
                raise errors.conflict("not_refundable", "결제된 참여만 환불할 수 있습니다.")
            if pool["status"] not in REFUNDABLE_POOL:
                raise errors.conflict("not_refundable", "이 단계의 공동구매는 환불할 수 없습니다.")
            if mine and not actor.is_operator:
                # 구매자가 스스로 할 수 있는 것은 주문이 들어가기 전의 전액 취소뿐이다. 그 뒤는 분쟁 절차로 간다.
                require_human(actor, "환불 요청")
                if kind != "FULL" or pool["status"] != "LOCKED":
                    raise errors.forbidden("operator_only", "주문이 들어간 뒤의 환불과 부분 환불은 분쟁을 열어 운영자에게 요청하세요.")
            item = one(conn, "SELECT status FROM settlement_items WHERE participation_id = %s FOR UPDATE", (participation_id,))
            if item and item["status"] in ("APPROVED", "PAID"):
                raise errors.conflict("already_settled", "공급자 정산이 승인됐거나 끝난 참여입니다. 지급을 멈춘 뒤에 환불하세요.")
            money, qty = _plan(part, pool, pay, kind, quantity, amount)
            left = pay["amount"] - pay["cancelled_amount"]
            if money > left:
                raise errors.conflict("over_refund", f"환불할 수 있는 금액은 {left:,}원까지입니다.", refundable=left)
            if kind == "AMOUNT":
                payable = sum(ledger.sums(conn, participation_id=participation_id)[k] for k in ledger.ALLOCATION_TYPES)
                if money > payable:
                    raise errors.conflict("over_refund", "배분된 금액보다 많이 환불할 수 없습니다.", refundable=payable)
            now = clock.now()
            refund = one(
                conn,
                "INSERT INTO refunds (cancel_key, payment_id, participation_id, pool_id, kind, quantity, amount, reason, status, requested_by_kind, requested_by_id, created_at, updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'REQUESTED',%s,%s,%s,%s) RETURNING *",
                (cancel_key, pay["payment_id"], participation_id, pool["id"], kind, qty, money, reason.strip(), actor.kind, actor.id, now, now),
            )
            audit.record(conn, actor, "refund.requested", "refund", refund["id"], {"payment_id": pay["payment_id"], "kind": kind, "amount": money})
            call = dict(payment_id=pay["payment_id"], amount=money, reason=reason.strip()[:100], current_cancellable_amount=left)
    except Exception as exc:
        if is_unique_violation(exc):
            # 같은 결제의 다른 환불이 동시에 들어와 먼저 자리를 잡았다.
            raise errors.conflict("refund_in_progress", "이 결제의 다른 환불을 처리하고 있습니다. 끝난 뒤에 다시 하세요.") from None
        raise

    # 트랜잭션 밖에서 결제사를 부른다.
    try:
        answer = payments._provider(rt).cancel_payment(**call)
    except ProviderError as exc:
        if exc.outcome_unknown:
            _mark(rt, refund["id"], "UNKNOWN", exc.code)
            return resolve(rt, refund["id"])
        _mark(rt, refund["id"], "FAILED", f"{exc.code}: {exc.message}"[:200])
        raise errors.MoaError("refund_failed", 502, f"결제사가 취소를 거절했습니다({exc.code}).", refund_id=str(refund["id"])) from None
    except BaseException:
        _mark(rt, refund["id"], "UNKNOWN", "INTERNAL")
        raise
    return _succeed(rt, refund["id"], answer.get("cancellation_id", ""))


def _mark(rt: Runtime, refund_id: object, status: str, failure: str) -> None:
    with rt.db.tx() as conn:
        done = one(conn, "UPDATE refunds SET status = %s, failure = %s, updated_at = %s WHERE id = %s AND status IN ('REQUESTED', 'UNKNOWN') RETURNING id", (status, failure, clock.now(), refund_id))
        if done:
            audit.record(conn, auth.SYSTEM, f"refund.{status.lower()}", "refund", refund_id, {"failure": failure})


def _succeed(rt: Runtime, refund_id: object, provider_cancel_id: str) -> dict[str, Any]:
    """환불이 결제사에서 끝난 것을 우리 쪽에 반영한다. 여러 번 불러도 결과가 같다."""
    with rt.db.tx() as conn:
        peek = one(conn, "SELECT pool_id, participation_id FROM refunds WHERE id = %s", (refund_id,))
        pool = pools.get(conn, peek["pool_id"], for_update=True)
        part = one(conn, "SELECT * FROM participations WHERE id = %s FOR UPDATE", (peek["participation_id"],))
        pay = one(conn, "SELECT * FROM payments WHERE participation_id = %s FOR UPDATE", (part["id"],))
        refund = one(conn, "SELECT * FROM refunds WHERE id = %s FOR UPDATE", (refund_id,))
        if refund["status"] == "SUCCEEDED":
            return {"refund": refund, "replayed": True}
        now = clock.now()
        cancelled = pay["cancelled_amount"] + refund["amount"]
        status = "CANCELLED" if cancelled == pay["amount"] else "PARTIAL_CANCELLED"
        conn.execute("UPDATE payments SET cancelled_amount = %s, status = %s, updated_at = %s WHERE id = %s", (cancelled, status, now, pay["id"]))
        ledger.post(conn, ref=f"refund:{refund_id}", pool_id=pool["id"], participation_id=part["id"], payment_id=pay["payment_id"], entry_type="BUYER_REFUND", amount=refund["amount"], memo=refund["reason"])
        current = {k: v for k, v in ledger.sums(conn, participation_id=part["id"]).items() if k in ledger.ALLOCATION_TYPES}
        if status == "CANCELLED":
            target = {k: 0 for k in ledger.ALLOCATION_TYPES}
            conn.execute("UPDATE participations SET status = 'REFUNDED', updated_at = %s WHERE id = %s", (now, part["id"]))
            if pool["status"] != "CANCELLED":
                conn.execute("UPDATE pools SET current_quantity = GREATEST(current_quantity - %s, 0), updated_at = %s WHERE id = %s", (part["quantity"], now, pool["id"]))
            settlement.void(conn, part["id"])
        elif refund["kind"] == "QUANTITY":
            remaining = part["quantity"] - refund["quantity"]
            target = ledger.allocation(remaining, pool["buyer_unit_price"], pool["seller_unit_price"], pay["fee_bps"])
            # 앞서 금액 환불(보상)이 있었다면 그만큼은 그대로 빼 둔다.
            earlier = pay["amount"] - cancelled - remaining * pool["buyer_unit_price"]
            if earlier < 0:
                target = ledger.reduce(target, -earlier)
            conn.execute("UPDATE participations SET quantity = %s, updated_at = %s WHERE id = %s", (remaining, now, part["id"]))
            conn.execute("UPDATE pools SET current_quantity = GREATEST(current_quantity - %s, 0), updated_at = %s WHERE id = %s", (refund["quantity"], now, pool["id"]))
        else:
            target = ledger.reduce(current, refund["amount"])
        ledger.align(conn, pool_id=pool["id"], participation_id=part["id"], target=target, ref=f"refund-alloc:{refund_id}", memo="환불에 따른 배분 조정")
        row = one(conn, "UPDATE refunds SET status = 'SUCCEEDED', provider_cancel_id = %s, failure = '', updated_at = %s WHERE id = %s RETURNING *", (provider_cancel_id, now, refund_id))
        audit.record(conn, auth.SYSTEM, "refund.succeeded", "refund", refund_id, {"payment_id": pay["payment_id"], "amount": refund["amount"], "payment_status": status})
        for after in hooks.handlers("refunds.succeeded"):
            after(conn, row, part, pool)
        return {"refund": row, "replayed": False}


def resolve(rt: Runtime, refund_id: object) -> dict[str, Any]:
    """결과를 모르는 환불을 결제사 조회로 확정한다."""
    with rt.db.tx() as conn:
        refund = one(conn, "SELECT * FROM refunds WHERE id = %s", (refund_id,))
        if refund is None:
            raise errors.not_found("환불")
        pay = one(conn, "SELECT * FROM payments WHERE payment_id = %s", (refund["payment_id"],))
    if refund["status"] in ("SUCCEEDED", "FAILED"):
        return {"refund": refund, "replayed": True}
    try:
        view = payments.lookup(rt, refund["payment_id"])
    except errors.MoaError:
        return {"refund": refund, "replayed": False, "unresolved": True}
    if view.cancelled == pay["cancelled_amount"] + refund["amount"]:
        return _succeed(rt, refund_id, "")
    if view.cancelled == pay["cancelled_amount"]:
        _mark(rt, refund_id, "FAILED", "NOT_CANCELLED_AT_PROVIDER")
        with rt.db.tx() as conn:
            return {"refund": one(conn, "SELECT * FROM refunds WHERE id = %s", (refund_id,)), "replayed": False}
    return {"refund": refund, "replayed": False, "unresolved": True}  # 금액이 설명되지 않는다. 대사가 보류로 잡는다.


def list_refunds(conn: Conn, actor: Actor, *, pool_id: object | None = None) -> list[dict[str, Any]]:
    if actor.is_operator:
        return all_(conn, "SELECT * FROM refunds WHERE (%s::uuid IS NULL OR pool_id = %s::uuid) ORDER BY created_at", (pool_id, pool_id))
    org_id = require_org(actor, "BUYER")
    return all_(conn, "SELECT r.* FROM refunds r JOIN participations pa ON pa.id = r.participation_id WHERE pa.buyer_org_id = %s ORDER BY r.created_at", (org_id,))


def cancel_locked_pool(rt: Runtime, actor: Actor, pool_id: object, *, reason: str) -> dict[str, Any]:
    """조건이 확정된 뒤(출고 전)의 공동구매를 취소한다. 결제된 참여는 모두 전액 환불한다."""
    require_operator(actor)
    if not reason.strip():
        raise errors.invalid("취소 이유를 적어야 합니다.")
    with rt.db.tx() as conn:
        pool = pools.get(conn, pool_id, for_update=True)
        if pool["status"] not in ("LOCKED", "ORDERED"):
            raise errors.conflict("bad_status", "확정됐거나 주문된(출고 전) 공동구매만 이 방법으로 취소할 수 있습니다.")
        now = clock.now()
        conn.execute("UPDATE participations SET status = 'EXCLUDED', updated_at = %s WHERE pool_id = %s AND status IN ('CONFIRMED', 'PENDING_APPROVAL')", (now, pool_id))
        conn.execute("UPDATE approval_requests SET status = 'EXPIRED', note = '공동구매가 취소됨' WHERE status = 'PENDING' AND participation_id IN (SELECT id FROM participations WHERE pool_id = %s)", (pool_id,))
        conn.execute("UPDATE pools SET status = 'CANCELLED', updated_at = %s WHERE id = %s", (now, pool_id))
        audit.record(conn, actor, "pool.cancel_after_lock", "pool", pool_id, {"reason": reason.strip()})
        paid = all_(conn, "SELECT id FROM participations WHERE pool_id = %s AND status = 'PAID' ORDER BY created_at, id", (pool_id,))
    results = {"refunded": 0, "failed": []}
    for part in paid:
        try:
            out = request_refund(rt, actor, part["id"], kind="FULL", reason=f"공동구매 취소: {reason.strip()}", cancel_key=f"pool-cancel:{pool_id}:{part['id']}")
            if out["refund"]["status"] == "SUCCEEDED":
                results["refunded"] += 1
            else:
                results["failed"].append(str(part["id"]))
        except errors.MoaError as exc:
            results["failed"].append(f"{part['id']}: {exc.code}")
    return results


# ---------- 분쟁 ----------


def void_mismatch(rt: Runtime, actor: Actor, payment_id: str, *, reason: str) -> dict[str, Any]:
    """주문과 금액이 맞지 않는 결제(MISMATCH)를 정리한다: 결제사에서 받은 돈을 모두 돌려주고 그 참여를 제외한다.

    이 결제는 원장에 적힌 적이 없다. 그래서 원장은 건드리지 않고, 결제사 쪽 돈만 0으로 만든다.
    여러 번 불러도 결과가 같다. 결제사의 지금 상태를 조회해서 남은 금액만 취소한다.
    """
    require_operator(actor)
    require_human(actor, "금액이 맞지 않는 결제의 정리")
    if not reason.strip():
        raise errors.invalid("이유를 적어야 합니다.")
    with rt.db.tx() as conn:
        pay = one(conn, "SELECT * FROM payments WHERE payment_id = %s", (payment_id,))
    if pay is None:
        raise errors.not_found("결제")
    if pay["status"] != "MISMATCH":
        raise errors.conflict("bad_status", "금액이 맞지 않는 결제(MISMATCH)만 이 방법으로 정리합니다.")
    view = payments.lookup(rt, payment_id)  # 트랜잭션 밖
    left = max(0, view.total - view.cancelled) if view.status in ("PAID", "PARTIAL_CANCELLED") else 0
    if left:
        try:
            rt.provider.cancel_payment(payment_id=payment_id, amount=left, reason=reason.strip(), current_cancellable_amount=left)
        except ProviderError as exc:
            raise errors.MoaError("provider_unavailable", 503, f"결제사에서 취소하지 못했습니다({exc.code}). 다시 실행하면 남은 금액만 취소합니다.") from None
    with rt.db.tx() as conn:
        pools.get(conn, pay["pool_id"], for_update=True)
        part = one(conn, "SELECT * FROM participations WHERE id = %s FOR UPDATE", (pay["participation_id"],))
        row = one(conn, "SELECT * FROM payments WHERE payment_id = %s FOR UPDATE", (payment_id,))
        if row["status"] != "MISMATCH":
            return {"payment": payments.public(row), "returned": 0, "replayed": True}
        now = clock.now()
        row = one(conn, "UPDATE payments SET status = 'FAILED', failure = %s, updated_at = %s WHERE id = %s RETURNING *", (f"{VOIDED}: 결제사에서 {view.total}원을 모두 취소함", now, row["id"]))
        if part["status"] in ("CONFIRMED", "PENDING_APPROVAL"):
            conn.execute("UPDATE participations SET status = 'EXCLUDED', updated_at = %s WHERE id = %s", (now, part["id"]))
        conn.execute(
            "UPDATE recon_anomalies SET status = 'RESOLVED', resolved_by = %s, resolved_at = %s, note = %s WHERE payment_id = %s AND status = 'OPEN' AND code = 'REC-03'",
            (actor.id, now, f"결제사 금액을 모두 취소함: {reason.strip()}", payment_id),
        )
        audit.record(conn, actor, "payment.mismatch_voided", "payment", payment_id, {"returned": left, "provider_total": view.total, "reason": reason.strip()})
        return {"payment": payments.public(row), "returned": left, "replayed": False}


def open_dispute(conn: Conn, actor: Actor, participation_id: object, *, reason: str) -> dict[str, Any]:
    """구매자가 분쟁을 연다. 그 참여의 공급자 정산이 보류된다."""
    org_id = require_org(actor, "BUYER")
    require_human(actor, "분쟁 열기")
    if not reason.strip():
        raise errors.invalid("분쟁의 이유를 적어야 합니다.")
    peek = one(conn, "SELECT pool_id FROM participations WHERE id = %s AND buyer_org_id = %s", (participation_id, org_id))
    if peek is None:
        raise errors.not_found("참여")
    pool = pools.get(conn, peek["pool_id"], for_update=True)
    part = one(conn, "SELECT * FROM participations WHERE id = %s FOR UPDATE", (participation_id,))
    if part["status"] not in ("PAID", "RECEIVED"):
        raise errors.conflict("bad_status", "결제된 참여에만 분쟁을 열 수 있습니다.")
    if one(conn, "SELECT 1 FROM disputes WHERE participation_id = %s AND status = 'OPEN'", (participation_id,)):
        raise errors.conflict("dispute_exists", "이미 열려 있는 분쟁이 있습니다.")
    if not settlement.hold(conn, participation_id, "DISPUTE"):
        raise errors.conflict("already_settled", "이미 공급자에게 정산이 승인됐거나 지급된 참여입니다. 운영자에게 직접 문의하세요.")
    row = one(conn, "INSERT INTO disputes (participation_id, pool_id, reason, opened_by, opened_at) VALUES (%s,%s,%s,%s,%s) RETURNING *", (participation_id, pool["id"], reason.strip(), actor.id, clock.now()))
    audit.record(conn, actor, "dispute.open", "dispute", row["id"], {"participation_id": str(participation_id)})
    return row


def resolve_dispute(rt: Runtime, actor: Actor, dispute_id: object, *, outcome: str, note: str, amount: int | None = None) -> dict[str, Any]:
    """운영자가 분쟁을 끝낸다. outcome: REFUND_FULL | REFUND_AMOUNT | REJECT"""
    require_operator(actor)
    require_human(actor, "분쟁 처리")
    if not note.strip():
        raise errors.invalid("처리 내용을 적어야 합니다.")
    if outcome not in ("REFUND_FULL", "REFUND_AMOUNT", "REJECT"):
        raise errors.invalid("처리 결과는 REFUND_FULL, REFUND_AMOUNT, REJECT 가운데 하나여야 합니다.")
    with rt.db.tx() as conn:
        dispute = one(conn, "SELECT * FROM disputes WHERE id = %s", (dispute_id,))
        if dispute is None:
            raise errors.not_found("분쟁")
        if dispute["status"] != "OPEN":
            raise errors.conflict("already_decided", "이미 처리된 분쟁입니다.")
    refund_id = None
    if outcome != "REJECT":
        out = request_refund(
            rt, actor, dispute["participation_id"], kind="FULL" if outcome == "REFUND_FULL" else "AMOUNT", amount=amount if outcome == "REFUND_AMOUNT" else None,
            reason=f"분쟁 처리: {note.strip()}", cancel_key=f"dispute:{dispute_id}",
        )
        if out["refund"]["status"] != "SUCCEEDED":
            raise errors.MoaError("refund_failed", 502, "환불이 끝나지 않았습니다. 분쟁은 열린 채로 둡니다.", refund_status=out["refund"]["status"])
        refund_id = out["refund"]["id"]
    with rt.db.tx() as conn:
        pools.get(conn, dispute["pool_id"], for_update=True)
        one(conn, "SELECT id FROM participations WHERE id = %s FOR UPDATE", (dispute["participation_id"],))
        locked = one(conn, "SELECT * FROM disputes WHERE id = %s FOR UPDATE", (dispute_id,))
        if locked["status"] != "OPEN":
            raise errors.conflict("already_decided", "이미 처리된 분쟁입니다.")
        row = one(
            conn,
            "UPDATE disputes SET status = %s, resolved_by = %s, resolved_at = %s, resolution_note = %s, refund_id = %s WHERE id = %s RETURNING *",
            ("REJECTED" if outcome == "REJECT" else "REFUNDED", actor.id, clock.now(), note.strip(), refund_id, dispute_id),
        )
        settlement.release_hold(conn, dispute["participation_id"])  # 전액 환불이면 항목은 이미 VOID다
        audit.record(conn, actor, "dispute.resolve", "dispute", dispute_id, {"outcome": outcome, "refund_id": str(refund_id) if refund_id else None})
        return row


def list_disputes(conn: Conn, actor: Actor, *, status: str | None = "OPEN") -> list[dict[str, Any]]:
    if actor.is_operator:
        return all_(conn, "SELECT * FROM disputes WHERE (%s::text IS NULL OR status = %s) ORDER BY opened_at", (status, status))
    org_id = require_org(actor, "BUYER")
    return all_(conn, "SELECT d.* FROM disputes d JOIN participations pa ON pa.id = d.participation_id WHERE pa.buyer_org_id = %s ORDER BY d.opened_at", (org_id,))
