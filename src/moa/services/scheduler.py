"""v9: 주기 작업. `moa tick`이 1번 부르면 아래 작업을 차례로 1번씩 돌린다.

- 웹 서버 안에 스레드를 두지 않는다. cron이나 컨테이너의 반복 명령이 `moa tick`을 5분마다 부른다.
- 겹쳐 돌지 않게 DB의 권고 잠금을 쓴다. 이미 돌고 있으면 바로 끝낸다.
- 작업 1개가 실패해도 다음 작업은 돈다. 실패는 job_runs에 남고 운영자 알림이 된다.
- 작업은 모두 여러 번 돌려도 결과가 같다. 그래서 중간에 죽어도 다음 tick이 이어서 한다.
"""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any, Callable

from psycopg.types.json import Jsonb

from moa import auth, clock, hooks
from moa.db.core import all_, one
from moa.redact import redact
from moa.runtime import Runtime
from moa.services import audit, notify

LOCK_KEY = 9_009_001  # 권고 잠금에 쓰는 번호. 이 서비스에서 tick만 쓴다
PAYMENT_DEADLINE_HOURS = 48
RECON_EVERY_HOURS = 20
KEEP_JOB_RUNS_DAYS = 30

OPERATOR = auth.Actor(kind="system", id="scheduler", name="주기 작업")


def _approvals(rt: Runtime) -> dict[str, Any]:
    from moa.services import approvals

    with rt.db.tx() as conn:
        return {"expired": approvals.expire_due(conn)}


def _deadlines(rt: Runtime) -> dict[str, Any]:
    """마감이 지난 모집 중 공동구매. 참여가 없으면 취소하고, 있으면 운영자가 정하도록 알린다."""
    now = clock.now()
    cancelled = notified = 0
    with rt.db.tx() as conn:
        due = all_(conn, "SELECT p.id, p.current_quantity, p.target_quantity, p.deadline_at, s.name AS sku_name FROM pools p JOIN skus s ON s.id = p.sku_id WHERE p.status = 'OPEN' AND p.deadline_at <= %s ORDER BY p.deadline_at, p.id", (now,))
    for pool in due:
        with rt.db.tx() as conn:
            fresh = one(conn, "SELECT status, current_quantity, deadline_at FROM pools WHERE id = %s FOR UPDATE", (pool["id"],))
            if fresh["status"] != "OPEN" or fresh["deadline_at"] > now:
                continue
            active = one(conn, "SELECT count(*)::int AS n FROM participations WHERE pool_id = %s AND status IN ('JOINED', 'PENDING_APPROVAL')", (pool["id"],))["n"]
            if active == 0:
                conn.execute("UPDATE pools SET status = 'CANCELLED', current_quantity = 0, updated_at = %s WHERE id = %s", (now, pool["id"]))
                audit.record(conn, auth.SYSTEM, "pool.cancel", "pool", pool["id"], {"reason": "마감까지 참여가 없음"})
                cancelled += 1
                continue
            reached = fresh["current_quantity"] >= pool["target_quantity"]
            title = "마감된 공동구매가 목표를 채웠습니다. 협상을 여세요" if reached else "마감된 공동구매가 목표에 못 미쳤습니다. 연장하거나 취소하세요"
            notified += notify.add(
                conn, dedupe_key=f"deadline:{pool['id']}:{fresh['deadline_at'].isoformat()}", audience="OPERATOR", org_id=None, kind="pool.deadline", severity="ACTION",
                title=title, body=f"{pool['sku_name']}: {fresh['current_quantity']}개 / 목표 {pool['target_quantity']}개", link=f"/admin/pools/{pool['id']}", target_kind="pool", target_id=pool["id"],
            )
    return {"due": len(due), "cancelled": cancelled, "notified": notified}


