"""v8: 화면. 브라우저가 하듯이 쿠키와 폼으로만 다닌다."""

from __future__ import annotations

import re
import uuid

import pytest
from fastapi.testclient import TestClient

from helpers import PASSWORD, locked_pool, paid_pool, shipped_pool

CSRF = re.compile(r'name="csrf" value="([^"]+)"')


@pytest.fixture()
def app(rt):
    from moa.api.app import create_app

    return create_app(rt)


class Browser:
    """쿠키를 가진 브라우저 1개."""

    def __init__(self, app) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.__enter__()

    def get(self, path: str, **kw):
        return self.client.get(path, **kw)

    def csrf(self, path: str) -> str:
        found = CSRF.search(self.client.get(path).text)
        assert found, f"{path}에 CSRF 값이 없습니다"
        return found.group(1)

    def post(self, path: str, data: dict | None = None, *, page: str | None = None, csrf: str | None = None):
        """page 화면에서 CSRF 값을 얻어 폼을 보낸다."""
        token = csrf if csrf is not None else self.csrf(page or path)
        return self.client.post(path, data={**(data or {}), "csrf": token})

    def close(self) -> None:
        self.client.__exit__(None, None, None)


@pytest.fixture()
def browser(app):
    made: list[Browser] = []

    def make() -> Browser:
        made.append(Browser(app))
        return made[-1]

    yield make
    for b in made:
        b.close()


def verified(world, actor) -> str:
    from moa.services import webaccounts

    email = world.email_of(actor)
    with world.db.tx() as conn:
        webaccounts.mark_verified(conn, email)
    return email


def signed_in(browser, world, actor, *, admin: bool = False) -> Browser:
    b = browser()
    path = "/admin/login" if admin else "/login"
    done = b.post(path, {"email": verified(world, actor), "password": PASSWORD})
    assert done.status_code == 303, done.text[:300]
    return b


def flash(response) -> str:
    """돌려보낸 주소에 실린 알림 문장."""
    from urllib.parse import parse_qs, urlparse

    q = parse_qs(urlparse(response.headers["location"]).query)
    return (q.get("msg") or q.get("err") or [""])[0]


def ok(response) -> None:
    assert response.status_code == 303 and "err=" not in response.headers["location"], flash(response) or response.text[:300]


# ---------- W1, W13 ----------


def test_W1_public_pages_open_without_login(browser, world):
    pool = world.pool(world.sku())
    b = browser()
    for path in ("/", "/pools", f"/pools/{pool['id']}", "/agents", "/terms", "/privacy", "/refund-policy", "/contact", "/signup", "/login", "/reset", "/admin/login"):
        page = b.get(path)
        assert page.status_code == 200, path
    detail = b.get(f"/pools/{pool['id']}").text
    assert "달성률" in detail and "가격 단계" in detail and "24,500원" in detail
    assert "후발 참여 고지" in b.get("/pools").text
    for path in ("/terms", "/privacy", "/refund-policy"):
        text = b.get(path).text
        assert "초안입니다" in text and "법률 자문이 아닙니다" in text
    assert b.get(f"/pools/{uuid.uuid4()}").status_code == 404
    assert b.get("/pools/not-a-uuid").status_code == 404
    sent = b.post("/contact", {"email": "visitor@example.com", "topic": "이용 문의", "message": "입점하고 싶습니다."})
    assert sent.status_code == 303 and "sent=" in sent.headers["location"]
    assert world.row("SELECT count(*)::int AS n FROM inquiries")["n"] == 1


