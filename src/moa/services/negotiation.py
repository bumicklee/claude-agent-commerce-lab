"""v3: 공급자 상품, 견적 요청, 구조화 협상(최대 3라운드), 조건 확정.

흐름
1. open_negotiation: 수량이 충분히 모인 풀에 대해 조건이 맞는 공급자들에게 견적 요청(RFQ)을 만든다.
2. run: 라운드마다 오케스트레이터가 목표 단가를 보내고 공급 에이전트가 답한다. 모든 제안은 추가만 가능한 테이블에 남는다.
3. lock: 통과 판정을 받은 제안 가운데 가장 좋은 조건으로 확정하고, 참여마다 위임 검사를 다시 한다.

모델(오케스트레이터, 공급 에이전트)을 부르는 동안에는 트랜잭션을 열어 두지 않는다.
"""

from __future__ import annotations

from typing import Any, Callable

from psycopg.types.json import Jsonb

from moa import auth, clock, errors, hooks
from moa.agents import orchestrator, seller_agent
from moa.auth import Actor, require_human, require_operator, require_org
from moa.db.core import Conn, all_, one
from moa.domain.fingerprint import fingerprint
from moa.domain.money import Tier, landed_unit_price, validate_tiers, whole
from moa.domain.offer import MAX_ROUNDS, Candidate, Offer, Verdict, basic_verdict, pick_best
from moa.errors import RuleError
from moa.runtime import Runtime
from moa.services import approvals, audit, catalog, pools

RFQ_THRESHOLD_BPS = 8_000  # 목표 수량의 80%가 모이면 견적을 요청할 수 있다
OPEN_RFQ = ("SENT", "ANSWERED")

# ---------- 공급자 상품 ----------


def register_product(conn: Conn, actor: Actor, *, sku_id: object, list_unit_price: int, tiers: list[dict[str, int]], floor_unit_price: int, stock_cap: int, lead_time_days: int, min_moq: int = 1, shipping_fee_total: int = 0, concession_step: int = 300, regions: list[str] | None = None, default_terms: dict[str, Any] | None = None, reply_mode: str = "RULE", notes: str = "") -> dict[str, Any]:
    """공급자가 상품, 수량별 단가표, 하한가, 재고 한도를 등록한다. 하한가는 플랫폼만 알고 구매자에게 보여 주지 않는다."""
    org_id = require_org(actor, "SELLER")
    require_human(actor, "공급 상품 등록")
    catalog.get_sku(conn, sku_id)
    try:
        parsed = validate_tiers(list_unit_price, [Tier(t["min_quantity"], t["unit_price"]) for t in tiers])
        whole(floor_unit_price, "하한가", 1)
        whole(stock_cap, "재고 한도", 1, 10_000_000)
        whole(min_moq, "최소 주문 수량", 1, 10_000_000)
        whole(lead_time_days, "납기", 0, 365)
        whole(shipping_fee_total, "배송비", 0)
        whole(concession_step, "양보 폭", 0)
        lowest = parsed[-1].unit_price if parsed else list_unit_price
        if floor_unit_price > lowest:
            raise RuleError("하한가가 단가표의 가장 낮은 단가보다 높습니다.")
        if min_moq > stock_cap:
            raise RuleError("최소 주문 수량이 재고 한도보다 큽니다.")
    except (RuleError, KeyError, TypeError) as exc:
        raise errors.invalid(f"공급 상품의 조건이 규칙에 맞지 않습니다: {exc}") from None
    if reply_mode not in ("RULE", "MODEL", "MANUAL"):
        raise errors.invalid("응답 방식은 RULE, MODEL, MANUAL 가운데 하나여야 합니다.")
    if one(conn, "SELECT 1 FROM seller_products WHERE seller_org_id = %s AND sku_id = %s", (org_id, sku_id)):
        raise errors.conflict("product_exists", "이미 등록한 상품입니다.")
    row = one(
        conn,
        "INSERT INTO seller_products (seller_org_id, sku_id, list_unit_price, tiers, floor_unit_price, stock_cap, min_moq, lead_time_days, shipping_fee_total, "
        "concession_step, regions, default_terms, reply_mode, notes, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (org_id, sku_id, list_unit_price, Jsonb([{"min_quantity": t.min_quantity, "unit_price": t.unit_price} for t in parsed]), floor_unit_price, stock_cap, min_moq, lead_time_days, shipping_fee_total, concession_step, regions or ["KR-11"], Jsonb(default_terms or {}), reply_mode, notes, clock.now()),
    )
    audit.record(conn, actor, "seller_product.register", "seller_product", row["id"], {"sku_id": str(sku_id)})
    return row