def _payment_deadline(rt: Runtime) -> dict[str, Any]:
    """조건이 확정되고 48시간이 지나도록 결제하지 않은 참여를 제외한다. 결과를 모르는 결제가 있으면 건드리지 않는다."""
    now = clock.now()
    cutoff = now - timedelta(hours=PAYMENT_DEADLINE_HOURS)
    with rt.db.tx() as conn:
        late = all_(
            conn,
            "SELECT pa.id, pa.pool_id FROM participations pa JOIN pools p ON p.id = pa.pool_id LEFT JOIN payments pay ON pay.participation_id = pa.id "
            "WHERE pa.status = 'CONFIRMED' AND p.status = 'LOCKED' AND GREATEST(p.locked_at, pa.updated_at) <= %s AND (pay.id IS NULL OR pay.status IN ('READY', 'FAILED')) "
            "ORDER BY pa.pool_id, pa.created_at, pa.id",
            (cutoff,),
        )
    excluded, pools_touched = 0, set()
    for target in late:
        with rt.db.tx() as conn:
            pool = one(conn, "SELECT id, status FROM pools WHERE id = %s FOR UPDATE", (target["pool_id"],))
            part = one(conn, "SELECT id, status, quantity FROM participations WHERE id = %s FOR UPDATE", (target["id"],))
            pay = one(conn, "SELECT status FROM payments WHERE participation_id = %s FOR UPDATE", (target["id"],))
            if pool["status"] != "LOCKED" or part["status"] != "CONFIRMED" or (pay is not None and pay["status"] not in ("READY", "FAILED")):
                continue  # 그 사이에 결제가 시작됐거나 끝났다
            conn.execute("UPDATE participations SET status = 'EXCLUDED', updated_at = %s WHERE id = %s", (now, part["id"]))
            conn.execute("UPDATE pools SET current_quantity = current_quantity - %s, updated_at = %s WHERE id = %s", (part["quantity"], now, pool["id"]))
            audit.record(conn, auth.SYSTEM, "participation.exclude", "participation", part["id"], {"reason": "UNPAID_48H"})
            from moa.services import latejoin

            latejoin.reprice(conn, pool["id"])  # 줄어든 수량으로 공급 단가를 다시 맞춘다
            excluded += 1
            pools_touched.add(str(pool["id"]))
    return {"late": len(late), "excluded": excluded, "pools": len(pools_touched)}


def _settlement(rt: Runtime) -> dict[str, Any]:
    from moa.services import settlement

    with rt.db.tx() as conn:
        return {"released": settlement.auto_release(conn)}


def _reorder(rt: Runtime) -> dict[str, Any]:
    from moa.services import reorder

    joined = reorder.run_due(rt)
    charged = reorder.charge_due(rt)
    return {"cycles": len(joined), "charges": len(charged), "charge_outcomes": sorted({str(c["outcome"]) for c in charged})}


def _reconcile(rt: Runtime) -> dict[str, Any]:
    from moa.services import reconcile

    with rt.db.tx() as conn:
        last = one(conn, "SELECT max(started_at) AS at FROM recon_runs")["at"]
    if last is not None and last > clock.now() - timedelta(hours=RECON_EVERY_HOURS):
        return {"skipped": True, "last_run_at": last.isoformat()}
    out = reconcile.run(rt)
    return {"skipped": False, **{k: out[k] for k in ("checked", "found", "unreachable") if k in out}}


def _notify(rt: Runtime) -> dict[str, Any]:
    with rt.db.tx() as conn:
        return notify.pump(conn)


def _cleanup(rt: Runtime) -> dict[str, Any]:
    with rt.db.tx() as conn:
        out: dict[str, Any] = {}
        clean = hooks.first("web.cleanup")  # v8: 기한이 지난 세션과 메일 토큰
        if clean is not None:
            out.update(clean(conn))
        out["job_runs"] = conn.execute("DELETE FROM job_runs WHERE finished_at <= %s", (clock.now() - timedelta(days=KEEP_JOB_RUNS_DAYS),)).rowcount
        return out


# 순서가 뜻이 있다. 상태를 바꾸는 작업이 먼저, 그 결과를 알리는 작업이 뒤다.
JOBS: list[tuple[str, Callable[[Runtime], dict[str, Any]]]] = [
    ("approvals.expire", _approvals),
    ("pools.deadline", _deadlines),
    ("payments.deadline", _payment_deadline),
    ("settlement.release", _settlement),
    ("reorder", _reorder),
    ("reconcile", _reconcile),
    ("notify", _notify),
    ("cleanup", _cleanup),
]


def tick(rt: Runtime) -> dict[str, Any]:
    """주기 작업을 1번씩 돌린다. 다른 tick이 돌고 있으면 아무것도 하지 않는다."""
    tick_id = secrets.token_hex(6)
    with rt.db.pool.connection() as guard:
        # 세션 잠금을 쓴다. 작업이 결제사를 부르는 동안 트랜잭션을 열어 두지 않기 위해서다.
        guard.autocommit = True
        try:
            if not one(guard, "SELECT pg_try_advisory_lock(%s) AS got", (LOCK_KEY,))["got"]:
                return {"tick_id": tick_id, "skipped": True, "jobs": []}
            try:
                results = _run_jobs(rt, tick_id)
            finally:
                guard.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        finally:
            guard.autocommit = False
    return {"tick_id": tick_id, "skipped": False, "jobs": results}


