"""v8: 구매자 화면. 규칙은 API에 있고, 여기서는 부르고 그리기만 한다."""

from __future__ import annotations

import secrets
from datetime import timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import Response

from moa import clock
from moa.web import core, queries
from moa.web.core import WebError, act, get, go, integer, render

router = APIRouter(prefix="/app", include_in_schema=False)


def _notes(ctx: core.Ctx) -> list:
    result = core.call(ctx, "GET", "/v1/notifications", params={"limit": 5})  # v9가 없으면 404
    return result.data["items"] if result.ok else []


@router.get("")
def dashboard(request: Request) -> Response:
    ctx = core.need(request)
    if ctx.kind == "SELLER":
        return go("/app/seller")
    with ctx.rt.db.tx() as conn:
        parts = queries.buyer_participations(conn, ctx.org_id)
    approvals = get(ctx, "/v1/approvals", status="PENDING")
    todo = [p for p in parts if p["status"] == "CONFIRMED" and p["pool_status"] == "LOCKED" and p["pay_status"] in (None, "READY", "FAILED") and p["joined_via"] != "REORDER"]
    return render(ctx, "buyer_dashboard.html", parts=parts[:6], approvals=approvals, todo=todo, mandates=core.name_skus(ctx, get(ctx, "/v1/mandates")), notes=_notes(ctx))


# ---------- 구매 의도와 위임장 ----------