def list_products(conn: Conn, actor: Actor) -> list[dict[str, Any]]:
    return all_(conn, "SELECT * FROM seller_products WHERE seller_org_id = %s ORDER BY created_at", (require_org(actor, "SELLER"),))


# ---------- 견적 요청 ----------


def open_negotiation(conn: Conn, actor: Actor, pool_id: object, *, force: bool = False) -> dict[str, Any]:
    if actor.kind != "system":
        require_operator(actor)
    pool = pools.get(conn, pool_id, for_update=True)
    if pool["status"] != "OPEN":
        raise errors.conflict("bad_status", "모집 중인 공동구매만 협상을 시작할 수 있습니다.")
    if not force and pool["current_quantity"] * 10_000 < pool["target_quantity"] * RFQ_THRESHOLD_BPS:
        raise errors.conflict("not_enough_demand", "목표 수량의 80%가 모여야 견적을 요청합니다.")
    if pool["current_quantity"] < 1:
        raise errors.conflict("not_enough_demand", "참여가 없는 공동구매입니다.")
    products = all_(conn, "SELECT * FROM seller_products WHERE sku_id = %s AND status = 'ACTIVE' AND %s = ANY(regions) ORDER BY created_at", (pool["sku_id"], pool["region"]))
    if not products:
        raise errors.conflict("no_sellers", "이 상품과 권역에 등록된 공급자가 없습니다.")
    now = clock.now()
    rfqs = [
        one(conn, "INSERT INTO rfqs (pool_id, seller_org_id, seller_product_id, requested_quantity, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s) RETURNING *", (pool_id, p["seller_org_id"], p["id"], pool["current_quantity"], now, now))
        for p in products
    ]
    conn.execute("UPDATE pools SET status = 'NEGOTIATING', updated_at = %s WHERE id = %s", (now, pool_id))
    audit.record(conn, actor, "negotiation.open", "pool", pool_id, {"rfqs": len(rfqs), "quantity": pool["current_quantity"]})
    return {"pool_id": pool_id, "rfqs": rfqs}


# ---------- 제안 저장과 판정 ----------


def _history(conn: Conn, rfq_id: object) -> list[dict[str, Any]]:
    return all_(conn, "SELECT * FROM negotiation_offers WHERE rfq_id = %s ORDER BY seq", (rfq_id,))


def _insert_offer(conn: Conn, rfq: dict[str, Any], *, sender_type: str, round_number: int, unit_price: int, min_moq: int, lead_time_days: int, quoted_pack_quantity: int, shipping_fee_total: int = 0, terms: dict[str, Any] | None = None, accepts: bool = False, rationale: str = "", is_substitute: bool = False, substitute_sku_id: object | None = None) -> dict[str, Any]:
    return one(
        conn,
        "INSERT INTO negotiation_offers (pool_id, rfq_id, seller_org_id, round_number, sender_type, is_substitute, substitute_sku_id, quoted_pack_quantity, min_moq, "
        "unit_price, shipping_fee_total, lead_time_days, terms_json, accepts, rationale, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (rfq["pool_id"], rfq["id"], rfq["seller_org_id"], round_number, sender_type, is_substitute, substitute_sku_id, quoted_pack_quantity, min_moq, unit_price, shipping_fee_total, lead_time_days, Jsonb(terms or {}), accepts, rationale, clock.now()),
    )


def judge(conn: Conn, offer_row: dict[str, Any]) -> Verdict:
    """제안 1건을 판정하고 기록한다. v4가 규칙 엔진을 등록했으면 그것을, 아니면 기본 검사를 쓴다."""
    gate = hooks.first("offer.gate")
    verdict = gate(conn, offer_row) if gate else basic_verdict(Offer.from_row(offer_row))
    conn.execute(
        "INSERT INTO offer_verdicts (offer_id, status, reason_codes, require_human, engine, created_at) VALUES (%s,%s,%s,%s,%s,%s)",
        (offer_row["id"], verdict.status, list(verdict.reason_codes), verdict.require_human, verdict.engine, clock.now()),
    )
    audit.record(conn, auth.SYSTEM, "offer.verdict", "offer", offer_row["id"], {"status": verdict.status, "reasons": list(verdict.reason_codes), "engine": verdict.engine})
    for after in hooks.handlers("offer.judged"):
        after(conn, offer_row, verdict)
    return verdict