def _run_jobs(rt: Runtime, tick_id: str) -> list[dict[str, Any]]:
    results = []
    for name, job in list(JOBS):
        started = clock.now()
        try:
            summary, ok, error = job(rt), True, ""
        except Exception as exc:  # noqa: BLE001 - 작업 1개의 실패가 다음 작업을 막지 않게 한다
            summary, ok, error = {}, False, redact(f"{type(exc).__name__}: {exc}")[:500]
        with rt.db.tx() as conn:
            conn.execute(
                "INSERT INTO job_runs (tick_id, job, started_at, finished_at, ok, summary, error) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (tick_id, name, started, clock.now(), ok, Jsonb(summary), error),
            )
            if not ok:
                notify.add(
                    conn, dedupe_key=f"job:{tick_id}:{name}", audience="OPERATOR", org_id=None, kind="job.failed", severity="URGENT",
                    title=f"주기 작업이 실패했습니다: {name}", body=type_name(error), link="/admin/jobs", target_kind="job", target_id=name,
                )
        results.append({"job": name, "ok": ok, "summary": summary, "error": error})
    return results


def type_name(error: str) -> str:
    """알림과 메일에는 오류의 종류만 적는다. 전체 내용은 운영자 화면의 작업 기록에 있다."""
    return error.split(":", 1)[0]


def latest(conn: Any) -> list[dict[str, Any]]:
    """작업마다 마지막 실행 1건."""
    rows = all_(conn, "SELECT DISTINCT ON (job) job, tick_id, started_at, finished_at, ok, summary, error FROM job_runs ORDER BY job, id DESC")
    order = {name: i for i, (name, _) in enumerate(JOBS)}
    return sorted(rows, key=lambda r: order.get(r["job"], 99))


# ---------- 지표 요약 ----------


def _bps(part: int, whole: int) -> int | None:
    return round(part * 10_000 / whole) if whole else None


def metrics(conn: Any) -> dict[str, Any]:
    """운영자가 한눈에 보는 숫자. 경보를 걸 때도 이 숫자를 쓴다(docs/operations.md)."""
    from moa.services import ledger, safety

    now = clock.now()
    pools = one(
        conn,
        "SELECT count(*) FILTER (WHERE status = 'OPEN')::int AS open, count(*) FILTER (WHERE status = 'NEGOTIATING')::int AS negotiating, "
        "count(*) FILTER (WHERE status IN ('LOCKED', 'ORDERED', 'FULFILLING', 'SETTLED'))::int AS locked, "
        "count(*) FILTER (WHERE status IN ('LOCKED', 'ORDERED', 'FULFILLING', 'SETTLED', 'CANCELLED'))::int AS finished, "
        "count(*) FILTER (WHERE status = 'OPEN' AND deadline_at <= %s)::int AS past_deadline FROM pools",
        (now,),
    )
    pay = one(
        conn,
        "SELECT count(*) FILTER (WHERE status <> 'READY')::int AS attempted, count(*) FILTER (WHERE paid_at IS NOT NULL)::int AS paid, "
        "count(*) FILTER (WHERE status = 'UNKNOWN')::int AS unknown, count(*) FILTER (WHERE status = 'MISMATCH')::int AS mismatch, "
        "count(*) FILTER (WHERE status = 'FAILED')::int AS failed FROM payments",
    )
    identity = ledger.identity(conn)
    jobs = one(conn, "SELECT max(finished_at) AS last_tick_at, count(*) FILTER (WHERE NOT ok AND finished_at > %s)::int AS failed_recent FROM job_runs", (now - timedelta(hours=24),))
    count = lambda sql, params=(): one(conn, sql, params)["n"]  # noqa: E731
    return {
        "at": now,
        "pools": {**pools, "success_bps": _bps(pools["locked"], pools["finished"])},
        "payments": {**pay, "completion_bps": _bps(pay["paid"], pay["attempted"]), "captured": identity["captured"], "refunded": identity["refunded"]},
        "ledger": {"balanced": identity["balanced"], "difference": identity["difference"]},
        "disputes": {"open": count("SELECT count(*)::int AS n FROM disputes WHERE status = 'OPEN'")},
        "refunds": {"unknown": count("SELECT count(*)::int AS n FROM refunds WHERE status IN ('REQUESTED', 'UNKNOWN') AND created_at <= %s", (now - timedelta(minutes=10),))},
        "recon": {"open_anomalies": count("SELECT count(*)::int AS n FROM recon_anomalies WHERE status = 'OPEN'"), "last_run_at": one(conn, "SELECT max(started_at) AS at FROM recon_runs")["at"]},
        "review": {"open": count("SELECT count(*)::int AS n FROM review_items WHERE status = 'OPEN'")},
        "approvals": {"pending": count("SELECT count(*)::int AS n FROM approval_requests WHERE status = 'PENDING'")},
        "notifications": {"operator_unread": count("SELECT count(*)::int AS n FROM notifications WHERE audience = 'OPERATOR' AND read_at IS NULL")},
        "kill_switch": safety.state(conn)["enabled"],
        "jobs": {"last_tick_at": jobs["last_tick_at"], "failed_recent": jobs["failed_recent"]},
    }