@router.get("/intents")
def intents(request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    return render(ctx, "buyer_intents.html", intents=core.name_skus(ctx, get(ctx, "/v1/intents")), skus=get(ctx, "/v1/skus"), preview=None)


@router.post("/intents")
def intents_post(request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    data = core.form(ctx)
    body = {"max_unit_price": integer(data, "max_unit_price", "상한 단가"), "cycle_days": integer(data, "cycle_days", "주기", required=False)}
    if data.get("text", "").strip():
        body["text"] = data["text"].strip()
    else:
        body.update(sku_id=data.get("sku_id", ""), quantity=integer(data, "quantity", "수량"))
    if data.get("do") == "preview":
        result = core.call(ctx, "POST", "/v1/intents/preview", json=body)
        return render(ctx, "buyer_intents.html", intents=core.name_skus(ctx, get(ctx, "/v1/intents")), skus=get(ctx, "/v1/skus"), preview=result.data if result.ok else None, error="" if result.ok else result.message, old=data)
    return act(ctx, "POST", "/v1/intents", "/app/intents", "구매 의도를 등록했습니다.", json=body)


@router.get("/mandates")
def mandates(request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    return render(ctx, "buyer_mandates.html", mandates=core.name_skus(ctx, get(ctx, "/v1/mandates")), skus=get(ctx, "/v1/skus"))


@router.post("/mandates")
def mandates_post(request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    data = core.form(ctx)
    if data.get("signed") != "yes":
        return go("/app/mandates", err="위임 범위를 읽고 서명 칸에 표시해야 합니다.")
    days = integer(data, "valid_days", "유효 기간")
    body = {
        "sku_id": data.get("sku_id", ""), "max_unit_price": integer(data, "max_unit_price", "상한 단가"), "max_order_amount": integer(data, "max_order_amount", "1회 한도"),
        "monthly_limit": integer(data, "monthly_limit", "월 한도"), "max_lead_time_days": integer(data, "max_lead_time_days", "납기"),
        "allow_substitute": data.get("allow_substitute") == "yes", "auto_approve": data.get("auto_approve") == "yes", "replace": data.get("replace") == "yes",
        "expires_at": (clock.now() + timedelta(days=days)).isoformat(),
    }
    return act(ctx, "POST", "/v1/mandates", "/app/mandates", "위임장에 서명했습니다.", json=body)


@router.post("/mandates/{mandate_id}/revoke")
def mandate_revoke(mandate_id: str, request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    core.form(ctx)
    return act(ctx, "POST", f"/v1/mandates/{mandate_id}/revoke", "/app/mandates", "위임장을 끊었습니다. 이 상품은 더는 자동으로 참여하거나 결제하지 않습니다.")


# ---------- 참여 ----------


@router.get("/pools")
def pools(request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    return render(ctx, "buyer_pools.html", pools=get(ctx, "/v1/pools", status="OPEN"), late=get(ctx, "/v1/late-joinable"), mandates=get(ctx, "/v1/mandates"))


@router.post("/pools/{pool_id}/join")
def join(pool_id: str, request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    data = core.form(ctx)
    path = f"/v1/pools/{pool_id}/late-join" if data.get("late") == "yes" else f"/v1/pools/{pool_id}/join"
    result = core.call(ctx, "POST", path, json={"quantity": integer(data, "quantity", "수량")})
    if not result.ok:
        return go("/app/pools", err=result.message)
    return go("/app/participations", msg="참여했습니다." + (" " + result.data["notice"] if isinstance(result.data, dict) and result.data.get("notice") else ""))


@router.get("/participations")
def participations(request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    with ctx.rt.db.tx() as conn:
        parts = queries.buyer_participations(conn, ctx.org_id)
    return render(ctx, "buyer_participations.html", parts=parts)


def _mine(ctx: core.Ctx, participation_id: str) -> dict:
    with ctx.rt.db.tx() as conn:
        part = queries.buyer_participation(conn, ctx.org_id, participation_id)
    if part is None:
        raise core.not_found()
    return part


@router.get("/participations/{participation_id}")
def participation(participation_id: str, request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    part = _mine(ctx, participation_id)
    refunds = [r for r in get(ctx, "/v1/refunds", pool_id=str(part["pool_id"])) if str(r["participation_id"]) == participation_id]
    return render(ctx, "buyer_participation.html", p=part, refunds=refunds, idem=secrets.token_urlsafe(18))


@router.post("/participations/{participation_id}/{action}")
def participation_action(participation_id: str, action: str, request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    data = core.form(ctx)
    back = f"/app/participations/{participation_id}"
    if action == "withdraw":
        return act(ctx, "POST", f"/v1/participations/{participation_id}/withdraw", "/app/participations", "참여를 철회했습니다.")
    if action == "receipt":
        return act(ctx, "POST", f"/v1/participations/{participation_id}/receipt", back, "수령을 확인했습니다.")
    if action == "dispute":
        return act(ctx, "POST", f"/v1/participations/{participation_id}/disputes", back, "분쟁을 접수했습니다. 운영자가 확인하는 동안 이 참여의 정산은 보류됩니다.", json={"reason": data.get("reason", "")})
    if action == "refund":
        body = {"kind": "FULL", "reason": data.get("reason", "")}  # 구매자가 직접 할 수 있는 것은 발주 전 전액 취소뿐이다
        return act(ctx, "POST", f"/v1/participations/{participation_id}/refunds", back, "환불을 요청했습니다.", json=body, headers={"Idempotency-Key": data.get("idem", "") or secrets.token_urlsafe(18)})
    raise core.not_found()


# ---------- 승인 대기함 ----------


@router.get("/approvals")
def approvals(request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    show = request.query_params.get("show", "PENDING")
    return render(ctx, "buyer_approvals.html", items=get(ctx, "/v1/approvals", status=None if show == "ALL" else "PENDING"), show=show)


@router.post("/approvals/{request_id}/decide")
def approval_decide(request_id: str, request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    data = core.form(ctx)
    approve = data.get("decision") == "approve"
    return act(ctx, "POST", f"/v1/approvals/{request_id}/decide", "/app/approvals", "승인했습니다." if approve else "거부했습니다.", json={"approve": approve, "note": data.get("note", "")})


# ---------- 결제 ----------


@router.get("/pay/return")
def pay_return(request: Request) -> Response:
    """결제창에서 돌아오는 곳. 결제창이 준 결과를 믿지 않고 서버가 결제사에 다시 묻는다."""
    ctx = core.need(request, "BUYER")
    payment_id = request.query_params.get("paymentId", "")
    with ctx.rt.db.tx() as conn:
        pay = queries.buyer_payment(conn, ctx.org_id, payment_id)
    if pay is None:
        raise core.not_found()
    result = core.call(ctx, "POST", f"/v1/payments/{payment_id}/confirm")
    status = result.data.get("status") if result.ok and isinstance(result.data, dict) else None
    back = f"/app/participations/{pay['participation_id']}"
    if status == "PAID":
        return go(f"/app/payments/{payment_id}/receipt", msg="결제가 끝났습니다.")
    if status == "MISMATCH":
        return go(back, err="결제 금액이 주문과 달라 확정하지 않았습니다. 운영자가 확인한 뒤 돌려 드립니다.")
    return go(back, err="결제가 끝나지 않았습니다. 다시 시도할 수 있습니다." if result.ok else result.message)


@router.get("/pay/{participation_id}")
def pay(participation_id: str, request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    part = _mine(ctx, participation_id)
    result = core.call(ctx, "POST", f"/v1/participations/{participation_id}/checkout")
    if not result.ok:
        return go(f"/app/participations/{participation_id}", err=result.message)
    prepared = result.data
    back = f"{core.base_url(request)}/app/pay/return?" + urlencode({"paymentId": prepared["payment_id"]})
    fake = prepared["config"]["provider"] == "fake"
    mock_url = ""
    if fake:
        mock_url = prepared["config"]["mock_checkout_url"] + "?" + urlencode({"paymentId": prepared["payment_id"], "totalAmount": prepared["amount"], "orderName": prepared["order_name"], "redirect": back})
    return render(
        ctx, "buyer_pay.html", p=part, prepared=prepared, fake=fake, mock_url=mock_url, return_url=back,
        csp=None if fake else core.PORTONE_CSP,
    )


@router.get("/payments")
def payments(request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    return render(ctx, "buyer_payments.html", payments=get(ctx, "/v1/payments"))


@router.get("/payments/{payment_id}/receipt")
def receipt(payment_id: str, request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    with ctx.rt.db.tx() as conn:
        pay = queries.buyer_payment(conn, ctx.org_id, payment_id)
    if pay is None or pay["status"] not in ("PAID", "PARTIAL_CANCELLED", "CANCELLED"):
        raise core.not_found()
    return render(ctx, "buyer_receipt.html", pay=pay)


# ---------- 정기 구매와 결제 수단 ----------


@router.get("/subscriptions")
def subscriptions(request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    config = get(ctx, "/v1/payments/config")
    fake = config["provider"] == "fake"
    return render(
        ctx, "buyer_subscriptions.html", subs=core.name_skus(ctx, get(ctx, "/v1/subscriptions")), keys=get(ctx, "/v1/billing-keys"), skus=get(ctx, "/v1/skus"), mandates=get(ctx, "/v1/mandates"),
        config=config, fake=fake, csp=None if fake else core.PORTONE_CSP,
    )


@router.post("/subscriptions")
def subscriptions_post(request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    data = core.form(ctx)
    body = {"sku_id": data.get("sku_id", ""), "quantity": integer(data, "quantity", "수량"), "interval_days": integer(data, "interval_days", "주기"), "first_run_in_days": integer(data, "first_run_in_days", "첫 실행") or 0}
    return act(ctx, "POST", "/v1/subscriptions", "/app/subscriptions", "정기 구매를 신청했습니다.", json=body)


@router.post("/subscriptions/{subscription_id}/{action}")
def subscription_action(subscription_id: str, action: str, request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    core.form(ctx)
    if action not in ("skip", "pause", "resume", "cancel"):
        raise core.not_found()
    done = {"skip": "다음 주기를 건너뜁니다.", "pause": "정기 구매를 멈췄습니다.", "resume": "정기 구매를 다시 시작했습니다.", "cancel": "정기 구매를 해지했습니다."}[action]
    return act(ctx, "POST", f"/v1/subscriptions/{subscription_id}/{action}", "/app/subscriptions", done)


@router.post("/billing-keys")
def billing_key_post(request: Request) -> Response:
    """결제 수단 등록. 카드 번호는 받지 않는다. 결제사가 내준 빌링키만 받는다."""
    ctx = core.need(request, "BUYER")
    data = core.form(ctx)
    billing_key = data.get("billing_key", "").strip()
    if data.get("mock") == "yes":
        gateway = ctx.rt.extras.get("gateway") or getattr(getattr(ctx.rt.provider, "fake_server", None), "gateway", None)
        if gateway is None:
            raise WebError(400, "모의 카드 등록은 가짜 결제사일 때만 됩니다")
        billing_key = gateway.issue_billing_key(customer_id=ctx.org_id)
    return act(ctx, "POST", "/v1/billing-keys", "/app/subscriptions", "결제 수단을 등록했습니다. 정기 구매에만 씁니다.", json={"billing_key": billing_key})


@router.post("/billing-keys/{key_id}/delete")
def billing_key_delete(key_id: str, request: Request) -> Response:
    ctx = core.need(request, "BUYER")
    core.form(ctx)
    return act(ctx, "DELETE", f"/v1/billing-keys/{key_id}", "/app/subscriptions", "결제 수단을 삭제했습니다.")


# ---------- 에이전트 ----------


@router.get("/agent-keys")
def agent_keys(request: Request) -> Response:
    ctx = core.need(request)
    return render(ctx, "agent_keys.html", keys=get(ctx, "/v1/agent-keys"), calls=get(ctx, "/v1/agent-calls"), new_key="")


@router.post("/agent-keys")
def agent_keys_post(request: Request) -> Response:
    ctx = core.need(request)
    data = core.form(ctx)
    result = core.call(ctx, "POST", "/v1/agent-keys", json={"name": data.get("name", "")})
    if not result.ok:
        return go("/app/agent-keys", err=result.message)
    # 키 원문은 이 응답에서 1번만 보여 준다. 주소에 싣지 않는다.
    response = render(ctx, "agent_keys.html", keys=get(ctx, "/v1/agent-keys"), calls=get(ctx, "/v1/agent-calls"), new_key=result.data["key"])
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/agent-keys/{key_id}/revoke")
def agent_key_revoke(key_id: str, request: Request) -> Response:
    ctx = core.need(request)
    core.form(ctx)
    return act(ctx, "DELETE", f"/v1/agent-keys/{key_id}", "/app/agent-keys", "키를 폐기했습니다. 이 키로는 바로 호출할 수 없습니다.")


@router.get("/notifications")
def notifications(request: Request) -> Response:
    ctx = core.need(request)
    result = core.call(ctx, "GET", "/v1/notifications", params={"limit": 100})
    return render(ctx, "notifications.html", items=result.data["items"] if result.ok else [], available=result.ok)


@router.post("/notifications/read")
def notifications_read(request: Request) -> Response:
    ctx = core.need(request)
    core.form(ctx)
    return act(ctx, "POST", "/v1/notifications/read", "/app/notifications", "모두 읽음으로 표시했습니다.")