def latest_verdict(conn: Conn, offer_id: object) -> dict[str, Any] | None:
    return one(conn, "SELECT * FROM offer_verdicts WHERE offer_id = %s ORDER BY id DESC LIMIT 1", (offer_id,))


def _set_rfq(conn: Conn, rfq_id: object, status: str) -> None:
    conn.execute("UPDATE rfqs SET status = %s, updated_at = %s WHERE id = %s", (status, clock.now(), rfq_id))


def _after_seller_offer(conn: Conn, rfq: dict[str, Any], offer_row: dict[str, Any], *, decline: bool) -> str:
    """공급자의 답을 판정하고 견적 요청의 상태를 정한다."""
    if decline:
        _set_rfq(conn, rfq["id"], "DECLINED")
        return "DECLINED"
    verdict = judge(conn, offer_row)
    if offer_row["accepts"] and verdict.passed:
        status = "ACCEPTED"
    elif offer_row["round_number"] >= MAX_ROUNDS:
        status = "CLOSED"
    else:
        status = "ANSWERED"
    _set_rfq(conn, rfq["id"], status)
    return status


def submit_seller_offer(conn: Conn, actor: Actor, rfq_id: object, *, unit_price: int, lead_time_days: int, min_moq: int | None = None, shipping_fee_total: int | None = None, terms: dict[str, Any] | None = None, accepts: bool = False, decline: bool = False, is_substitute: bool = False, substitute_sku_id: object | None = None, quoted_pack_quantity: int | None = None, rationale: str = "") -> dict[str, Any]:
    """공급자(사람)가 견적 요청에 직접 답한다. 답도 구조화된 제안이다."""
    org_id = require_org(actor, "SELLER")
    require_human(actor, "견적 직접 제출")
    rfq = one(conn, "SELECT * FROM rfqs WHERE id = %s AND seller_org_id = %s FOR UPDATE", (rfq_id, org_id))
    if rfq is None:
        raise errors.not_found("견적 요청")
    if rfq["status"] not in OPEN_RFQ:
        raise errors.conflict("rfq_closed", "이미 끝난 견적 요청입니다.")
    product = one(conn, "SELECT * FROM seller_products WHERE id = %s", (rfq["seller_product_id"],))
    sku = catalog.get_sku(conn, product["sku_id"])
    rounds = sum(1 for o in _history(conn, rfq_id) if o["sender_type"] != "ORCHESTRATOR")
    row = _insert_offer(
        conn, rfq, sender_type="SELLER_HUMAN", round_number=rounds + 1, unit_price=unit_price, min_moq=min_moq if min_moq is not None else product["min_moq"],
        lead_time_days=lead_time_days, quoted_pack_quantity=quoted_pack_quantity if quoted_pack_quantity is not None else sku["pack_quantity"],
        shipping_fee_total=shipping_fee_total if shipping_fee_total is not None else product["shipping_fee_total"], terms=terms if terms is not None else product["default_terms"],
        accepts=accepts, rationale=rationale, is_substitute=is_substitute, substitute_sku_id=substitute_sku_id,
    )
    audit.record(conn, actor, "offer.submit", "offer", row["id"], {"rfq_id": str(rfq_id), "round": rounds + 1})
    status = _after_seller_offer(conn, rfq, row, decline=decline)
    return {"offer": row, "rfq_status": status, "verdict": latest_verdict(conn, row["id"])}


# ---------- 협상 루프 ----------

SellerReply = Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]]


