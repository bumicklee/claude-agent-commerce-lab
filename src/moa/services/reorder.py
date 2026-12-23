"""v7: 정기 재주문. 같은 상품을 주기마다 다시 산다.

에이전트가 「스스로 결제까지」 가는 길은 이것뿐이다. 그래서 조건이 가장 많다.
- 신청은 조직의 대표(사람)만 한다. 살아 있는 위임장과 등록된 결제 수단(빌링키)이 있어야 한다.
- 주기가 오면 시스템이 그 상품의 공동구매에 참여한다. 위임 범위를 넘으면 승인 대기로 간다.
- 조건이 확정되면 위임 검사를 다시 하고, 통과한 참여만 빌링키로 결제한다.
- 위임장이 끊기면 정기 구매는 스스로 멈춘다.
- 건너뛰기와 일시 중지는 에이전트도 할 수 있다(돈을 덜 쓰는 쪽). 다시 시작하는 것은 사람만 한다.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from moa import auth, clock, errors
from moa.auth import Actor, require_human, require_org
from moa.db.core import Conn, all_, one
from moa.domain.money import whole
from moa.errors import RuleError
from moa.runtime import Runtime
from moa.services import approvals, audit, catalog, mandates, payments, pools

POOL_DAYS = 3


def _mine(conn: Conn, actor: Actor, subscription_id: object, *, lock: bool = True) -> dict[str, Any]:
    org_id = require_org(actor, "BUYER")
    row = one(conn, f"SELECT * FROM subscriptions WHERE id = %s AND buyer_org_id = %s {'FOR UPDATE' if lock else ''}", (subscription_id, org_id))
    if row is None:
        raise errors.not_found("정기 구매")
    return row


def create(conn: Conn, actor: Actor, *, sku_id: object, quantity: int, interval_days: int, first_run_in_days: int = 0) -> dict[str, Any]:
    org_id = require_org(actor, "BUYER")
    require_human(actor, "정기 구매 신청")
    if actor.role != "OWNER":
        raise errors.forbidden("owner_only", "정기 구매는 조직의 대표 계정만 신청할 수 있습니다.")
    try:
        whole(quantity, "수량", 1, 1_000_000)
        whole(interval_days, "주기", 7, 180)
        whole(first_run_in_days, "첫 주문까지의 일수", 0, 180)
    except RuleError as exc:
        raise errors.invalid(str(exc)) from None
    catalog.get_sku(conn, sku_id)
    if mandates.active_for_update(conn, org_id, sku_id) is None:
        raise errors.conflict("no_mandate", "이 상품의 위임장이 있어야 정기 구매를 신청할 수 있습니다.")
    if one(conn, "SELECT 1 FROM billing_keys WHERE buyer_org_id = %s AND status = 'ACTIVE'", (org_id,)) is None:
        raise errors.conflict("no_billing_key", "정기 구매에는 등록된 결제 수단이 필요합니다.")
    if one(conn, "SELECT 1 FROM subscriptions WHERE buyer_org_id = %s AND sku_id = %s AND status <> 'CANCELLED'", (org_id, sku_id)):
        raise errors.conflict("subscription_exists", "이 상품에는 이미 정기 구매가 있습니다.")
    now = clock.now()
    row = one(
        conn,
        "INSERT INTO subscriptions (buyer_org_id, sku_id, quantity, interval_days, next_run_at, created_by, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (org_id, sku_id, quantity, interval_days, now + timedelta(days=first_run_in_days), actor.id, now, now),
    )
    audit.record(conn, actor, "subscription.create", "subscription", row["id"], {"quantity": quantity, "interval_days": interval_days})
    return row


def list_mine(conn: Conn, actor: Actor) -> list[dict[str, Any]]:
    org_id = require_org(actor, "BUYER")
    return all_(conn, "SELECT s.*, k.code AS sku_code FROM subscriptions s JOIN skus k ON k.id = s.sku_id WHERE s.buyer_org_id = %s ORDER BY s.created_at", (org_id,))


def change(conn: Conn, actor: Actor, subscription_id: object, action: str) -> dict[str, Any]:
    """skip(다음 1번 건너뛰기), pause, resume, cancel"""
    sub = _mine(conn, actor, subscription_id)
    now = clock.now()
    if sub["status"] == "CANCELLED":
        raise errors.conflict("bad_status", "해지한 정기 구매입니다.")
    if action == "skip":
        conn.execute("UPDATE subscriptions SET skip_next = true, updated_at = %s WHERE id = %s", (now, sub["id"]))
    elif action == "pause":
        conn.execute("UPDATE subscriptions SET status = 'PAUSED', pause_reason = 'BY_BUYER', updated_at = %s WHERE id = %s", (now, sub["id"]))
    elif action in ("resume", "cancel"):
        require_human(actor, "정기 구매 다시 시작과 해지")
        if action == "cancel":
            conn.execute("UPDATE subscriptions SET status = 'CANCELLED', updated_at = %s WHERE id = %s", (now, sub["id"]))
        else:
            if mandates.active_for_update(conn, sub["buyer_org_id"], sub["sku_id"]) is None:
                raise errors.conflict("no_mandate", "위임장이 있어야 다시 시작할 수 있습니다.")
            conn.execute("UPDATE subscriptions SET status = 'ACTIVE', pause_reason = '', next_run_at = GREATEST(next_run_at, %s), updated_at = %s WHERE id = %s", (now, now, sub["id"]))
    else:
        raise errors.invalid("할 수 있는 일은 skip, pause, resume, cancel입니다.")
    audit.record(conn, actor, f"subscription.{action}", "subscription", sub["id"])
    return one(conn, "SELECT * FROM subscriptions WHERE id = %s", (sub["id"],))


def _find_or_open_pool(conn: Conn, sub: dict[str, Any]) -> dict[str, Any] | None:
    """이 상품의 모집 중인 공동구매를 찾는다. 없으면 직전 공동구매의 조건으로 새로 연다."""
    now = clock.now()
    found = one(conn, "SELECT * FROM pools WHERE sku_id = %s AND region = %s AND status = 'OPEN' AND deadline_at > %s ORDER BY deadline_at LIMIT 1", (sub["sku_id"], sub["region"], now))
    if found:
        return found
    last = one(conn, "SELECT * FROM pools WHERE sku_id = %s AND region = %s AND status NOT IN ('DRAFT', 'CANCELLED', 'MERGED') ORDER BY created_at DESC LIMIT 1", (sub["sku_id"], sub["region"]))
    if last is None:
        return None
    row = one(
        conn,
        "INSERT INTO pools (sku_id, region, list_unit_price, tiers, target_quantity, max_quantity, max_lead_time_days, deadline_at, status, created_at, updated_at) "
        "SELECT sku_id, region, list_unit_price, tiers, target_quantity, max_quantity, max_lead_time_days, %s, 'OPEN', %s, %s FROM pools WHERE id = %s RETURNING *",
        (now + timedelta(days=POOL_DAYS), now, now, last["id"]),
    )
    audit.record(conn, auth.SYSTEM, "pool.reopen_for_cycle", "pool", row["id"], {"copied_from": str(last["id"])})
    return row


def run_due(rt: Runtime) -> list[dict[str, Any]]:
    """주기가 온 정기 구매를 공동구매에 참여시킨다. 여러 곳에서 동시에 불러도 같은 주기는 1번만 돈다."""
    now = clock.now()
    with rt.db.tx() as conn:
        due = [r["id"] for r in all_(conn, "SELECT id FROM subscriptions WHERE status = 'ACTIVE' AND next_run_at <= %s ORDER BY next_run_at, id", (now,))]
    results = []
    for sub_id in due:
        with rt.db.tx() as conn:
            sub = one(conn, "SELECT * FROM subscriptions WHERE id = %s AND status = 'ACTIVE' AND next_run_at <= %s FOR UPDATE SKIP LOCKED", (sub_id, now))
            if sub is None:
                continue
            cycle = sub["cycle_no"] + 1
            advance = True
            pool_id = part_id = None
            if sub["skip_next"]:
                outcome = "SKIPPED"
            else:
                system = Actor(kind="system", id="reorder", org_id=str(sub["buyer_org_id"]), org_kind="BUYER", name="정기 구매 일정")
                pool = _find_or_open_pool(conn, sub)
                if pool is None:
                    outcome, advance = "NO_POOL", False
                else:
                    pool_id = pool["id"]
                    try:
                        with conn.transaction():  # 참여가 실패해도 이 주기의 기록은 남긴다
                            out = approvals.join_or_ask(conn, system, pool["id"], sub["quantity"], via="REORDER")
                        part_id, outcome = out["participation"]["id"], out["participation"]["status"]
                    except errors.MoaError as exc:
                        outcome = exc.code.upper()
                        if exc.code in ("no_mandate", "mandate_denied"):
                            conn.execute("UPDATE subscriptions SET status = 'PAUSED', pause_reason = 'MANDATE', updated_at = %s WHERE id = %s", (now, sub["id"]))
                        elif exc.code == "over_capacity":
                            advance = False
            if advance:
                conn.execute(
                    "INSERT INTO subscription_runs (subscription_id, cycle_no, pool_id, participation_id, outcome, created_at) VALUES (%s,%s,%s,%s,%s,%s)",
                    (sub["id"], cycle, pool_id, part_id, outcome, now),
                )
                conn.execute("UPDATE subscriptions SET cycle_no = %s, skip_next = false, next_run_at = %s, updated_at = %s WHERE id = %s", (cycle, sub["next_run_at"] + timedelta(days=sub["interval_days"]), now, sub["id"]))
            audit.record(conn, auth.SYSTEM, "subscription.run", "subscription", sub["id"], {"cycle": cycle, "outcome": outcome, "pool_id": str(pool_id) if pool_id else None})
            results.append({"subscription_id": sub["id"], "cycle": cycle, "outcome": outcome, "pool_id": pool_id, "participation_id": part_id})
    return results


def charge_due(rt: Runtime) -> list[dict[str, Any]]:
    """조건이 확정된 정기 구매 참여를 빌링키로 결제한다. 위임 검사는 payments.charge가 다시 한다."""
    with rt.db.tx() as conn:
        targets = all_(
            conn,
            "SELECT pa.id FROM participations pa JOIN pools p ON p.id = pa.pool_id LEFT JOIN payments pay ON pay.participation_id = pa.id "
            "WHERE pa.joined_via = 'REORDER' AND pa.status = 'CONFIRMED' AND p.status = 'LOCKED' AND (pay.id IS NULL OR pay.status IN ('READY', 'FAILED')) "
            "AND COALESCE(pay.attempts, 0) < 3 ORDER BY pa.created_at, pa.id",
        )
    results = []
    for target in targets:
        try:
            out = payments.charge(rt, auth.SYSTEM, target["id"])
            results.append({"participation_id": target["id"], "outcome": out["status"]})
        except errors.MoaError as exc:
            results.append({"participation_id": target["id"], "outcome": exc.code})
            if exc.code == "kill_switch":
                break
    return results


def runs(conn: Conn, actor: Actor, subscription_id: object) -> list[dict[str, Any]]:
    sub = _mine(conn, actor, subscription_id, lock=False)
    return all_(conn, "SELECT * FROM subscription_runs WHERE subscription_id = %s ORDER BY cycle_no", (sub["id"],))
