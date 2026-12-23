"""v2: 에이전트 키와 승인 대기함.

에이전트는 위임 범위 안에서만 스스로 참여한다. 범위를 넘으면 참여를 「승인 대기」로 두고
주인(사람)에게 묻는다. 승인과 거부는 사람의 계정으로만 할 수 있다. 에이전트용 인터페이스에는
승인 기능이 아예 없다.

승인은 「그때 본 조건」에 묶인다. 조건의 지문이 달라지면 예전 요청은 무효가 되고 새로 묻는다.
"""

from __future__ import annotations

import threading
import time
from datetime import timedelta
from typing import Any

from psycopg.types.json import Jsonb

from moa import auth, clock, errors, hooks
from moa.auth import Actor, require_human, require_org
from moa.db.core import Conn, all_, one
from moa.domain.fingerprint import fingerprint
from moa.domain.money import ceiling_unit_price
from moa.services import audit, mandates, pools

KEY_PREFIX = "moa_agent"
APPROVAL_HOURS = 24
RATE_LIMIT_PER_MINUTE = 60

# ---------- 에이전트 키 ----------


def issue_key(conn: Conn, actor: Actor, *, name: str) -> dict[str, Any]:
    """에이전트 키를 만든다. 원문은 이때 1번만 보여 주고, DB에는 해시만 남긴다."""
    require_human(actor, "에이전트 키 발급")
    if actor.org_kind not in ("BUYER", "SELLER") or actor.role != "OWNER":
        raise errors.forbidden("owner_only", "조직의 대표 계정만 에이전트 키를 만들 수 있습니다.")
    if not name.strip():
        raise errors.invalid("키의 이름이 비어 있습니다.")
    key = auth.new_token(KEY_PREFIX)
    kind = "BUYER_AGENT" if actor.org_kind == "BUYER" else "SELLER_AGENT"
    row = one(
        conn,
        "INSERT INTO agent_keys (org_id, agent_kind, name, key_hash, key_hint, created_by, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s) "
        "RETURNING id, org_id, agent_kind, name, key_hint, created_at",
        (actor.org_id, kind, name.strip(), auth.hash_token(key), key[-4:], actor.id, clock.now()),
    )
    audit.record(conn, actor, "agent_key.issue", "agent_key", row["id"], {"name": name.strip()})
    return {**row, "key": key}


def revoke_key(conn: Conn, actor: Actor, key_id: object) -> None:
    require_human(actor, "에이전트 키 폐기")
    row = one(conn, "UPDATE agent_keys SET revoked_at = %s WHERE id = %s AND org_id = %s AND revoked_at IS NULL RETURNING id", (clock.now(), key_id, actor.org_id))
    if row is None:
        raise errors.not_found("에이전트 키")
    audit.record(conn, actor, "agent_key.revoke", "agent_key", key_id)


def list_keys(conn: Conn, actor: Actor) -> list[dict[str, Any]]:
    require_human(actor, "에이전트 키 목록 보기")
    return all_(conn, "SELECT id, agent_kind, name, key_hint, created_at, last_used_at, revoked_at FROM agent_keys WHERE org_id = %s ORDER BY created_at", (actor.org_id,))


_rate_lock = threading.Lock()
_rate_windows: dict[str, list[float]] = {}


def check_rate(key_id: str, limit: int = RATE_LIMIT_PER_MINUTE) -> None:
    """키마다 1분에 limit번까지. 서버 프로세스 1개 안에서만 센다(docs/limitations.md)."""
    now = time.monotonic()
    with _rate_lock:
        window = [t for t in _rate_windows.get(key_id, []) if now - t < 60]
        if len(window) >= limit:
            _rate_windows[key_id] = window
            raise errors.rate_limited(limit)
        window.append(now)
        _rate_windows[key_id] = window


def reset_rate_limits() -> None:
    with _rate_lock:
        _rate_windows.clear()