def _contexts(conn: Conn, rfq: dict[str, Any]) -> dict[str, Any]:
    pool = pools.get(conn, rfq["pool_id"])
    product = one(conn, "SELECT * FROM seller_products WHERE id = %s", (rfq["seller_product_id"],))
    sku = catalog.get_sku(conn, pool["sku_id"])
    history = _history(conn, rfq["id"])
    seller_offers = [o for o in history if o["sender_type"] != "ORCHESTRATOR"]
    asks = [o for o in history if o["sender_type"] == "ORCHESTRATOR"]
    return {"pool": pool, "product": product, "sku": sku, "history": history, "seller_offers": seller_offers, "asks": asks}


def _one_round(rt: Runtime, rfq_id: object, seller_reply: SellerReply) -> str:
    """견적 요청 1건의 라운드 1개: 오케스트레이터의 요청 → 공급 에이전트의 답. 끝난 뒤의 상태를 돌려준다."""
    with rt.db.tx() as conn:
        rfq = one(conn, "SELECT * FROM rfqs WHERE id = %s", (rfq_id,))
        if rfq["status"] not in OPEN_RFQ:
            return rfq["status"]
        c = _contexts(conn, rfq)
        screen = hooks.first("text.screen")  # v4: 공급자가 쓴 글을 모델에게 넘기기 전에 거른다
        seller_notes = screen(conn, c["product"]["notes"], source="seller_product", subject=str(c["product"]["id"])) if screen else c["product"]["notes"]
    pool, product, sku = c["pool"], c["product"], c["sku"]
    round_number = len(c["seller_offers"]) + 1
    if round_number > MAX_ROUNDS:
        with rt.db.tx() as conn:
            _set_rfq(conn, rfq_id, "CLOSED")
        return "CLOSED"
    if clock.now() >= pool["deadline_at"]:
        return "DEADLINE"
    if product["reply_mode"] == "MANUAL" and len(c["asks"]) >= round_number:
        return "WAITING_FOR_SELLER"  # 사람이 답할 차례다

    # 1) 오케스트레이터의 요청. 모델을 부르는 동안 트랜잭션은 닫혀 있다.
    ask_ctx = {
        "round_number": round_number,
        "max_rounds": MAX_ROUNDS,
        "sku_code": sku["code"],
        "reference_unit_price": sku["reference_unit_price"],
        "quantity": rfq["requested_quantity"],
        "last_seller_price": c["seller_offers"][-1]["unit_price"] if c["seller_offers"] else None,
        "last_target_price": c["asks"][-1]["unit_price"] if c["asks"] else None,
        "history": [{"round": o["round_number"], "sender": o["sender_type"], "unit_price": o["unit_price"]} for o in c["history"]],
        "seller_notes": seller_notes,
    }
    counter, origin = orchestrator.propose_counter(rt.llm, ask_ctx)
    with rt.db.tx() as conn:
        ask = _insert_offer(conn, rfq, sender_type="ORCHESTRATOR", round_number=round_number, unit_price=counter["target_unit_price"], min_moq=rfq["requested_quantity"], lead_time_days=pool["max_lead_time_days"], quoted_pack_quantity=sku["pack_quantity"], rationale=counter["rationale_code"])
        audit.record(conn, auth.SYSTEM, "offer.counter", "offer", ask["id"], {"round": round_number, "target_unit_price": counter["target_unit_price"], **origin})
    if product["reply_mode"] == "MANUAL":
        return "WAITING_FOR_SELLER"

    # 2) 공급 에이전트의 답
    reply_ctx = {
        "list_unit_price": product["list_unit_price"],
        "tiers": product["tiers"],
        "floor_unit_price": product["floor_unit_price"],
        "concession_step": product["concession_step"],
        "quantity": rfq["requested_quantity"],
        "round_number": round_number,
        "target_unit_price": counter["target_unit_price"],
        "last_own_price": ask_ctx["last_seller_price"],
    }
    try:
        answer = seller_reply(product["reply_mode"], reply_ctx, rfq)
    except Exception as exc:  # noqa: BLE001 - 공급 에이전트의 어떤 실패든 이 견적 요청만 끝낸다
        with rt.db.tx() as conn:
            _set_rfq(conn, rfq_id, "EXPIRED")
            audit.record(conn, auth.SYSTEM, "negotiation.seller_failed", "rfq", rfq_id, {"error": type(exc).__name__, "round": round_number})
        return "EXPIRED"
    with rt.db.tx() as conn:
        rfq = one(conn, "SELECT * FROM rfqs WHERE id = %s FOR UPDATE", (rfq_id,))
        if rfq["status"] not in OPEN_RFQ:
            return rfq["status"]
        offer = _insert_offer(
            conn, rfq, sender_type="SELLER_AGENT", round_number=round_number, unit_price=answer["unit_price"], min_moq=product["min_moq"], lead_time_days=product["lead_time_days"],
            quoted_pack_quantity=sku["pack_quantity"], shipping_fee_total=product["shipping_fee_total"], terms=product["default_terms"], accepts=bool(answer.get("accepts")), rationale=str(answer.get("source", "")),
        )
        return _after_seller_offer(conn, rfq, offer, decline=bool(answer.get("decline")))


