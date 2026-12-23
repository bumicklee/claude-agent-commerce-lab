"""v8: 운영자 화면. 로그인 화면과 쿠키가 일반 사용자와 따로다."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Request
from fastapi.responses import Response

from moa import clock, errors
from moa.services import webaccounts
from moa.web import core, queries
from moa.web.core import act, get, go, integer, render
from moa.web.public import _login, _logout, _reset_form

router = APIRouter(prefix="/admin", include_in_schema=False)


@router.get("/login")
def login(request: Request) -> Response:
    ctx = core.context(request, "ADMIN")
    if ctx.me:
        return go("/admin")
    return render(ctx, "admin_login.html")


@router.post("/login")
def login_post(request: Request) -> Response:
    return _login(request, "ADMIN", "admin_login.html", "/admin")


@router.post("/logout")
def logout(request: Request) -> Response:
    return _logout(request, "ADMIN", "/admin/login")


@router.get("/reset/{token}")
@router.post("/reset/{token}")
def reset(token: str, request: Request) -> Response:
    return _reset_form(request, token, "ADMIN", "/admin/login")


def _actor(ctx: core.Ctx):
    from moa.auth import Actor

    return Actor("user", str(ctx.me["user_id"]), ctx.org_id, "PLATFORM", ctx.me["role"], ctx.me["display_name"])


@router.get("")
def dashboard(request: Request) -> Response:
    ctx = core.need_admin(request)
    metrics = core.call(ctx, "GET", "/v1/ops/metrics")  # v9가 없으면 404
    with ctx.rt.db.tx() as conn:
        counts = queries.admin_counts(conn)
    return render(
        ctx, "admin_dashboard.html", counts=counts, metrics=metrics.data if metrics.ok else None, kill=get(ctx, "/v1/kill-switch"), identity=get(ctx, "/v1/ledger/identity"),
        review=get(ctx, "/v1/review/items", status="OPEN"), disputes=get(ctx, "/v1/disputes", status="OPEN"), anomalies=get(ctx, "/v1/recon/anomalies", status="OPEN"),
    )


@router.get("/orgs")
def orgs(request: Request) -> Response:
    ctx = core.need_admin(request)
    with ctx.rt.db.tx() as conn:
        rows = queries.admin_orgs(conn)
    return render(ctx, "admin_orgs.html", orgs=rows)


# ---------- 상품과 공동구매 ----------


@router.get("/pools")
def pools(request: Request) -> Response:
    ctx = core.need_admin(request)
    with ctx.rt.db.tx() as conn:
        rows = queries.admin_pools(conn)
    return render(ctx, "admin_pools.html", pools=rows, skus=get(ctx, "/v1/skus"))


@router.post("/skus")
def sku_post(request: Request) -> Response:
    ctx = core.need_admin(request)
    data = core.form(ctx)
    body = {
        "code": data.get("code", ""), "name": data.get("name", ""), "kind": data.get("kind", ""), "base_unit": data.get("base_unit", "ea"), "pack_quantity": integer(data, "pack_quantity", "묶음 수량"),
        "reference_unit_price": integer(data, "reference_unit_price", "기준 단가"), "aliases": [a.strip() for a in data.get("aliases", "").split(",") if a.strip()], "description": data.get("description", ""),
    }
    return act(ctx, "POST", "/v1/skus", "/admin/pools", "상품을 등록했습니다.", json=body)


@router.post("/pools")
def pool_post(request: Request) -> Response:
    ctx = core.need_admin(request)
    data = core.form(ctx)
    body = {
        "sku_id": data.get("sku_id", ""), "list_unit_price": integer(data, "list_unit_price", "기본 단가"), "tiers": core.tiers(data.get("tiers", "")), "target_quantity": integer(data, "target_quantity", "목표 수량"),
        "max_quantity": integer(data, "max_quantity", "최대 수량", required=False), "deadline_at": (clock.now() + timedelta(days=integer(data, "days", "모집 기간"))).isoformat(),
    }
    return act(ctx, "POST", "/v1/pools", "/admin/pools", "공동구매를 열었습니다.", json=body)


@router.get("/pools/{pool_id}")
def pool(pool_id: str, request: Request) -> Response:
    ctx = core.need_admin(request)
    with ctx.rt.db.tx() as conn:
        row = queries.admin_pool(conn, pool_id)
    if row is None:
        raise core.not_found()
    nego = core.call(ctx, "GET", f"/v1/pools/{pool_id}/negotiation")
    settle = core.call(ctx, "GET", f"/v1/pools/{pool_id}/settlement")
    ledger = core.call(ctx, "GET", f"/v1/pools/{pool_id}/ledger")
    spread = core.call(ctx, "GET", f"/v1/pools/{pool_id}/spread")
    audit = get(ctx, "/v1/audit", target_kind="pool", target_id=pool_id, limit=30)
    return render(ctx, "admin_pool.html", pool=row, nego=nego.data if nego.ok else None, settle=settle.data if settle.ok else None, ledger=ledger.data if ledger.ok else None, spread=spread.data if spread.ok else None, audit=audit)


POOL_ACTIONS = {
    "open": ("/open", None, "모집을 시작했습니다."),
    "negotiation-open": ("/negotiation/open", lambda d: {"force": d.get("force") == "yes"}, "견적 요청을 보냈습니다."),
    "negotiation-run": ("/negotiation/run", None, "협상을 진행했습니다."),
    "lock": ("/lock", lambda d: {"offer_id": d.get("offer_id") or None}, "조건을 확정했습니다. 참여마다 위임을 다시 검사했습니다."),
    "order": ("/order", lambda d: {"force": d.get("force") == "yes"}, "공급자에게 발주했습니다."),
    "cancel": ("/cancel", lambda d: {"reason": d.get("reason", "")}, "공동구매를 취소했습니다."),
    "cancel-after-lock": ("/cancel-after-lock", lambda d: {"reason": d.get("reason", "")}, "확정된 공동구매를 취소하고 환불을 시작했습니다."),
    "extend": ("/extend", lambda d: {"deadline_at": (clock.now() + timedelta(days=integer(d, "days", "연장 기간"))).isoformat()}, "마감을 늦췄습니다."),
    "late-join-close": ("/late-join-window", lambda d: {"until": None}, "후발 참여를 닫았습니다."),
    "settlement-approve": ("/settlement/approve", None, "정산을 승인했습니다."),
}


@router.post("/pools/{pool_id}/{action}")
def pool_action(pool_id: str, action: str, request: Request) -> Response:
    ctx = core.need_admin(request)
    data = core.form(ctx)
    if action not in POOL_ACTIONS:
        raise core.not_found()
    suffix, body, done = POOL_ACTIONS[action]
    return act(ctx, "POST", f"/v1/pools/{pool_id}{suffix}", f"/admin/pools/{pool_id}", done, json=body(data) if body else None)


# ---------- 검토, 분쟁, 정산, 대사 ----------


@router.get("/review")
def review(request: Request) -> Response:
    ctx = core.need_admin(request)
    show = request.query_params.get("show", "OPEN")
    return render(ctx, "admin_review.html", items=get(ctx, "/v1/review/items", status=None if show == "ALL" else "OPEN"), metrics=get(ctx, "/v1/review/metrics"), show=show)


@router.post("/review/scan")
def review_scan(request: Request) -> Response:
    ctx = core.need_admin(request)
    core.form(ctx)
    return act(ctx, "POST", "/v1/review/collusion-scan", "/admin/review", "담합 신호를 다시 살폈습니다.")


@router.post("/review/{item_id}/decide")
def review_decide(item_id: str, request: Request) -> Response:
    ctx = core.need_admin(request)
    data = core.form(ctx)
    return act(ctx, "POST", f"/v1/review/items/{item_id}/decide", "/admin/review", "검토 결과를 남겼습니다.", json={"action": data.get("action", ""), "note": data.get("note", "")})


@router.get("/disputes")
def disputes(request: Request) -> Response:
    ctx = core.need_admin(request)
    show = request.query_params.get("show", "OPEN")
    return render(ctx, "admin_disputes.html", items=get(ctx, "/v1/disputes", status=show), show=show)


@router.post("/disputes/{dispute_id}/resolve")
def dispute_resolve(dispute_id: str, request: Request) -> Response:
    ctx = core.need_admin(request)
    data = core.form(ctx)
    body = {"outcome": data.get("outcome", ""), "note": data.get("note", ""), "amount": integer(data, "amount", "환불 금액", required=data.get("outcome") == "REFUND_AMOUNT")}
    return act(ctx, "POST", f"/v1/disputes/{dispute_id}/resolve", "/admin/disputes", "분쟁을 처리했습니다.", json=body)


@router.get("/settlements")
def settlements(request: Request) -> Response:
    ctx = core.need_admin(request)
    with ctx.rt.db.tx() as conn:
        rows, payouts = queries.admin_settle_pools(conn), queries.admin_payouts(conn)
    return render(ctx, "admin_settlements.html", rows=rows, payouts=payouts)


@router.post("/payouts/{payout_id}/{action}")
def payout_action(payout_id: str, action: str, request: Request) -> Response:
    ctx = core.need_admin(request)
    data = core.form(ctx)
    if action == "paid":
        return act(ctx, "POST", f"/v1/payouts/{payout_id}/paid", "/admin/settlements", "송금 번호를 기록했습니다.", json={"transfer_ref": data.get("transfer_ref", "")})
    if action == "stop":
        return act(ctx, "POST", f"/v1/payouts/{payout_id}/stop", "/admin/settlements", "지급을 멈췄습니다.", json={"reason": data.get("reason", "")})
    raise core.not_found()


@router.get("/recon")
def recon(request: Request) -> Response:
    ctx = core.need_admin(request)
    show = request.query_params.get("show", "OPEN")
    with ctx.rt.db.tx() as conn:
        odd = queries.admin_mismatches(conn)
        runs = conn.execute("SELECT * FROM recon_runs ORDER BY id DESC LIMIT 10").fetchall()
    return render(ctx, "admin_recon.html", items=get(ctx, "/v1/recon/anomalies", status=show), odd=odd, runs=runs, identity=get(ctx, "/v1/ledger/identity"), show=show)


@router.post("/recon/run")
def recon_run(request: Request) -> Response:
    ctx = core.need_admin(request)
    core.form(ctx)
    return act(ctx, "POST", "/v1/recon/run", "/admin/recon", "대사를 돌렸습니다.")


@router.post("/recon/{anomaly_id}/resolve")
def recon_resolve(anomaly_id: int, request: Request) -> Response:
    ctx = core.need_admin(request)
    data = core.form(ctx)
    return act(ctx, "POST", f"/v1/recon/anomalies/{anomaly_id}/resolve", "/admin/recon", "불일치를 처리했습니다.", json={"note": data.get("note", ""), "release_hold": data.get("release_hold") == "yes"})


@router.post("/payments/{payment_id}/void-mismatch")
def void_mismatch(payment_id: str, request: Request) -> Response:
    ctx = core.need_admin(request)
    data = core.form(ctx)
    return act(ctx, "POST", f"/v1/payments/{payment_id}/void-mismatch", "/admin/recon", "결제사의 돈을 돌려주고 닫았습니다.", json={"reason": data.get("reason", "")})


# ---------- 긴급 정지, 감사 기록 ----------


@router.get("/safety")
def safety(request: Request) -> Response:
    ctx = core.need_admin(request)
    return render(ctx, "admin_safety.html", kill=get(ctx, "/v1/kill-switch"), log=get(ctx, "/v1/audit", target_kind="system", limit=20))


@router.post("/safety")
def safety_post(request: Request) -> Response:
    ctx = core.need_admin(request)
    data = core.form(ctx)
    on = data.get("enabled") == "yes"
    return act(ctx, "POST", "/v1/kill-switch", "/admin/safety", "긴급 정지를 켰습니다. 결제와 지급이 멈춥니다." if on else "긴급 정지를 풀었습니다.", json={"enabled": on, "reason": data.get("reason", "")})


@router.get("/audit")
def audit(request: Request) -> Response:
    ctx = core.need_admin(request)
    q = {k: request.query_params.get(k, "").strip() for k in ("target_kind", "target_id", "action")}
    return render(ctx, "admin_audit.html", rows=get(ctx, "/v1/audit", limit=200, **q), q=q)


# ---------- 문의, 발송함, 주기 작업 ----------


@router.get("/inquiries")
def inquiries(request: Request) -> Response:
    ctx = core.need_admin(request)
    with ctx.rt.db.tx() as conn:
        rows = webaccounts.list_inquiries(conn, _actor(ctx))
    return render(ctx, "admin_inquiries.html", items=rows)


@router.post("/inquiries/{inquiry_id}/answer")
def inquiry_answer(inquiry_id: int, request: Request) -> Response:
    ctx = core.need_admin(request)
    data = core.form(ctx)
    try:
        with ctx.rt.db.tx() as conn:
            webaccounts.answer_inquiry(conn, _actor(ctx), inquiry_id, answer=data.get("answer", ""), close=data.get("do") == "close")
    except errors.MoaError as exc:
        return go("/admin/inquiries", err=exc.message)
    return go("/admin/inquiries", msg="문의를 처리했습니다. 답변은 발송함에 쌓였습니다.")


@router.get("/outbox")
def outbox(request: Request) -> Response:
    ctx = core.need_admin(request)
    with ctx.rt.db.tx() as conn:
        rows = webaccounts.outbox(conn, _actor(ctx), to_email=request.query_params.get("to") or None)
    return render(ctx, "admin_outbox.html", rows=rows)


@router.get("/jobs")
def jobs(request: Request) -> Response:
    ctx = core.need_admin(request)
    result = core.call(ctx, "GET", "/v1/ops/jobs")
    notes = core.call(ctx, "GET", "/v1/notifications", params={"limit": 50})
    return render(ctx, "admin_jobs.html", jobs=result.data if result.ok else None, notes=notes.data["items"] if notes.ok else [])


@router.post("/jobs/tick")
def jobs_tick(request: Request) -> Response:
    ctx = core.need_admin(request)
    core.form(ctx)
    return act(ctx, "POST", "/v1/ops/tick", "/admin/jobs", "주기 작업을 1번 돌렸습니다.")
