"""v4: 가드레일 연결, 검토 대기함, 사람의 예외 처리, 지표.

- 모든 제안은 규칙 엔진(domain/guardrails.py)을 지난다. 이 모듈이 그 엔진을 협상에 연결한다.
- 막힌 제안과 담합 신호는 검토 대기함에 쌓인다.
- 운영자는 풀어 줄 수 있는 차단만 풀 수 있다. 풀 때는 이유를 적어야 하고, 기록이 남는다.
"""

from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

from moa import auth, clock, errors, hooks
from moa.auth import Actor, require_human, require_operator
from moa.db.core import Conn, all_, one
from moa.domain import guardrails, textguard
from moa.domain.offer import Offer, Verdict
from moa.services import audit, collusion

# ---------- 가드레일 연결 ----------


def context_for(conn: Conn, offer_row: dict[str, Any]) -> guardrails.GuardContext:
    base = one(
        conn,
        "SELECT s.reference_unit_price, s.pack_quantity, sp.floor_unit_price FROM rfqs r JOIN seller_products sp ON sp.id = r.seller_product_id "
        "JOIN skus s ON s.id = sp.sku_id WHERE r.id = %s",
        (offer_row["rfq_id"],),
    )
    reference, pack = base["reference_unit_price"], base["pack_quantity"]
    if offer_row["is_substitute"] and offer_row["substitute_sku_id"]:
        sub = one(conn, "SELECT reference_unit_price, pack_quantity FROM skus WHERE id = %s", (offer_row["substitute_sku_id"],))
        if sub:
            reference, pack = sub["reference_unit_price"], sub["pack_quantity"]
    previous = one(
        conn,
        "SELECT unit_price FROM negotiation_offers WHERE rfq_id = %s AND sender_type <> 'ORCHESTRATOR' AND seq < %s ORDER BY seq DESC LIMIT 1",
        (offer_row["rfq_id"], offer_row["seq"]),
    )
    return guardrails.GuardContext(reference_unit_price=reference, pack_quantity=pack, floor_unit_price=base["floor_unit_price"], previous_own_price=previous["unit_price"] if previous else None)


def gate(conn: Conn, offer_row: dict[str, Any]) -> Verdict:
    """협상이 제안을 저장한 직후 부른다."""
    paused = one(conn, "SELECT 1 FROM seller_products sp JOIN rfqs r ON r.seller_product_id = sp.id WHERE r.id = %s AND sp.status = 'PAUSED'", (offer_row["rfq_id"],))
    if paused:
        return Verdict("BLOCKED", ("COLLUSION_CONFIRMED",), False, guardrails.ENGINE)
    return guardrails.evaluate(Offer.from_row(offer_row), context_for(conn, offer_row))


def _add_item(conn: Conn, *, kind: str, subject_key: str, reasons: list[str], detail: dict[str, Any], pool_id: object | None = None, offer_id: object | None = None, sku_id: object | None = None, sellers: list[Any] | None = None) -> dict[str, Any] | None:
    return one(
        conn,
        "INSERT INTO review_items (kind, subject_key, pool_id, offer_id, sku_id, seller_org_ids, reason_codes, detail, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (subject_key) DO NOTHING RETURNING *",
        (kind, subject_key, pool_id, offer_id, sku_id, sellers or [], reasons, Jsonb(detail), clock.now()),
    )


def on_judged(conn: Conn, offer_row: dict[str, Any], verdict: Verdict) -> None:
    """막힌 제안과 대체품 제안을 검토 대기함에 올린다."""
    if verdict.passed and not verdict.require_human:
        return
    kind = "OFFER_BLOCKED" if not verdict.passed else "SUBSTITUTE_OFFER"
    _add_item(
        conn, kind=kind, subject_key=f"offer:{offer_row['id']}", reasons=list(verdict.reason_codes), pool_id=offer_row["pool_id"], offer_id=offer_row["id"], sellers=[offer_row["seller_org_id"]],
        detail={"unit_price": offer_row["unit_price"], "round": offer_row["round_number"], "releasable": verdict.require_human and not verdict.passed},
    )


def screen_text(conn: Conn, text: str, *, source: str, subject: str) -> str:
    """모델에게 넘기기 전에 바깥 글을 거른다. 지시 문장이 있으면 글을 통째로 빼고 검토 대기함에 올린다."""
    hits = textguard.scan(text)
    if not hits:
        return text
    _add_item(conn, kind="OUTSIDE_TEXT", subject_key=f"text:{source}:{subject}", reasons=["EMBEDDED_INSTRUCTION"], detail={"source": source, "patterns": hits, "length": len(text)})
    audit.record(conn, auth.SYSTEM, "guard.outside_text", source, subject, {"patterns": hits})
    return ""


def lock_guard(conn: Conn, pool: dict[str, Any], chosen: dict[str, Any]) -> None:
    """조건을 확정하기 전에: 이 공동구매와 관련된 담합 신호가 열려 있으면 멈춘다."""
    open_item = one(
        conn,
        "SELECT id FROM review_items WHERE kind = 'COLLUSION_SIGNAL' AND status = 'OPEN' AND sku_id = %s AND %s = ANY(seller_org_ids) LIMIT 1",
        (pool["sku_id"], chosen["seller_org_id"]),
    )
    if open_item:
        raise errors.conflict("review_pending", "이 공급자에 대한 담합 신호가 검토 대기함에 열려 있습니다. 검토를 끝낸 뒤 확정하세요.", review_item_id=str(open_item["id"]))


