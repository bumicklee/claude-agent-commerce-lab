"""v8: 공급자 화면. 단가표, 견적 요청함, 발주와 출고, 정산 내역."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import Response

from moa.web import core, queries
from moa.web.core import act, get, integer, render

router = APIRouter(prefix="/app/seller", include_in_schema=False)


@router.get("")
def dashboard(request: Request) -> Response:
    ctx = core.need(request, "SELLER")
    rfqs = get(ctx, "/v1/seller/rfqs")
    with ctx.rt.db.tx() as conn:
        orders = queries.seller_orders(conn, ctx.org_id)
    result = core.call(ctx, "GET", "/v1/notifications", params={"limit": 5})
    return render(ctx, "seller_dashboard.html", rfqs=[r for r in rfqs if r["status"] in ("SENT", "ANSWERED")], orders=orders, products=get(ctx, "/v1/seller/products"), notes=result.data["items"] if result.ok else [])


@router.get("/products")
def products(request: Request) -> Response:
    ctx = core.need(request, "SELLER")
    return render(ctx, "seller_products.html", products=core.name_skus(ctx, get(ctx, "/v1/seller/products")), skus=get(ctx, "/v1/skus"))


@router.post("/products")
def products_post(request: Request) -> Response:
    ctx = core.need(request, "SELLER")
    data = core.form(ctx)
    body = {
        "sku_id": data.get("sku_id", ""), "list_unit_price": integer(data, "list_unit_price", "기본 단가"), "tiers": core.tiers(data.get("tiers", "")),
        "floor_unit_price": integer(data, "floor_unit_price", "하한가"), "stock_cap": integer(data, "stock_cap", "재고 한도"), "lead_time_days": integer(data, "lead_time_days", "납기"),
        "reply_mode": data.get("reply_mode", "RULE"), "notes": data.get("notes", ""),
    }
    return act(ctx, "POST", "/v1/seller/products", "/app/seller/products", "단가표를 저장했습니다.", json=body)


@router.get("/rfqs")
def rfqs(request: Request) -> Response:
    ctx = core.need(request, "SELLER")
    return render(ctx, "seller_rfqs.html", rfqs=get(ctx, "/v1/seller/rfqs"))


@router.post("/rfqs/{rfq_id}/offers")
def offer(rfq_id: str, request: Request) -> Response:
    ctx = core.need(request, "SELLER")
    data = core.form(ctx)
    decline = data.get("do") == "decline"
    body = {
        "unit_price": integer(data, "unit_price", "단가", required=not decline) or 1, "lead_time_days": integer(data, "lead_time_days", "납기", required=not decline) or 1,
        "accepts": data.get("accepts") == "yes", "decline": decline, "rationale": data.get("rationale", ""),
    }
    return act(ctx, "POST", f"/v1/seller/rfqs/{rfq_id}/offers", "/app/seller/rfqs", "견적 요청을 사양했습니다." if decline else "제안을 보냈습니다. 규칙 검사를 통과해야 후보가 됩니다.", json=body)


@router.get("/orders")
def orders(request: Request) -> Response:
    ctx = core.need(request, "SELLER")
    with ctx.rt.db.tx() as conn:
        rows = queries.seller_orders(conn, ctx.org_id)
    return render(ctx, "seller_orders.html", orders=rows)


@router.post("/orders/{pool_id}/ship")
def ship(pool_id: str, request: Request) -> Response:
    ctx = core.need(request, "SELLER")
    data = core.form(ctx)
    return act(ctx, "POST", f"/v1/pools/{pool_id}/ship", "/app/seller/orders", "출고를 등록했습니다.", json={"carrier": data.get("carrier", ""), "tracking_no": data.get("tracking_no", "")})


@router.get("/settlements")
def settlements(request: Request) -> Response:
    ctx = core.need(request, "SELLER")
    with ctx.rt.db.tx() as conn:
        rows = queries.seller_settlements(conn, ctx.org_id)
    return render(ctx, "seller_settlements.html", rows=rows)