def run(rt: Runtime, actor: Actor, pool_id: object, *, seller_reply: SellerReply | None = None) -> dict[str, Any]:
    """열려 있는 견적 요청들에 대해 최대 3라운드까지 협상한다."""
    if actor.kind != "system":
        require_operator(actor)
    reply_fn: SellerReply = seller_reply or (lambda mode, ctx, rfq: seller_agent.reply(rt.llm, mode, ctx))
    with rt.db.tx() as conn:
        pool = pools.get(conn, pool_id)
        if pool["status"] != "NEGOTIATING":
            raise errors.conflict("bad_status", "협상 중인 공동구매가 아닙니다.")
        rfq_ids = [r["id"] for r in all_(conn, "SELECT id FROM rfqs WHERE pool_id = %s ORDER BY created_at, id", (pool_id,))]
    outcome: dict[str, str] = {}
    for _ in range(MAX_ROUNDS):
        progressed = False
        for rfq_id in rfq_ids:
            if outcome.get(str(rfq_id)) in (None, "ANSWERED", "SENT"):
                outcome[str(rfq_id)] = _one_round(rt, rfq_id, reply_fn)
                progressed = True
        if not progressed:
            break
    with rt.db.tx() as conn:
        audit.record(conn, actor, "negotiation.run", "pool", pool_id, {"rfqs": outcome})
        for after in hooks.handlers("negotiation.after_run"):
            after(conn, pool_id)
        return status(conn, pool_id)


def status(conn: Conn, pool_id: object) -> dict[str, Any]:
    rfqs = all_(conn, "SELECT r.*, o.name AS seller_name FROM rfqs r JOIN organizations o ON o.id = r.seller_org_id WHERE r.pool_id = %s ORDER BY r.created_at, r.id", (pool_id,))
    offers = all_(
        conn,
        "SELECT o.*, v.status AS verdict_status, v.reason_codes, v.require_human, v.engine FROM negotiation_offers o "
        "LEFT JOIN LATERAL (SELECT * FROM offer_verdicts WHERE offer_id = o.id ORDER BY id DESC LIMIT 1) v ON true WHERE o.pool_id = %s ORDER BY o.seq",
        (pool_id,),
    )
    return {"pool_id": pool_id, "rfqs": rfqs, "offers": offers}


def rfqs_for_seller(conn: Conn, actor: Actor) -> list[dict[str, Any]]:
    org_id = require_org(actor, "SELLER")
    rows = all_(conn, "SELECT * FROM rfqs WHERE seller_org_id = %s ORDER BY created_at DESC", (org_id,))
    for row in rows:
        row["offers"] = _history(conn, row["id"])
    return rows


# ---------- 조건 확정 ----------


def candidates(conn: Conn, pool_id: object) -> list[tuple[Candidate, dict[str, Any]]]:
    """견적 요청마다 공급자의 마지막 제안 가운데 통과 판정을 받은 것."""
    rows = all_(
        conn,
        "SELECT DISTINCT ON (o.rfq_id) o.*, p.stock_cap FROM negotiation_offers o JOIN rfqs r ON r.id = o.rfq_id JOIN seller_products p ON p.id = r.seller_product_id "
        "WHERE o.pool_id = %s AND o.sender_type <> 'ORCHESTRATOR' AND r.status NOT IN ('DECLINED', 'EXPIRED') ORDER BY o.rfq_id, o.seq DESC",
        (pool_id,),
    )
    out = []
    for row in rows:
        verdict = latest_verdict(conn, row["id"])
        if verdict and verdict["status"] == "PASSED":
            out.append((Candidate(str(row["id"]), row["seq"], row["unit_price"], row["shipping_fee_total"], row["min_moq"], row["lead_time_days"], row["is_substitute"], row["stock_cap"]), row))
    return out