def test_W13_security_headers(browser, world):
    b = browser()
    page = b.get("/")
    csp = page.headers["content-security-policy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp and "portone" not in csp
    assert page.headers["x-frame-options"] == "DENY" and page.headers["x-content-type-options"] == "nosniff" and page.headers["referrer-policy"] == "same-origin"
    assert "style=" not in page.text and "<script>" not in page.text  # CSP가 막는 인라인 스타일과 스크립트를 쓰지 않는다
    buyer = signed_in(browser, world, world.buyer())
    assert buyer.get("/app").headers["cache-control"] == "no-store"
    assert "content-security-policy" not in b.get("/healthz").headers


# ---------- W2~W4 ----------


def test_W2_signup_verify_login(browser, world):
    b = browser()
    form = {"kind": "BUYER", "org_name": "새 카페", "email": "new@example.com", "password": PASSWORD, "display_name": "새 사장", "agree": "yes"}
    assert b.post("/signup", {**form, "agree": ""}).status_code == 422
    done = b.post("/signup", form)
    assert done.status_code == 303 and done.headers["location"] == "/signup/sent"
    mail = world.row("SELECT * FROM outbox_mail WHERE to_email = 'new@example.com' AND kind = 'VERIFY'")
    link = re.search(r"/verify\?token=(\S+)", mail["body"]).group(1)
    # 확인 전에는 로그인할 수 없다
    early = b.post("/login", {"email": "new@example.com", "password": PASSWORD})
    assert early.status_code == 401 and "이메일 확인" in early.text
    assert b.get(f"/verify?token={link}").status_code == 303
    assert b.get(f"/verify?token={link}").status_code == 400  # 1번만 쓸 수 있다
    assert b.post("/login", {"email": "new@example.com", "password": PASSWORD}).status_code == 303
    assert "새 카페" in b.get("/app").text
    # 이미 가입한 주소로 다시 가입해도 화면은 같다
    again = browser().post("/signup", form)
    assert again.status_code == 303 and again.headers["location"] == "/signup/sent"
    assert world.row("SELECT count(*)::int AS n FROM users WHERE email = 'new@example.com'")["n"] == 1
    assert world.row("SELECT 1 FROM outbox_mail WHERE to_email = 'new@example.com' AND kind = 'ALREADY'")
    # 운영자 계정은 가입 화면으로 만들 수 없다
    assert browser().post("/signup", {**form, "kind": "PLATFORM", "email": "x@example.com"}).status_code == 422


def test_W3_login_throttle_and_cookie(browser, world):
    buyer = world.buyer()
    email = verified(world, buyer)
    b = browser()
    for _ in range(5):
        bad = b.post("/login", {"email": email, "password": "wrong-password-0000"})
        assert bad.status_code == 401 and "이메일 또는 비밀번호가 맞지 않습니다" in bad.text
    locked = b.post("/login", {"email": email, "password": PASSWORD})
    assert locked.status_code == 429
    # 없는 계정도 같은 문장으로 답한다
    assert "이메일 또는 비밀번호가 맞지 않습니다" in browser().post("/login", {"email": "nobody@example.com", "password": PASSWORD}).text
    from moa import clock

    clock.advance(minutes=16)
    done = b.post("/login", {"email": email, "password": PASSWORD})
    assert done.status_code == 303
    cookie = done.headers["set-cookie"].lower()
    assert "moa_session=" in cookie and "httponly" in cookie and "samesite=lax" in cookie
    assert b.get("/app").status_code == 200
    out = b.post("/logout", page="/app")
    assert out.status_code == 303
    assert world.row("SELECT count(*)::int AS n FROM sessions")["n"] == 0
    assert b.get("/app").status_code == 303  # 로그인 화면으로
    # 로그인 뒤에 갈 곳으로 바깥 주소를 받지 않는다
    hop = browser().post("/login", {"email": email, "password": PASSWORD, "next": "//evil.example.com"})
    assert hop.headers["location"] == "/app"


def test_W4_password_reset(browser, world):
    buyer = world.buyer()
    email = verified(world, buyer)
    old = signed_in(browser, world, buyer)
    b = browser()
    assert b.post("/reset", {"email": email}).headers["location"] == "/reset?sent=1"
    assert b.post("/reset", {"email": "nobody@example.com"}).headers["location"] == "/reset?sent=1"  # 답은 언제나 같다
    assert world.row("SELECT count(*)::int AS n FROM outbox_mail WHERE kind = 'RESET'")["n"] == 1
    token = re.search(r"/reset/(\S+)", world.row("SELECT body FROM outbox_mail WHERE kind = 'RESET'")["body"]).group(1)
    page = f"/reset/{token}"
    assert b.post(page, {"password": "short", "password2": "short"}).status_code == 422
    assert b.post(page, {"password": "NEW-FAKE-password-1", "password2": "NEW-FAKE-password-2"}).status_code == 422
    assert b.post(page, {"password": "NEW-FAKE-password-1", "password2": "NEW-FAKE-password-1"}).status_code == 303
    assert b.get(page).status_code == 400  # 1번만
    assert old.get("/app").status_code == 303  # 기존 세션이 끊겼다
    assert browser().post("/login", {"email": email, "password": PASSWORD}).status_code == 401
    assert browser().post("/login", {"email": email, "password": "NEW-FAKE-password-1"}).status_code == 303
    # 30분이 지난 주소는 쓸 수 없다
    from moa import clock

    b.post("/reset", {"email": email})
    late = re.search(r"/reset/(\S+)", world.row("SELECT body FROM outbox_mail WHERE kind = 'RESET' ORDER BY id DESC LIMIT 1")["body"]).group(1)
    clock.advance(minutes=31)
    assert b.get(f"/reset/{late}").status_code == 400


# ---------- W5 ----------


def test_W5_every_post_needs_csrf(app, browser, world):
    from moa.api.v8_web import is_page

    clients = {"/admin": signed_in(browser, world, world.operator(), admin=True), "/app/seller": signed_in(browser, world, world.seller()), "/app": signed_in(browser, world, world.buyer())}
    visitor = browser()
    visitor.get("/login")
    checked = 0
    from moa.web import admin, buyer, public, seller

    routes = [r for part in (public, buyer, seller, admin) for r in part.router.routes]
    for route in routes:
        methods = getattr(route, "methods", None) or set()
        if "POST" not in methods or not is_page(route.path):
            continue
        path = re.sub(r"\{(anomaly_id|inquiry_id)\}", "1", route.path)
        path = re.sub(r"\{action\}", "skip", path)
        path = re.sub(r"\{[a-z_]+\}", str(uuid.uuid4()), path)
        who = next((c for prefix, c in clients.items() if path.startswith(prefix) and not path.startswith(("/admin/login", "/admin/reset"))), visitor)
        for body in ({}, {"csrf": "wrong-value"}):
            response = who.client.post(path, data=body)
            assert response.status_code == 403, f"{path} {body} → {response.status_code}"
            assert "요청을 확인하지 못했습니다" in response.text
        checked += 1
    assert checked >= 35
    # 쿠키 없이 처음 보낸 요청도 막힌다
    assert browser().client.post("/login", data={"email": "a@example.com", "password": "x", "csrf": "anything"}).status_code == 403


# ---------- W6, W7 ----------


def test_W6_buyer_journey(browser, world, rt):
    sku = world.sku()
    pool = world.pool(sku)
    buyer = world.buyer("화면 카페")
    b = signed_in(browser, world, buyer)
    # 위임장 없이는 참여할 수 없다
    assert "위임장 먼저 서명" in b.get("/app/pools").text
    mandate = {"sku_id": str(sku["id"]), "max_unit_price": "28000", "max_order_amount": "1000000", "monthly_limit": "3000000", "max_lead_time_days": "14", "valid_days": "90", "auto_approve": "yes"}
    assert "err=" in b.post("/app/mandates", mandate).headers["location"]  # 서명 칸에 표시하지 않음
    ok(b.post("/app/mandates", {**mandate, "signed": "yes"}))
    assert "28,000원" in b.get("/app/mandates").text
    ok(b.post("/app/intents", {"text": "원두 1kg 20봉지", "max_unit_price": "27000", "do": "save"}))
    assert "원두 1kg 20봉지" in b.get("/app/intents").text
    ok(b.post(f"/app/pools/{pool['id']}/join", {"quantity": "20"}, page="/app/pools"))
    part = world.row("SELECT * FROM participations WHERE buyer_org_id = %s", (buyer.org_id,))
    assert part["status"] == "JOINED" and part["joined_via"] == "USER"
    assert "참여함" in b.get("/app/participations").text
    # 범위를 넘는 참여는 API가 거절하고, 화면은 그 문장을 보여 준다
    over = b.post(f"/app/pools/{pool['id']}/join", {"quantity": "999"}, page="/app/pools")
    assert "err=" in over.headers["location"]
    ok(b.post(f"/app/participations/{part['id']}/withdraw", page=f"/app/participations/{part['id']}"))
    assert world.row("SELECT status FROM participations WHERE id = %s", (part["id"],))["status"] == "WITHDRAWN"
    # 에이전트 키: 원문은 만든 직후 화면에만 보인다
    made = b.post("/app/agent-keys", {"name": "매장 에이전트"})
    key = re.search(r"moa_agent_[A-Za-z0-9_-]+", made.text).group(0)
    assert made.status_code == 200 and key not in b.get("/app/agent-keys").text
    key_id = world.row("SELECT id FROM agent_keys")["id"]
    ok(b.post(f"/app/agent-keys/{key_id}/revoke", page="/app/agent-keys"))
    # 위임장 끊기
    mandate_id = world.row("SELECT id FROM mandates WHERE buyer_org_id = %s", (buyer.org_id,))["id"]
    ok(b.post(f"/app/mandates/{mandate_id}/revoke", page="/app/mandates"))
    assert world.row("SELECT status FROM mandates WHERE id = %s", (mandate_id,))["status"] == "REVOKED"


def test_W6_approval_inbox_receipt_refund_dispute(browser, world, rt):
    w = shipped_pool(world)
    buyer, part = w["buyers"][0], w["parts"][0]
    b = signed_in(browser, world, buyer)
    page = f"/app/participations/{part['id']}"
    assert "가상택배" in b.get(page).text
    ok(b.post(f"{page}/receipt", page=page))
    assert world.row("SELECT status FROM participations WHERE id = %s", (part["id"],))["status"] == "RECEIVED"
    assert 'name="idem"' not in b.get(page).text  # 발주 뒤에는 환불 폼이 없다. 분쟁으로 요청한다
    assert "err=" in b.post(f"{page}/refund", {"kind": "FULL", "reason": "마음이 바뀜"}, page=page).headers["location"]
    assert w["payment_ids"][0] in b.get("/app/payments").text
    # 발주 전에는 직접 환불을 요청할 수 있다. 같은 폼을 2번 보내도 1번만 처리된다
    w2 = paid_pool(world, (10,), sku_code="CATFOOD-2KG", unit_price=19_800, buyers=[buyer])
    page2 = f"/app/participations/{w2['parts'][0]['id']}"
    idem = re.search(r'name="idem" value="([^"]+)"', b.get(page2).text).group(1)
    refund = {"kind": "FULL", "reason": "주문을 잘못 넣었습니다", "idem": idem}
    ok(b.post(f"{page2}/refund", refund, page=page2))
    ok(b.post(f"{page2}/refund", refund, page=page2))
    assert world.row("SELECT count(*)::int AS n FROM refunds WHERE participation_id = %s", (w2["parts"][0]["id"],))["n"] == 1
    receipt = b.get(f"/app/payments/{w2['payment_ids'][0]}/receipt").text
    assert "영수증" in receipt and "주문을 잘못 넣었습니다" in receipt and "198,000원" in receipt
    other = signed_in(browser, world, w["buyers"][1])
    other_page = f"/app/participations/{w['parts'][1]['id']}"
    ok(other.post(f"{other_page}/dispute", {"reason": "상자가 젖어 있었습니다"}, page=other_page))
    assert world.row("SELECT status FROM disputes")["status"] == "OPEN"


def test_W6_approval_inbox(browser, world, rt):
    from moa.services import approvals

    sku = world.sku()
    pool = world.pool(sku)
    buyer = world.buyer()
    world.mandate(buyer, sku, max_order_amount=300_000)
    with world.db.tx() as conn:
        key = approvals.issue_key(conn, buyer, name="에이전트")["key"]
        agent = approvals.actor_for_key(conn, key)
        out = approvals.join_or_ask(conn, agent, pool["id"], 30, via="AGENT")
    assert out["participation"]["status"] == "PENDING_APPROVAL"
    b = signed_in(browser, world, buyer)
    assert "승인을 기다리는 요청" in b.get("/app").text
    inbox = b.get("/app/approvals").text
    assert "이 조건으로 승인" in inbox and "30개" in inbox
    request_id = world.row("SELECT id FROM approval_requests")["id"]
    ok(b.post(f"/app/approvals/{request_id}/decide", {"decision": "approve", "note": "이번만"}, page="/app/approvals"))
    assert world.row("SELECT status FROM participations WHERE id = %s", (out["participation"]["id"],))["status"] == "JOINED"


def test_W7_checkout_page_and_csp(browser, world, rt):
    w = locked_pool(world, (20,))
    buyer, part = w["buyers"][0], w["parts"][0]
    b = signed_in(browser, world, buyer)
    page = b.get(f"/app/pay/{part['id']}")
    assert page.status_code == 200 and "480,000원" in page.text and "모의 결제창 열기" in page.text
    assert "portone" not in page.headers["content-security-policy"]  # 가짜 결제사일 때는 결제사 주소를 열지 않는다
    payment_id = world.row("SELECT payment_id FROM payments WHERE participation_id = %s", (part["id"],))["payment_id"]
    link = re.search(r'id="mock-pay" href="([^"]+)"', page.text).group(1).replace("&amp;", "&")
    assert link.startswith("http://127.0.0.1:") and "totalAmount=480000" in link
    # 결제창을 거치지 않고 돌아오면 결제되지 않는다
    early = b.get(f"/app/pay/return?paymentId={payment_id}")
    assert "err=" in early.headers["location"]
    assert world.row("SELECT status FROM participations WHERE id = %s", (part["id"],))["status"] == "CONFIRMED"
    rt.extras["gateway"].browser_pay(payment_id=payment_id, total_amount=480_000)
    done = b.get(f"/app/pay/return?paymentId={payment_id}")
    assert done.headers["location"].startswith(f"/app/payments/{payment_id}/receipt")
    assert world.row("SELECT status FROM participations WHERE id = %s", (part["id"],))["status"] == "PAID"
    # 포트원일 때의 화면: 결제창 스크립트와, 이 화면에만 열리는 CSP
    real = dict(rt.provider.checkout_config(), provider="portone", mock_checkout_url=None)
    w2 = locked_pool(world, (10,), sku_code="CATFOOD-2KG", unit_price=19_800, buyers=[buyer])
    original = rt.provider.checkout_config
    rt.provider.checkout_config = lambda: real
    try:
        page = b.get(f"/app/pay/{w2['parts'][0]['id']}")
        subs = b.get("/app/subscriptions")
    finally:
        rt.provider.checkout_config = original
    assert 'src="https://cdn.portone.io/v2/browser-sdk.js"' in page.text and "/static/checkout.js" in page.text and '"totalAmount": 198000' in page.text
    assert "https://cdn.portone.io" in page.headers["content-security-policy"]
    assert "billingKeyMethod" in subs.text and "https://cdn.portone.io" in subs.headers["content-security-policy"]
    assert "portone" not in b.get("/app/participations").headers["content-security-policy"]


def test_W6_subscription_and_mock_card(browser, world, rt):
    sku = world.sku()
    buyer = world.buyer()
    world.mandate(buyer, sku)
    b = signed_in(browser, world, buyer)
    ok(b.post("/app/billing-keys", {"mock": "yes"}, page="/app/subscriptions"))
    assert "····" in b.get("/app/subscriptions").text
    ok(b.post("/app/subscriptions", {"sku_id": str(sku["id"]), "quantity": "10", "interval_days": "30", "first_run_in_days": "30"}))
    sub = world.row("SELECT * FROM subscriptions")
    ok(b.post(f"/app/subscriptions/{sub['id']}/pause", page="/app/subscriptions"))
    assert world.row("SELECT status FROM subscriptions")["status"] == "PAUSED"
    key_id = world.row("SELECT id FROM billing_keys")["id"]
    ok(b.post(f"/app/billing-keys/{key_id}/delete", page="/app/subscriptions"))
    assert world.row("SELECT status FROM billing_keys")["status"] == "DELETED"


# ---------- W8 ----------


def test_W8_seller_journey(browser, world, rt):
    from moa.services import negotiation

    sku = world.sku()
    seller, rival = world.seller("화면 로스터리"), world.seller("다른 로스터리")
    s = signed_in(browser, world, seller)
    product = {"sku_id": str(sku["id"]), "list_unit_price": "26000", "tiers": "50:24800, 100:24000", "floor_unit_price": "21000", "stock_cap": "400", "lead_time_days": "5", "reply_mode": "MANUAL"}
    ok(s.post("/app/seller/products", product))
    assert "24,800원" in s.get("/app/seller/products").text
    assert s.post("/app/seller/products", {**product, "tiers": "엉뚱한 값"}).status_code == 422
    pool = world.pool(sku)
    buyer = world.buyer()
    world.mandate(buyer, sku, max_order_amount=5_000_000, monthly_limit=20_000_000)
    world.join(buyer, pool, 100)
    with world.db.tx() as conn:
        negotiation.open_negotiation(conn, world.operator(), pool["id"])
    rfq = world.row("SELECT id FROM rfqs WHERE seller_org_id = %s", (seller.org_id,))
    assert "요청 수량 100개" in s.get("/app/seller/rfqs").text
    ok(s.post(f"/app/seller/rfqs/{rfq['id']}/offers", {"unit_price": "24000", "lead_time_days": "5", "rationale": "100개 기준입니다", "do": "offer"}, page="/app/seller/rfqs"))
    assert world.row("SELECT unit_price FROM negotiation_offers WHERE sender_type = 'SELLER_HUMAN'")["unit_price"] == 24_000
    # 하한가 아래 제안은 규칙이 막고, 화면은 보냈다는 것만 알린다(막힌 것은 판정에 남는다)
    s.post(f"/app/seller/rfqs/{rfq['id']}/offers", {"unit_price": "20000", "lead_time_days": "5", "do": "offer"}, page="/app/seller/rfqs")
    assert world.row("SELECT status FROM offer_verdicts ORDER BY id DESC LIMIT 1")["status"] == "BLOCKED"
    # 발주와 출고, 정산
    w = paid_pool(world, (60, 40), sku_code="CATFOOD-2KG", unit_price=19_800)
    owner = signed_in(browser, world, w["seller"])
    assert "발주를 기다리는 중" in owner.get("/app/seller/orders").text
    from moa.services import settlement

    with world.db.tx() as conn:
        settlement.place_order(conn, world.operator(), w["pool"]["id"])
    ok(owner.post(f"/app/seller/orders/{w['pool']['id']}/ship", {"carrier": "가상택배", "tracking_no": "FAKE-0000-0002"}, page="/app/seller/orders"))
    assert "FAKE-0000-0002" in owner.get("/app/seller/orders").text
    assert "고양이 사료" in owner.get("/app/seller/settlements").text
    # 다른 공급자에게는 보이지 않고, 출고도 등록하지 못한다
    r = signed_in(browser, world, rival)
    assert "고양이 사료" not in r.get("/app/seller/orders").text and "FAKE-0000-0002" not in r.get("/app/seller/settlements").text
    assert "요청 수량" not in r.get("/app/seller/rfqs").text
    assert s.get("/app/seller").status_code == 200


# ---------- W9, W10 ----------


def test_W9_admin_journey(browser, world, rt):
    operator = world.operator()
    a = signed_in(browser, world, operator, admin=True)
    for path in ("/admin", "/admin/orgs", "/admin/pools", "/admin/review", "/admin/disputes", "/admin/settlements", "/admin/recon", "/admin/safety", "/admin/audit", "/admin/inquiries", "/admin/outbox", "/admin/jobs"):
        assert a.get(path).status_code == 200, path
    ok(a.post("/admin/skus", {"code": "TEA-100", "name": "가상 녹차 100g", "kind": "차", "base_unit": "g", "pack_quantity": "100", "reference_unit_price": "9000"}, page="/admin/pools"))
    sku = world.row("SELECT * FROM skus WHERE code = 'TEA-100'")
    ok(a.post("/admin/pools", {"sku_id": str(sku["id"]), "list_unit_price": "9000", "tiers": "20:8500, 50:8000", "target_quantity": "50", "days": "7"}))
    pool = world.row("SELECT * FROM pools WHERE sku_id = %s", (sku["id"],))
    assert pool["status"] == "OPEN"
    page = f"/admin/pools/{pool['id']}"
    assert "견적 요청 보내기" in a.get(page).text
    ok(a.post(f"{page}/extend", {"days": "10"}, page=page))
    ok(a.post(f"{page}/cancel", {"reason": "시연용 취소"}, page=page))
    assert world.row("SELECT status FROM pools WHERE id = %s", (pool["id"],))["status"] == "CANCELLED"
    # 확정부터 정산까지
    w = locked_pool(world, (60, 40))
    page = f"/admin/pools/{w['pool']['id']}"
    detail = a.get(page).text
    assert "공급자에게 발주" in detail and "오케스트레이터" in detail and "통과" in detail
    from moa.services import payments

    for buyer, part in zip(w["buyers"], w["parts"]):
        prepared = payments.prepare_checkout(rt, buyer, part["id"])
        rt.extras["gateway"].browser_pay(payment_id=prepared["payment_id"], total_amount=prepared["amount"])
        payments.confirm(rt, prepared["payment_id"])
    ok(a.post(f"{page}/order", page=page))
    from moa.services import settlement

    with world.db.tx() as conn:
        settlement.mark_shipped(conn, w["seller"], w["pool"]["id"], carrier="가상택배", tracking_no="FAKE-0000-0003")
        settlement.confirm_receipt(conn, w["buyers"][0], w["parts"][0]["id"])
        from moa.services import refunds

        refunds.open_dispute(conn, w["buyers"][1], w["parts"][1]["id"], reason="<b>젖은 상자</b>")
    assert "정산 승인" in a.get("/admin/settlements").text
    ok(a.post(f"{page}/settlement-approve", page="/admin/settlements"))
    payout = world.row("SELECT * FROM payouts")
    ok(a.post(f"/admin/payouts/{payout['id']}/paid", {"transfer_ref": "FAKE-TRANSFER-1"}, page="/admin/settlements"))
    assert world.row("SELECT status FROM payouts")["status"] == "PAID"
    disputes = a.get("/admin/disputes").text
    assert "&lt;b&gt;젖은 상자&lt;/b&gt;" in disputes and "<b>젖은 상자</b>" not in disputes
    dispute = world.row("SELECT id FROM disputes")
    ok(a.post(f"/admin/disputes/{dispute['id']}/resolve", {"outcome": "REFUND_FULL", "note": "사진 확인"}, page="/admin/disputes"))
    assert world.row("SELECT status FROM disputes")["status"] == "REFUNDED"
    ok(a.post("/admin/recon/run", page="/admin/recon"))
    ok(a.post("/admin/safety", {"enabled": "yes", "reason": "화면 시험"}))
    assert "긴급 정지 중" in a.get("/admin").text
    ok(a.post("/admin/safety", {"enabled": "no", "reason": "시험 끝"}))
    assert "pool.lock" in a.get("/admin/audit?action=pool.lock").text
    assert "항등식" in a.get("/admin").text and "어긋남" not in a.get("/admin").text
    # 문의에 답하면 발송함에 쌓인다
    from moa.services import webaccounts

    with world.db.tx() as conn:
        number = webaccounts.create_inquiry(conn, email="visitor@example.com", name="", topic="기타", message="입점 절차가 궁금합니다")
    ok(a.post(f"/admin/inquiries/{number}/answer", {"answer": "공급자로 가입하시면 됩니다.", "do": "answer"}, page="/admin/inquiries"))
    assert "공급자로 가입하시면 됩니다." in a.get("/admin/outbox?to=visitor@example.com").text


def test_W10_admin_is_separate(browser, world):
    operator, buyer = world.operator(), world.buyer()
    b = signed_in(browser, world, buyer)
    assert b.get("/admin").status_code == 303 and b.get("/admin").headers["location"] == "/admin/login"
    # 구매자 계정으로 운영자 로그인 화면에 들어갈 수 없다
    assert browser().post("/admin/login", {"email": world.email_of(buyer), "password": PASSWORD}).status_code == 401
    # 운영자 계정은 일반 로그인 화면으로 들어가지 못한다
    assert browser().post("/login", {"email": verified(world, operator), "password": PASSWORD}).status_code == 401
    a = signed_in(browser, world, operator, admin=True)
    cookie = a.client.cookies.jar
    names = {(c.name, c.path) for c in cookie}
    assert ("moa_admin", "/admin") in names and not any(n == "moa_session" for n, _ in names)
    assert a.get("/app").status_code == 303  # 운영자 쿠키는 일반 화면에서 통하지 않는다
    # 일반 화면의 세션 토큰을 운영자 쿠키 자리에 넣어도 통하지 않는다
    token = next(c.value for c in b.client.cookies.jar if c.name == "moa_session")
    forged = browser()
    forged.client.cookies.set("moa_admin", token, path="/admin")
    assert forged.get("/admin").status_code == 303


# ---------- W11, W12, W14 ----------


def test_W11_other_org_gets_404(browser, world, rt):
    w = paid_pool(world)
    mine, theirs = signed_in(browser, world, w["buyers"][0]), w["parts"][1]
    assert mine.get(f"/app/participations/{w['parts'][0]['id']}").status_code == 200
    assert mine.get(f"/app/participations/{theirs['id']}").status_code == 404
    assert mine.get(f"/app/payments/{w['payment_ids'][1]}/receipt").status_code == 404
    assert mine.get(f"/app/pay/{theirs['id']}").status_code == 404
    assert mine.get(f"/app/pay/return?paymentId={w['payment_ids'][1]}").status_code == 404
    done = mine.post(f"/app/participations/{theirs['id']}/receipt", page=f"/app/participations/{w['parts'][0]['id']}")
    assert "err=" in done.headers["location"]
    assert world.row("SELECT status FROM participations WHERE id = %s", (theirs["id"],))["status"] == "PAID"
    assert mine.get("/app/participations/not-a-uuid").status_code == 404


def test_W12_text_is_escaped(browser, world, rt):
    from moa.services import catalog

    attack = '<script>alert(1)</script><img src=x onerror=alert(1)>'
    with world.db.tx() as conn:
        sku = catalog.create_sku(conn, world.operator(), code="XSS-1", name=f"상품 {attack}", kind="시험", base_unit="ea", pack_quantity=1, reference_unit_price=1000, description=attack)
    pool = world.pool(sku, list_unit_price=1000, tiers=[], target_quantity=10)
    b = browser()
    for path in ("/", "/pools", f"/pools/{pool['id']}"):
        text = b.get(path).text
        assert "<script>alert(1)</script>" not in text and "<img src=x" not in text and "&lt;script&gt;" in text
    # 알림 문장(주소에 실려 오는 글)도 글로만 보인다
    assert "<script>" not in b.get("/login?err=%3Cscript%3Ealert(1)%3C/script%3E").text


def test_W14_roles(browser, world):
    b, s = signed_in(browser, world, world.buyer()), signed_in(browser, world, world.seller())
    assert b.get("/app/seller/products").status_code == 403 and b.get("/app/seller").status_code == 403
    assert s.get("/app/mandates").status_code == 403 and s.get("/app/pools").status_code == 403
    assert s.get("/app").headers["location"] == "/app/seller"
    assert browser().get("/app/mandates").headers["location"].startswith("/login?next=")