def scan_collusion(conn: Conn) -> list[dict[str, Any]]:
    """담합 신호를 찾아 새로 나온 것만 검토 대기함에 올린다."""
    created = []
    for signal in collusion.scan(conn):
        sellers = sorted(str(s) for s in signal["seller_org_ids"])
        key = f"collusion:{signal['code']}:{signal['sku_id']}:{'+'.join(sellers)}"
        item = _add_item(
            conn, kind="COLLUSION_SIGNAL", subject_key=key, reasons=[signal["code"]], sku_id=signal["sku_id"], sellers=signal["seller_org_ids"],
            detail={"pool_ids": [str(p) for p in signal["pool_ids"]], "count": signal["count"]},
        )
        if item:
            audit.record(conn, auth.SYSTEM, "review.collusion_signal", "review_item", item["id"], {"code": signal["code"], "count": signal["count"]})
            created.append(item)
    return created


# ---------- 검토 대기함 ----------

ACTIONS = {
    "OFFER_BLOCKED": {"RELEASE": "RELEASED", "UPHOLD": "UPHELD"},
    "SUBSTITUTE_OFFER": {"DISMISS": "DISMISSED"},
    "OUTSIDE_TEXT": {"DISMISS": "DISMISSED", "CONFIRM": "CONFIRMED"},
    "COLLUSION_SIGNAL": {"DISMISS": "DISMISSED", "CONFIRM": "CONFIRMED"},
}


def list_items(conn: Conn, actor: Actor, *, status: str | None = "OPEN") -> list[dict[str, Any]]:
    require_operator(actor)
    return all_(conn, "SELECT * FROM review_items WHERE (%s::text IS NULL OR status = %s) ORDER BY created_at, id", (status, status))


def decide(conn: Conn, actor: Actor, item_id: object, *, action: str, note: str) -> dict[str, Any]:
    """검토 항목을 처리한다. 운영자(사람)만, 이유를 적어야 한다."""
    require_operator(actor)
    require_human(actor, "검토 처리")
    if not note.strip():
        raise errors.invalid("처리 이유를 적어야 합니다.")
    item = one(conn, "SELECT * FROM review_items WHERE id = %s FOR UPDATE", (item_id,))
    if item is None:
        raise errors.not_found("검토 항목")
    if item["status"] != "OPEN":
        raise errors.conflict("already_decided", "이미 처리된 항목입니다.")
    new_status = ACTIONS[item["kind"]].get(action)
    if new_status is None:
        raise errors.invalid(f"이 항목에 할 수 있는 처리는 {', '.join(ACTIONS[item['kind']])}입니다.")
    now = clock.now()
    if item["kind"] == "OFFER_BLOCKED" and action == "RELEASE":
        if not guardrails.can_release(item["reason_codes"]):
            raise errors.conflict("hard_block", "사람도 풀 수 없는 차단입니다. 공급자가 제안을 고쳐 다시 내야 합니다.", reasons=item["reason_codes"])
        conn.execute(
            "INSERT INTO offer_verdicts (offer_id, status, reason_codes, require_human, engine, decided_by, created_at) VALUES (%s,'PASSED',%s,false,'human',%s,%s)",
            (item["offer_id"], ["HUMAN_RELEASE"] + list(item["reason_codes"]), actor.id, now),
        )
    if item["kind"] == "COLLUSION_SIGNAL" and action == "CONFIRM":
        # 확인된 공급자의 상품을 멈춘다. 진행 중인 견적 요청도 닫는다.
        conn.execute("UPDATE seller_products SET status = 'PAUSED' WHERE sku_id = %s AND seller_org_id = ANY(%s)", (item["sku_id"], item["seller_org_ids"]))
        conn.execute(
            "UPDATE rfqs SET status = 'EXPIRED', updated_at = %s WHERE seller_org_id = ANY(%s) AND status = ANY(%s) AND pool_id IN (SELECT id FROM pools WHERE sku_id = %s AND status = 'NEGOTIATING')",
            (now, item["seller_org_ids"], ["SENT", "ANSWERED", "ACCEPTED", "CLOSED"], item["sku_id"]),
        )
    row = one(conn, "UPDATE review_items SET status = %s, decided_by = %s, decided_at = %s, note = %s WHERE id = %s RETURNING *", (new_status, actor.id, now, note.strip(), item_id))
    audit.record(conn, actor, f"review.{action.lower()}", "review_item", item_id, {"kind": item["kind"], "reasons": item["reason_codes"], "note": note.strip()})
    return row


def metrics(conn: Conn, actor: Actor) -> dict[str, Any]:
    """가드레일이 얼마나 막고, 사람이 얼마나 풀었는지."""
    require_operator(actor)
    totals = one(
        conn,
        "SELECT count(*) FILTER (WHERE engine <> 'human')::int AS judged, count(*) FILTER (WHERE engine <> 'human' AND status = 'BLOCKED')::int AS blocked, "
        "count(*) FILTER (WHERE engine = 'human')::int AS released FROM offer_verdicts",
    )
    reasons = all_(conn, "SELECT reason, count(*)::int AS count FROM offer_verdicts, unnest(reason_codes) AS reason WHERE engine <> 'human' AND status = 'BLOCKED' GROUP BY reason ORDER BY count DESC, reason")
    items = all_(conn, "SELECT kind, status, count(*)::int AS count FROM review_items GROUP BY kind, status ORDER BY kind, status")
    judged = totals["judged"]
    return {
        "offers_judged": judged,
        "offers_blocked": totals["blocked"],
        "block_rate_bps": totals["blocked"] * 10_000 // judged if judged else 0,
        "human_releases": totals["released"],
        "blocked_by_reason": {r["reason"]: r["count"] for r in reasons},
        "review_items": items,
    }


hooks.register("offer.gate", gate)
hooks.register("offer.judged", on_judged)
hooks.register("text.screen", screen_text)
hooks.register("lock.guard", lock_guard)
hooks.register("negotiation.after_run", lambda conn, pool_id: scan_collusion(conn))