def lock_terms(pool_id: object, offer: dict[str, Any], quantity: int, unit_price: int) -> dict[str, Any]:
    """확정 단계에서 승인 대상이 되는 조건."""
    return {"stage": "LOCK", "pool_id": str(pool_id), "offer_id": str(offer["id"]), "quantity": quantity, "unit_price": unit_price, "amount": unit_price * quantity, "lead_time_days": offer["lead_time_days"], "is_substitute": offer["is_substitute"]}


def lock(conn: Conn, actor: Actor, pool_id: object, *, offer_id: object | None = None) -> dict[str, Any]:
    """조건을 확정한다. offer_id를 주면 그 제안으로(운영자가 고른 경우), 아니면 가장 좋은 제안으로.

    확정은 결제가 아니다. 참여마다 위임 검사를 다시 하고, 범위 안이면 결제 대기(CONFIRMED),
    넘으면 승인 대기로 둔다.
    """
    if actor.kind != "system":
        require_operator(actor)
    # 잠금 순서: 위임장 → 풀 → 참여. 참여한 조직들의 지금 살아 있는 위임장을 id 순서로 잠근다.
    peek = pools.get(conn, pool_id)
    mandate_rows = {
        str(r["buyer_org_id"]): r
        for r in all_(
            conn,
            "SELECT * FROM mandates WHERE sku_id = %s AND status = 'ACTIVE' AND buyer_org_id IN "
            "(SELECT buyer_org_id FROM participations WHERE pool_id = %s AND status = 'JOINED') ORDER BY id FOR UPDATE",
            (peek["sku_id"], pool_id),
        )
    }
    pool = pools.get(conn, pool_id, for_update=True)
    if pool["status"] != "NEGOTIATING":
        raise errors.conflict("bad_status", "협상 중인 공동구매만 확정할 수 있습니다.")
    found = candidates(conn, pool_id)
    quantity = pool["current_quantity"]
    if offer_id is not None:
        chosen = next((row for cand, row in found if cand.offer_id == str(offer_id)), None)
        if chosen is None:
            raise errors.conflict("offer_not_eligible", "통과 판정을 받은 마지막 제안만 고를 수 있습니다.")
        if chosen["min_moq"] > quantity:
            raise errors.conflict("below_moq", "모인 수량이 이 제안의 최소 주문 수량보다 적습니다.")
        skipped: dict[str, str] = {}
    else:
        best, skipped = pick_best([cand for cand, _ in found], quantity=quantity, max_lead_time_days=pool["max_lead_time_days"])
        if best is None:
            code = "below_moq" if "BELOW_MOQ" in skipped.values() else "no_eligible_offer"
            raise errors.conflict(code, "확정할 수 있는 제안이 없습니다. 연장하거나, 합치거나, 취소하세요.", skipped=skipped)
        chosen = next(row for cand, row in found if cand.offer_id == best.offer_id)

    for guard in hooks.handlers("lock.guard"):  # v4: 담합 신호가 열려 있으면 여기서 멈춘다
        guard(conn, pool, chosen)
    now = clock.now()
    price = landed_unit_price(chosen["unit_price"], chosen["shipping_fee_total"], quantity)
    parts = all_(conn, "SELECT * FROM participations WHERE pool_id = %s AND status = ANY(%s) ORDER BY created_at, id FOR UPDATE", (pool_id, ["JOINED", "PENDING_APPROVAL"]))
    summary = {"CONFIRMED": 0, "PENDING_APPROVAL": 0, "EXCLUDED": 0, "WITHDRAWN": 0}
    removed = 0
    for part in parts:
        if part["status"] == "PENDING_APPROVAL":
            # 참여 단계의 승인을 기다리던 건은 확정에 들어가지 못한다.
            conn.execute("UPDATE approval_requests SET status = 'EXPIRED', note = '공동구매가 확정됨' WHERE participation_id = %s AND status = 'PENDING'", (part["id"],))
            conn.execute("UPDATE participations SET status = 'WITHDRAWN', updated_at = %s WHERE id = %s", (now, part["id"]))
            summary["WITHDRAWN"] += 1
            continue
        mandate_row = mandate_rows.get(str(part["buyer_org_id"]))
        if mandate_row is None:
            # 위임장이 끊겼다. 끊긴 위임장으로는 결제 단계에 들어가지 못한다.
            conn.execute("UPDATE participations SET status = 'EXCLUDED', updated_at = %s WHERE id = %s", (now, part["id"]))
            audit.record(conn, auth.SYSTEM, "participation.exclude", "participation", part["id"], {"reason": "MANDATE_REVOKED"})
            removed += part["quantity"]
            summary["EXCLUDED"] += 1
            continue
        if str(mandate_row["id"]) != str(part["mandate_id"]):
            conn.execute("UPDATE participations SET mandate_id = %s WHERE id = %s", (mandate_row["id"], part["id"]))
        decision = pools.decide(conn, mandate_row, unit_price=price, quantity=part["quantity"], now=now, exclude_participation=part["id"], is_substitute=chosen["is_substitute"], lead_time_days=chosen["lead_time_days"])
        if decision.outcome == "ALLOW":
            conn.execute("UPDATE participations SET status = 'CONFIRMED', committed_unit_price = %s, updated_at = %s WHERE id = %s", (price, now, part["id"]))
            summary["CONFIRMED"] += 1
        elif decision.outcome == "NEEDS_APPROVAL":
            conn.execute("UPDATE participations SET status = 'PENDING_APPROVAL', updated_at = %s WHERE id = %s", (now, part["id"]))
            approvals.create_request(conn, auth.SYSTEM, participation=part, stage="LOCK", reasons=list(decision.reasons), terms=lock_terms(pool_id, chosen, part["quantity"], price))
            summary["PENDING_APPROVAL"] += 1
        else:
            conn.execute("UPDATE participations SET status = 'EXCLUDED', updated_at = %s WHERE id = %s", (now, part["id"]))
            audit.record(conn, auth.SYSTEM, "participation.exclude", "participation", part["id"], {"reason": list(decision.reasons)})
            removed += part["quantity"]
            summary["EXCLUDED"] += 1
    terms = {"pool_id": str(pool_id), "offer_id": str(chosen["id"]), "seller_org_id": str(chosen["seller_org_id"]), "unit_price": price, "lead_time_days": chosen["lead_time_days"], "terms": chosen["terms_json"], "is_substitute": chosen["is_substitute"]}
    conn.execute(
        "UPDATE pools SET status = 'LOCKED', locked_offer_id = %s, seller_org_id = %s, buyer_unit_price = %s, seller_unit_price = %s, offer_version = %s, "
        "locked_terms_fingerprint = %s, locked_at = %s, current_quantity = current_quantity - %s, updated_at = %s WHERE id = %s",
        (chosen["id"], chosen["seller_org_id"], price, price, chosen["seq"], fingerprint(terms), now, removed, now, pool_id),
    )
    conn.execute("UPDATE rfqs SET status = 'CLOSED', updated_at = %s WHERE pool_id = %s AND status = ANY(%s)", (now, pool_id, list(OPEN_RFQ)))
    audit.record(conn, actor, "pool.lock", "pool", pool_id, {**terms, "fingerprint": fingerprint(terms), "participations": summary, "skipped": skipped})
    for after in hooks.handlers("pool.locked"):  # v7: 후발 참여 창을 연다
        after(conn, pool_id)
    below = (quantity - removed) < chosen["min_moq"]
    return {"pool": pools.get(conn, pool_id), "terms": terms, "participations": summary, "below_moq_after_exclusion": below}


def _current_lock_terms(conn: Conn, request: dict[str, Any], pool: dict[str, Any], part: dict[str, Any]) -> dict[str, Any] | None:
    """승인 요청이 가리키는 확정 조건이 지금도 그대로인지 확인할 때 쓴다."""
    if pool.get("locked_offer_id") is None or pool["status"] != "LOCKED":
        return None
    offer = one(conn, "SELECT * FROM negotiation_offers WHERE id = %s", (pool["locked_offer_id"],))
    return lock_terms(pool["id"], offer, part["quantity"], pool["buyer_unit_price"])


hooks.register("approvals.current_terms", _current_lock_terms)