def actor_for_key(conn: Conn, token: str) -> Actor | None:
    if not token.startswith(KEY_PREFIX + "_"):
        return None
    row = one(
        conn,
        "SELECT k.id, k.org_id, k.name, k.agent_kind, o.kind FROM agent_keys k JOIN organizations o ON o.id = k.org_id "
        "WHERE k.key_hash = %s AND k.revoked_at IS NULL",
        (auth.hash_token(token),),
    )
    if row is None:
        return None
    check_rate(str(row["id"]))
    conn.execute("UPDATE agent_keys SET last_used_at = %s WHERE id = %s", (clock.now(), row["id"]))
    return Actor("agent", str(row["id"]), str(row["org_id"]), row["kind"], None, row["name"])


hooks.register("auth.token", actor_for_key)


def log_call(conn: Conn, actor: Actor, interface: str, tool: str, outcome: str) -> None:
    if actor.is_agent:
        conn.execute("INSERT INTO agent_calls (at, key_id, interface, tool, outcome) VALUES (%s,%s,%s,%s,%s)", (clock.now(), actor.id, interface, tool, outcome))


def list_calls(conn: Conn, actor: Actor, limit: int = 100) -> list[dict[str, Any]]:
    require_human(actor, "호출 기록 보기")
    return all_(
        conn,
        "SELECT c.at, k.name AS key_name, c.interface, c.tool, c.outcome FROM agent_calls c JOIN agent_keys k ON k.id = c.key_id "
        "WHERE k.org_id = %s ORDER BY c.id DESC LIMIT %s",
        (actor.org_id, max(1, min(limit, 500))),
    )


# ---------- 승인 대기함 ----------


def join_terms(pool: dict[str, Any], quantity: int) -> dict[str, Any]:
    """참여 단계에서 승인 대상이 되는 조건."""
    price = ceiling_unit_price(pool["list_unit_price"], pools.tiers_of(pool), pool["target_quantity"])
    return {"stage": "JOIN", "pool_id": str(pool["id"]), "quantity": quantity, "unit_price": price, "amount": price * quantity, "lead_time_days": pool["max_lead_time_days"]}


def create_request(conn: Conn, requester: Actor, *, participation: dict[str, Any], stage: str, reasons: list[str], terms: dict[str, Any]) -> dict[str, Any]:
    """승인 요청을 만든다. 같은 참여에 열려 있던 요청은 만료 처리한다(조건이 바뀌었다는 뜻이다)."""
    now = clock.now()
    conn.execute("UPDATE approval_requests SET status = 'EXPIRED', note = '조건이 바뀌어 새 요청으로 대체됨' WHERE participation_id = %s AND status = 'PENDING'", (participation["id"],))
    row = one(
        conn,
        "INSERT INTO approval_requests (buyer_org_id, participation_id, stage, reasons, terms, terms_fingerprint, requested_by_kind, requested_by_id, created_at, expires_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (participation["buyer_org_id"], participation["id"], stage, reasons, Jsonb(terms), fingerprint(terms), requester.kind, requester.id, now, now + timedelta(hours=APPROVAL_HOURS)),
    )
    audit.record(conn, requester, "approval.request", "approval", row["id"], {"stage": stage, "reasons": reasons, "terms_fingerprint": row["terms_fingerprint"]})
    return row


def join_or_ask(conn: Conn, actor: Actor, pool_id: object, quantity: int, *, via: str = "AGENT") -> dict[str, Any]:
    """위임 범위 안이면 참여하고, 넘으면 승인 대기로 두고 주인에게 묻는다."""
    out = pools.join(conn, actor, pool_id, quantity, via=via, on_over="pending")
    if out["participation"]["status"] == "PENDING_APPROVAL":
        request = create_request(conn, actor, participation=out["participation"], stage="JOIN", reasons=out["decision"]["reasons"], terms=join_terms(pools.get(conn, pool_id), quantity))
        out["approval"] = {"id": request["id"], "status": "PENDING", "expires_at": request["expires_at"]}
        out["next_step"] = "위임 범위를 넘어 승인 대기로 두었습니다. 주인이 승인 대기함에서 승인해야 참여가 확정됩니다. 에이전트는 승인할 수 없습니다."
    else:
        out["next_step"] = "참여했습니다. 조건이 확정되면 결제 단계로 넘어갑니다."
    return out


