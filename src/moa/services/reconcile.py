"""v6: 대사. 우리 원장과 결제사의 조회 결과를 맞춰 본다.

웹훅은 빠질 수 있고, 응답은 못 받을 수 있고, 사람은 실수한다. 대사는 그 틈을 주기적으로 찾아낸다.
불일치마다 정해진 처리가 있다. 스스로 고쳐도 되는 것만 고치고, 나머지는 멈추고 사람에게 알린다.

| 코드   | 불일치                                         | 처리                                   |
|--------|------------------------------------------------|----------------------------------------|
| REC-01 | 결제사는 결제 완료, 우리는 아직 아님(웹훅 유실) | 조회 결과로 복구(RECOVERED)            |
| REC-02 | 우리는 결과를 모름, 결제사에는 결제 없음        | 다시 결제할 수 있게 되돌림(RECOVERED)  |
| REC-03 | 금액이 다름                                    | 고치지 않음. 정산 보류(HELD)           |
| REC-04 | 우리는 결제 완료, 결제사에는 결제 없음          | 고치지 않음. 정산 보류(HELD)           |
| REC-05 | 취소 금액이 다름                               | 결과를 모르던 환불이면 복구, 아니면 보류 |
| REC-06 | 결제 행과 원장의 합이 다름                     | 고치지 않음. 정산 보류(HELD)           |
| REC-07 | 원장의 항등식이 깨짐                           | 긴급 정지(KILL_SWITCH)                 |
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from psycopg.types.json import Jsonb

from moa import auth, clock, errors, hooks
from moa.auth import Actor, require_human, require_operator
from moa.db.core import Conn, all_, one
from moa.payments.provider import PaymentView
from moa.runtime import Runtime
from moa.services import audit, ledger, payments, pools, refunds, safety, settlement

CODES = {
    "REC-01": "결제사는 결제 완료인데 우리 기록은 아직 아님",
    "REC-02": "결과를 모르던 결제가 결제사에 없음",
    "REC-03": "결제 금액이 다름",
    "REC-04": "우리 기록은 결제 완료인데 결제사에는 없음",
    "REC-05": "취소 금액이 다름",
    "REC-06": "결제 행과 원장의 합이 다름",
    "REC-07": "원장의 항등식이 깨짐",
}
STUCK_AFTER = timedelta(minutes=2)
CAPTURED = ("PAID", "PARTIAL_CANCELLED", "CANCELLED")


def _report(conn: Conn, run_id: int, code: str, action: str, *, payment_id: str = "", pool_id: object | None = None, detail: dict[str, Any] | None = None) -> None:
    conn.execute(
        "INSERT INTO recon_anomalies (run_id, code, payment_id, pool_id, detail, action, status, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (run_id, code, payment_id, pool_id, Jsonb(detail or {}), action, "RESOLVED" if action == "RECOVERED" else "OPEN", clock.now()),
    )
    audit.record(conn, auth.SYSTEM, "recon.anomaly", "payment" if payment_id else "pool", payment_id or str(pool_id), {"code": code, "action": action, **(detail or {})})


def _check_payment(rt: Runtime, run_id: int, pay: dict[str, Any]) -> int:
    """결제 1건을 결제사와 맞춰 본다. 찾은 불일치의 수를 돌려준다."""
    pid = pay["payment_id"]
    view: PaymentView = payments.lookup(rt, pid)  # 트랜잭션 밖
    found = 0

    # 결과를 모르던 환불부터 정리한다(REC-05의 복구 가능한 경우).
    with rt.db.tx() as conn:
        pending = all_(conn, "SELECT id FROM refunds WHERE payment_id = %s AND status IN ('REQUESTED', 'UNKNOWN') AND updated_at <= %s", (pid, clock.now() - STUCK_AFTER))
    for refund in pending:
        out = refunds.resolve(rt, refund["id"])
        if not out.get("unresolved"):
            with rt.db.tx() as conn:
                _report(conn, run_id, "REC-05", "RECOVERED", payment_id=pid, pool_id=pay["pool_id"], detail={"refund_id": str(refund["id"]), "became": out["refund"]["status"]})
            found += 1

    with rt.db.tx() as conn:
        pool = pools.get(conn, pay["pool_id"], for_update=True)
        part = one(conn, "SELECT * FROM participations WHERE id = %s FOR UPDATE", (pay["participation_id"],))
        row = one(conn, "SELECT * FROM payments WHERE payment_id = %s FOR UPDATE", (pid,))
        before = row["status"]
        provider_paid = view.status in CAPTURED

        if before not in CAPTURED:
            if before == "FAILED" and row["failure"].startswith(refunds.VOIDED) and view.cancelled == view.total:
                return found  # 운영자가 결제사 금액을 모두 취소하고 닫은 건이다
            if provider_paid and view.total == row["amount"] and before != "MISMATCH":
                after = payments._apply(conn, rt, row, part, pool, view)
                if after == "PAID":
                    _report(conn, run_id, "REC-01", "RECOVERED", payment_id=pid, pool_id=pool["id"], detail={"was": before})
                else:
                    _report(conn, run_id, "REC-03", "HELD", payment_id=pid, pool_id=pool["id"], detail={"was": before, "became": after})
                found += 1
            elif provider_paid:
                if before != "MISMATCH":
                    payments._apply(conn, rt, row, part, pool, view)
                _report(conn, run_id, "REC-03", "HELD", payment_id=pid, pool_id=pool["id"], detail={"ours": row["amount"], "provider": view.total})
                found += 1
            elif before in ("UNKNOWN", "REQUESTED") and row["updated_at"] <= clock.now() - STUCK_AFTER:
                after = payments._apply(conn, rt, row, part, pool, view)
                _report(conn, run_id, "REC-02", "RECOVERED", payment_id=pid, pool_id=pool["id"], detail={"was": before, "became": after, "provider": view.status})
                found += 1
            return found

        # 여기부터는 우리 기록이 결제 완료인 건이다.
        if not provider_paid:
            settlement.hold(conn, part["id"], "REC-04")
            _report(conn, run_id, "REC-04", "HELD", payment_id=pid, pool_id=pool["id"], detail={"provider": view.status})
            return found + 1
        if view.total != row["amount"]:
            settlement.hold(conn, part["id"], "REC-03")
            _report(conn, run_id, "REC-03", "HELD", payment_id=pid, pool_id=pool["id"], detail={"ours": row["amount"], "provider": view.total})
            found += 1
        in_flight = one(conn, "SELECT 1 FROM refunds WHERE payment_id = %s AND status IN ('REQUESTED', 'UNKNOWN')", (pid,))
        if view.cancelled != row["cancelled_amount"] and not in_flight:
            settlement.hold(conn, part["id"], "REC-05")
            _report(conn, run_id, "REC-05", "HELD", payment_id=pid, pool_id=pool["id"], detail={"ours": row["cancelled_amount"], "provider": view.cancelled})
            found += 1
        sums = ledger.sums(conn, participation_id=part["id"])
        if sums["BUYER_CAPTURE"] != row["amount"] or sums["BUYER_REFUND"] != row["cancelled_amount"]:
            settlement.hold(conn, part["id"], "REC-06")
            _report(conn, run_id, "REC-06", "HELD", payment_id=pid, pool_id=pool["id"], detail={"payment": row["amount"], "ledger_capture": sums["BUYER_CAPTURE"], "cancelled": row["cancelled_amount"], "ledger_refund": sums["BUYER_REFUND"]})
            found += 1
    return found


def run(rt: Runtime, actor: Actor = auth.SYSTEM, *, days: int = 3) -> dict[str, Any]:
    """대사를 1번 돈다. 최근 days일 안에 바뀐 결제와, 아직 끝나지 않은 결제를 본다."""
    if actor.kind != "system":
        require_operator(actor)
    now = clock.now()
    with rt.db.tx() as conn:
        run_row = one(conn, "INSERT INTO recon_runs (started_at, run_by) VALUES (%s,%s) RETURNING id", (now, actor.id))
        targets = all_(
            conn,
            "SELECT * FROM payments WHERE updated_at >= %s OR status IN ('REQUESTED', 'UNKNOWN', 'MISMATCH') "
            "OR payment_id IN (SELECT payment_id FROM refunds WHERE status IN ('REQUESTED', 'UNKNOWN')) ORDER BY created_at, id",
            (now - timedelta(days=days),),
        )
    run_id, found, unreachable = run_row["id"], 0, 0
    for pay in targets:
        try:
            found += _check_payment(rt, run_id, pay)
        except errors.MoaError as exc:
            if exc.code != "provider_unavailable":
                raise
            unreachable += 1  # 결제사에 닿지 못했다. 다음 대사에서 다시 본다.

    # 항등식: 공동구매마다, 그리고 전체
    with rt.db.tx() as conn:
        broken = []
        for pool in all_(conn, "SELECT DISTINCT pool_id FROM ledger_entries ORDER BY pool_id"):
            check = ledger.identity(conn, pool["pool_id"])
            sums = ledger.sums(conn, pool_id=pool["pool_id"])
            if not check["balanced"] or sums["SELLER_PAYOUT"] > max(sums["SELLER_PAYABLE"], 0):
                broken.append(pool["pool_id"])
                _report(conn, run_id, "REC-07", "KILL_SWITCH", pool_id=pool["pool_id"], detail={"difference": check["difference"], "payout": sums["SELLER_PAYOUT"], "payable": sums["SELLER_PAYABLE"]})
        if broken:
            safety.trip(conn, f"대사 {run_id}: 원장의 항등식이 깨진 공동구매 {len(broken)}건")
            found += len(broken)
        unknown_webhooks = one(conn, "SELECT count(*)::int AS n FROM webhook_events WHERE outcome = 'UNKNOWN_PAYMENT' AND received_at >= %s", (now - timedelta(days=days),))["n"]
        conn.execute("UPDATE recon_runs SET finished_at = %s, checked = %s, found = %s WHERE id = %s", (clock.now(), len(targets), found, run_id))
        audit.record(conn, actor, "recon.run", "recon_run", run_id, {"checked": len(targets), "found": found, "unreachable": unreachable})
        anomalies = all_(conn, "SELECT code, payment_id, pool_id, action, status, detail FROM recon_anomalies WHERE run_id = %s ORDER BY id", (run_id,))
        return {"run_id": run_id, "checked": len(targets), "found": found, "unreachable": unreachable, "unknown_webhook_payments": unknown_webhooks, "anomalies": anomalies, "kill_switch": safety.state(conn)}


def list_anomalies(conn: Conn, actor: Actor, *, status: str | None = "OPEN") -> list[dict[str, Any]]:
    require_operator(actor)
    return all_(conn, "SELECT * FROM recon_anomalies WHERE (%s::text IS NULL OR status = %s) ORDER BY id", (status, status))


def resolve_anomaly(conn: Conn, actor: Actor, anomaly_id: int, *, note: str, release_hold: bool = False) -> dict[str, Any]:
    """운영자가 불일치를 확인하고 닫는다. release_hold면 그 참여의 정산 보류도 푼다."""
    require_operator(actor)
    require_human(actor, "불일치 처리")
    if not note.strip():
        raise errors.invalid("처리 내용을 적어야 합니다.")
    row = one(conn, "SELECT * FROM recon_anomalies WHERE id = %s FOR UPDATE", (anomaly_id,))
    if row is None:
        raise errors.not_found("불일치")
    if row["status"] != "OPEN":
        raise errors.conflict("already_decided", "이미 처리된 불일치입니다.")
    done = one(conn, "UPDATE recon_anomalies SET status = 'RESOLVED', resolved_by = %s, resolved_at = %s, note = %s WHERE id = %s RETURNING *", (actor.id, clock.now(), note.strip(), anomaly_id))
    if release_hold and row["payment_id"]:
        pay = one(conn, "SELECT participation_id FROM payments WHERE payment_id = %s", (row["payment_id"],))
        still = one(conn, "SELECT 1 FROM recon_anomalies WHERE payment_id = %s AND status = 'OPEN' AND action = 'HELD'", (row["payment_id"],))
        dispute = one(conn, "SELECT 1 FROM disputes WHERE participation_id = %s AND status = 'OPEN'", (pay["participation_id"],))
        if not still and not dispute:
            settlement.release_hold(conn, pay["participation_id"])
    audit.record(conn, actor, "recon.resolve", "recon_anomaly", anomaly_id, {"code": row["code"], "note": note.strip(), "release_hold": release_hold})
    return done


def post_adjustment(conn: Conn, actor: Actor, *, pool_id: object, entry_type: str, amount: int, memo: str, participation_id: object | None = None) -> dict[str, Any]:
    """원장을 바로잡는 줄을 사람이 직접 적는다. 긴급 정지 중에만, 이유와 함께."""
    require_operator(actor)
    require_human(actor, "원장 조정")
    if not safety.is_on(conn):
        raise errors.conflict("kill_switch_required", "원장 조정은 긴급 정지 중에만 할 수 있습니다.")
    if not memo.strip() or not isinstance(amount, int) or isinstance(amount, bool) or amount == 0:
        raise errors.invalid("금액(0이 아닌 정수)과 이유가 필요합니다.")
    if entry_type not in ledger.ALLOCATION_TYPES + ("BUYER_CAPTURE", "BUYER_REFUND", "SELLER_PAYOUT"):
        raise errors.invalid("모르는 원장 항목입니다.")
    pools.get(conn, pool_id)
    ref = f"adjust:{actor.id}:{clock.now().isoformat()}:{entry_type}"
    ledger.post(conn, ref=ref, pool_id=pool_id, participation_id=participation_id, entry_type=entry_type, amount=amount, memo=f"수동 조정: {memo.strip()}")
    audit.record(conn, actor, "ledger.adjust", "pool", pool_id, {"entry_type": entry_type, "amount": amount, "memo": memo.strip()})
    return ledger.identity(conn, pool_id)


def _hold_guard(conn: Conn, pool: dict[str, Any]) -> None:
    """정산 승인 전에: 이 공동구매에 열려 있는 불일치가 있으면 멈춘다."""
    open_count = one(conn, "SELECT count(*)::int AS n FROM recon_anomalies WHERE pool_id = %s AND status = 'OPEN' AND code = 'REC-07'", (pool["id"],))["n"]
    if open_count:
        raise errors.conflict("recon_open", "이 공동구매에 처리하지 않은 항등식 불일치가 있습니다.")


def _cancel_seen(conn: Conn, pay: dict[str, Any], view: PaymentView) -> None:
    """결제 확인 중에 우리가 모르는 취소 금액을 봤다. 여기서는 기록만 하고, 판단은 대사가 한다."""
    audit.record(conn, auth.SYSTEM, "payment.cancel_seen", "payment", pay["payment_id"], {"ours": pay["cancelled_amount"], "provider": view.cancelled})


hooks.register("settlement.guard", _hold_guard)
hooks.register("payments.cancel_seen", _cancel_seen)