def list_requests(conn: Conn, actor: Actor, *, status: str | None = "PENDING") -> list[dict[str, Any]]:
    org_id = require_org(actor, "BUYER")
    return all_(
        conn,
        "SELECT * FROM approval_requests WHERE buyer_org_id = %s AND (%s::text IS NULL OR status = %s) ORDER BY created_at DESC",
        (org_id, status, status),
    )


def _current_terms(conn: Conn, request: dict[str, Any], pool: dict[str, Any], part: dict[str, Any]) -> dict[str, Any] | None:
    if request["stage"] == "JOIN":
        return join_terms(pool, part["quantity"])
    resolve = hooks.first("approvals.current_terms")  # v3가 확정 단계의 조건을 등록한다
    return resolve(conn, request, pool, part) if resolve else None


def _close_participation(conn: Conn, request: dict[str, Any], part: dict[str, Any], pool: dict[str, Any]) -> None:
    """거부되거나 만료된 요청의 참여를 정리한다."""
    now = clock.now()
    if request["stage"] == "JOIN":
        conn.execute("UPDATE participations SET status = 'WITHDRAWN', updated_at = %s WHERE id = %s AND status = 'PENDING_APPROVAL'", (now, part["id"]))
    else:
        # 확정 단계에서는 수량이 이미 풀에 들어 있다. 제외하면서 뺀다.
        done = one(conn, "UPDATE participations SET status = 'EXCLUDED', updated_at = %s WHERE id = %s AND status = 'PENDING_APPROVAL' RETURNING quantity", (now, part["id"]))
        if done:
            conn.execute("UPDATE pools SET current_quantity = current_quantity - %s, updated_at = %s WHERE id = %s", (done["quantity"], now, pool["id"]))


def decide(conn: Conn, actor: Actor, request_id: object, *, approve: bool, note: str = "") -> dict[str, Any]:
    """승인 또는 거부. 구매자 조직의 사람(대표 계정)만 할 수 있다."""
    require_human(actor, "승인과 거부")
    org_id = require_org(actor, "BUYER")
    if actor.role != "OWNER":
        raise errors.forbidden("owner_only", "조직의 대표 계정만 승인할 수 있습니다.")
    peek = one(conn, "SELECT r.*, pa.pool_id, pa.mandate_id FROM approval_requests r JOIN participations pa ON pa.id = r.participation_id WHERE r.id = %s AND r.buyer_org_id = %s", (request_id, org_id))
    if peek is None:
        raise errors.not_found("승인 요청")
    # 잠금 순서: 위임장 → 풀 → 참여 → 승인 요청
    mandate_row = one(conn, "SELECT * FROM mandates WHERE id = %s FOR UPDATE", (peek["mandate_id"],))
    pool = pools.get(conn, peek["pool_id"], for_update=True)
    part = one(conn, "SELECT * FROM participations WHERE id = %s FOR UPDATE", (peek["participation_id"],))
    request = one(conn, "SELECT * FROM approval_requests WHERE id = %s FOR UPDATE", (request_id,))
    now = clock.now()
    if request["status"] != "PENDING":
        raise errors.conflict("already_decided", "이미 처리된 요청입니다.")
    if now >= request["expires_at"]:
        _expire(conn, request, part, pool, "기한이 지남")
        return {"request": one(conn, "SELECT * FROM approval_requests WHERE id = %s", (request_id,)), "error": "expired"}
    if part["status"] != "PENDING_APPROVAL":
        _expire(conn, request, part, pool, "참여 상태가 바뀜")
        return {"request": one(conn, "SELECT * FROM approval_requests WHERE id = %s", (request_id,)), "error": "stale"}

    if not approve:
        _close_participation(conn, request, part, pool)
        row = one(conn, "UPDATE approval_requests SET status = 'REJECTED', decided_by = %s, decided_at = %s, note = %s WHERE id = %s RETURNING *", (actor.id, now, note, request_id))
        audit.record(conn, actor, "approval.reject", "approval", request_id, {"note": note})
        return {"request": row}

    # 승인: 요청에 적힌 조건이 지금도 그대로인지 지문으로 확인한다.
    current = _current_terms(conn, request, pool, part)
    if current is None or fingerprint(current) != request["terms_fingerprint"]:
        _expire(conn, request, part, pool, "조건이 바뀜", close=False)
        audit.record(conn, actor, "approval.terms_changed", "approval", request_id)
        return {"request": one(conn, "SELECT * FROM approval_requests WHERE id = %s", (request_id,)), "error": "terms_changed"}
    # 위임장이 끊겼거나 만료됐으면 승인으로도 진행할 수 없다.
    domain = mandates.to_domain(mandate_row)
    if domain.status != "ACTIVE" or (domain.expires_at is not None and now >= domain.expires_at):
        raise errors.forbidden("mandate_denied", "위임장이 끊겼거나 만료됐습니다. 위임장을 다시 서명한 뒤 참여하세요.")

    if request["stage"] == "JOIN":
        if pool["status"] != "OPEN" or now >= pool["deadline_at"]:
            raise errors.conflict("pool_closed", "모집이 끝난 공동구매입니다.")
        if pool["max_quantity"] is not None and pool["current_quantity"] + part["quantity"] > pool["max_quantity"]:
            raise errors.conflict("over_capacity", "남은 수량이 모자랍니다.")
        conn.execute("UPDATE participations SET status = 'JOINED', updated_at = %s WHERE id = %s", (now, part["id"]))
        conn.execute("UPDATE pools SET current_quantity = current_quantity + %s, updated_at = %s WHERE id = %s", (part["quantity"], now, pool["id"]))
    else:
        conn.execute("UPDATE participations SET status = 'CONFIRMED', committed_unit_price = %s, updated_at = %s WHERE id = %s", (current["unit_price"], now, part["id"]))
    row = one(conn, "UPDATE approval_requests SET status = 'APPROVED', decided_by = %s, decided_at = %s, note = %s WHERE id = %s RETURNING *", (actor.id, now, note, request_id))
    audit.record(conn, actor, "approval.approve", "approval", request_id, {"terms_fingerprint": request["terms_fingerprint"], "stage": request["stage"]})
    return {"request": row, "participation": one(conn, "SELECT * FROM participations WHERE id = %s", (part["id"],))}


def _expire(conn: Conn, request: dict[str, Any], part: dict[str, Any], pool: dict[str, Any], note: str, *, close: bool = True) -> None:
    conn.execute("UPDATE approval_requests SET status = 'EXPIRED', note = %s WHERE id = %s", (note, request["id"]))
    if close:
        _close_participation(conn, request, part, pool)


def expire_due(conn: Conn) -> int:
    """기한이 지난 요청을 만료시키고 그 참여를 정리한다. 주기적으로 부른다."""
    now = clock.now()
    count = 0
    for peek in all_(conn, "SELECT r.id, pa.pool_id FROM approval_requests r JOIN participations pa ON pa.id = r.participation_id WHERE r.status = 'PENDING' AND r.expires_at <= %s ORDER BY r.created_at", (now,)):
        pool = pools.get(conn, peek["pool_id"], for_update=True)
        request = one(conn, "SELECT * FROM approval_requests WHERE id = %s FOR UPDATE", (peek["id"],))
        if request["status"] != "PENDING":
            continue
        part = one(conn, "SELECT * FROM participations WHERE id = %s FOR UPDATE", (request["participation_id"],))
        _expire(conn, request, part, pool, "기한 안에 응답이 없어 제외됨")
        audit.record(conn, auth.SYSTEM, "approval.expire", "approval", request["id"])
        count += 1
    return count
