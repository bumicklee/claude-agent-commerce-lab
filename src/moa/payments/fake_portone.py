"""가짜 포트원 서버. 127.0.0.1에서만 뜬다. 실제 돈은 움직이지 않는다.

공식 SDK가 읽을 수 있는 응답 모양을 그대로 돌려주므로, 어댑터(portone.py)는 실제 포트원과 같은 코드 경로를 지난다.
실제 포트원의 동작을 모두 흉내 내지는 않는다. 흉내 내는 범위는 docs/payments.md에 적었다.

SDK가 부르는 주소
  GET  /payments/{paymentId}
  POST /payments/{paymentId}/billing-key
  POST /payments/{paymentId}/cancel
  GET  /billing-keys/{billingKey}
가짜 서버만 가진 주소(브라우저의 결제창 자리)
  GET  /_fake/checkout   가짜 결제 페이지
  POST /_fake/browser/pay  결제창에서 결제한 것처럼 결제 건을 만든다
웹훅은 Standard Webhooks 방식으로 서명해 outbox에 쌓는다. 보내는 순서와 횟수는 테스트가 정한다.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

FAKE_API_SECRET = "FAKE-portone-api-secret"
FAKE_STORE_ID = "FAKE-store-id"
FAKE_CHANNEL_KEY = "FAKE-channel-key"
FAKE_WEBHOOK_SECRET = "whsec_RkFLRS13ZWJob29rLXNlY3JldC1mb3ItbGFi"
FAKE_BILLING_KEY = "FAKE-billing-key-0001"


def _iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def sign_webhook(secret: str, webhook_id: str, timestamp: str, body: str) -> str:
    """Standard Webhooks 서명: base64(HMAC-SHA256("{id}.{timestamp}.{body}"))"""
    raw = base64.b64decode(secret.removeprefix("whsec_"))
    digest = hmac.new(raw, f"{webhook_id}.{timestamp}.{body}".encode(), hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


class Gateway:
    """가짜 결제사의 상태와 고장 스위치."""

    def __init__(self, webhook_secret: str = FAKE_WEBHOOK_SECRET) -> None:
        self.webhook_secret = webhook_secret
        self.lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.payments: dict[str, dict[str, Any]] = {}
            self.billing_keys: dict[str, dict[str, Any]] = {FAKE_BILLING_KEY: {"customer_id": None, "status": "ISSUED"}}
            self.outbox: list[dict[str, Any]] = []   # 아직 보내지 않은 웹훅
            self.calls: list[tuple[str, str]] = []   # (동작, paymentId)
            self.fail_next_charge: str | None = None  # 다음 빌링키 결제를 이 PG 오류로 거절
            self.hang_next: str | None = None         # "before": 처리하지 않고 멈춤, "after": 처리한 뒤 응답 없이 멈춤
            self.hang_seconds = 1.5
            self.fail_next_cancel: str | None = None
            self.charge_delay = 0.0                   # 경쟁 상황을 넓히기 위한 지연

    # ----- 결제 건 -----

    def _new(self, payment_id: str, total: int, order_name: str, customer_id: str | None, status: str) -> dict[str, Any]:
        now = _iso()
        record = {
            "id": payment_id, "status": status, "total": total, "cancelled": 0, "order_name": order_name, "customer_id": customer_id,
            "transaction_id": f"tx-{uuid.uuid4().hex[:20]}", "requested_at": now, "updated_at": now, "paid_at": None, "cancellations": [], "failure": None,
        }
        self.payments[payment_id] = record
        return record

    def _emit(self, kind: str, record: dict[str, Any]) -> None:
        body = json.dumps({"type": kind, "timestamp": _iso(), "data": {"paymentId": record["id"], "storeId": FAKE_STORE_ID, "transactionId": record["transaction_id"]}}, separators=(",", ":"))
        self.outbox.append(self.signed(body))

    def signed(self, body: str, *, webhook_id: str | None = None, timestamp: int | None = None, secret: str | None = None) -> dict[str, Any]:
        webhook_id = webhook_id or f"msg_{uuid.uuid4().hex}"
        ts = str(int(time.time()) if timestamp is None else timestamp)
        headers = {"webhook-id": webhook_id, "webhook-timestamp": ts, "webhook-signature": sign_webhook(secret or self.webhook_secret, webhook_id, ts, body), "content-type": "application/json"}
        return {"headers": headers, "body": body}

    def browser_pay(self, *, payment_id: str, total_amount: int, order_name: str = "", customer_id: str | None = None, outcome: str = "PAID") -> dict[str, Any]:
        """구매자가 결제창에서 결제한 결과를 만든다. outcome: PAID | FAILED | READY"""
        with self.lock:
            existing = self.payments.get(payment_id)
            if existing and existing["status"] in ("PAID", "PARTIAL_CANCELLED", "CANCELLED"):
                return {"code": "ALREADY_PAID", "paymentId": payment_id}
            record = self._new(payment_id, int(total_amount), order_name, customer_id, outcome)
            self.calls.append(("browser_pay", payment_id))
            if outcome == "PAID":
                record["paid_at"] = _iso()
                self._emit("Transaction.Paid", record)
            elif outcome == "FAILED":
                record["failure"] = {"reason": "카드사 거절(가짜)"}
                self._emit("Transaction.Failed", record)
            return {"paymentId": payment_id, "transactionType": "PAYMENT"}

    def charge(self, payment_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if self.charge_delay:
            time.sleep(self.charge_delay)
        with self.lock:
            self.calls.append(("charge", payment_id))
            key = self.billing_keys.get(str(body.get("billingKey")))
            if key is None:
                return 404, {"type": "BILLING_KEY_NOT_FOUND", "message": "빌링키를 찾을 수 없습니다."}
            if key["status"] != "ISSUED":
                return 409, {"type": "BILLING_KEY_ALREADY_DELETED", "message": "삭제된 빌링키입니다."}
            existing = self.payments.get(payment_id)
            if existing and existing["status"] in ("PAID", "PARTIAL_CANCELLED", "CANCELLED"):
                return 409, {"type": "ALREADY_PAID", "message": "이미 결제된 건입니다."}
            total = (body.get("amount") or {}).get("total")
            if not isinstance(total, int) or isinstance(total, bool) or total <= 0 or body.get("currency") != "KRW" or not body.get("orderName"):
                return 400, {"type": "INVALID_REQUEST", "message": "요청 값이 맞지 않습니다."}
            customer = (body.get("customer") or {}).get("id")
            if self.fail_next_charge:
                code, self.fail_next_charge = self.fail_next_charge, None
                record = self._new(payment_id, total, body["orderName"], customer, "FAILED")
                record["failure"] = {"reason": code, "pgCode": code, "pgMessage": "카드사 거절(가짜)"}
                self._emit("Transaction.Failed", record)
                return 502, {"type": "PG_PROVIDER", "message": "PG사 오류", "pgCode": code, "pgMessage": "카드사 거절(가짜)"}
            record = self._new(payment_id, total, body["orderName"], customer, "PAID")
            record["paid_at"] = _iso()
            self._emit("Transaction.Paid", record)
            return 200, {"payment": {"pgTxId": record["transaction_id"], "paidAt": record["paid_at"]}}

    def cancel(self, payment_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.lock:
            self.calls.append(("cancel", payment_id))
            record = self.payments.get(payment_id)
            if record is None:
                return 404, {"type": "PAYMENT_NOT_FOUND", "message": "결제 건을 찾을 수 없습니다."}
            if self.fail_next_cancel:
                code, self.fail_next_cancel = self.fail_next_cancel, None
                return 502, {"type": "PG_PROVIDER", "message": "PG사 오류", "pgCode": code, "pgMessage": "취소 거절(가짜)"}
            if record["status"] == "CANCELLED":
                return 409, {"type": "PAYMENT_ALREADY_CANCELLED", "message": "이미 전액 취소된 건입니다."}
            if record["status"] not in ("PAID", "PARTIAL_CANCELLED"):
                return 409, {"type": "PAYMENT_NOT_PAID", "message": "결제되지 않은 건입니다."}
            cancellable = record["total"] - record["cancelled"]
            expected = body.get("currentCancellableAmount")
            if expected is not None and expected != cancellable:
                return 409, {"type": "CANCELLABLE_AMOUNT_CONSISTENCY_BROKEN", "message": "취소 가능 금액이 맞지 않습니다."}
            amount = body.get("amount", cancellable)
            if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0 or not body.get("reason"):
                return 400, {"type": "INVALID_REQUEST", "message": "요청 값이 맞지 않습니다."}
            if amount > cancellable:
                return 409, {"type": "CANCEL_AMOUNT_EXCEEDS_CANCELLABLE_AMOUNT", "message": "취소 가능 금액을 넘습니다."}
            now = _iso()
            cancellation = {"status": "SUCCEEDED", "id": f"cancel-{uuid.uuid4().hex[:16]}", "totalAmount": amount, "taxFreeAmount": 0, "vatAmount": amount // 11, "reason": body["reason"], "requestedAt": now, "cancelledAt": now}
            record["cancellations"].append(cancellation)
            record["cancelled"] += amount
            record["status"] = "CANCELLED" if record["cancelled"] == record["total"] else "PARTIAL_CANCELLED"
            record["updated_at"] = now
            self._emit("Transaction.Cancelled" if record["status"] == "CANCELLED" else "Transaction.PartialCancelled", record)
            return 200, {"cancellation": cancellation}

    def payment_json(self, payment_id: str) -> tuple[int, dict[str, Any]]:
        with self.lock:
            record = self.payments.get(payment_id)
            if record is None:
                return 404, {"type": "PAYMENT_NOT_FOUND", "message": "결제 건을 찾을 수 없습니다."}
            status = record["status"]
            body: dict[str, Any] = {
                "status": status, "id": record["id"], "transactionId": record["transaction_id"], "merchantId": "FAKE-merchant", "storeId": FAKE_STORE_ID,
                "version": "V2", "requestedAt": record["requested_at"], "updatedAt": record["updated_at"], "statusChangedAt": record["updated_at"],
                "orderName": record["order_name"], "currency": "KRW", "customer": {"id": record["customer_id"]} if record["customer_id"] else {},
                "origin": {"platformType": "API", "ipAddress": "127.0.0.1"},
                "amount": {
                    "total": record["total"], "taxFree": 0, "vat": record["total"] // 11, "supply": record["total"] - record["total"] // 11, "discount": 0,
                    "paid": record["total"] - record["cancelled"] if status in ("PAID", "PARTIAL_CANCELLED", "CANCELLED") else 0,
                    "cancelled": record["cancelled"], "cancelledTaxFree": 0,
                },
            }
            channel = {"type": "TEST", "id": "channel-id-fake", "key": FAKE_CHANNEL_KEY, "name": "가짜 테스트 채널", "pgProvider": "TOSSPAYMENTS", "pgMerchantId": "FAKE-pg-merchant"}
            if status in ("PAID", "PARTIAL_CANCELLED", "CANCELLED"):
                body.update(channel=channel, paidAt=record["paid_at"], disputes=[], method={"type": "PaymentMethodCard"})
            if status in ("PARTIAL_CANCELLED", "CANCELLED"):
                body.update(cancellations=record["cancellations"], cancelledAt=record["updated_at"])
            if status == "FAILED":
                body.update(failedAt=record["updated_at"], failure=record["failure"] or {})
            return 200, body

    def billing_key_json(self, billing_key: str) -> tuple[int, dict[str, Any]]:
        with self.lock:
            key = self.billing_keys.get(billing_key)
            if key is None:
                return 404, {"type": "BILLING_KEY_NOT_FOUND", "message": "빌링키를 찾을 수 없습니다."}
            return 200, {"status": "ISSUED", "billingKey": billing_key, "merchantId": "FAKE-merchant", "storeId": FAKE_STORE_ID, "channels": [], "customer": {}, "issuedAt": _iso(), "methods": [{"type": "BillingKeyPaymentMethodCard"}]}

    def issue_billing_key(self, customer_id: str | None = None) -> str:
        """결제창에서 카드를 등록한 것처럼 빌링키를 만든다."""
        with self.lock:
            key = f"FAKE-billing-key-{uuid.uuid4().hex[:12]}"
            self.billing_keys[key] = {"customer_id": customer_id, "status": "ISSUED"}
            return key

    # ----- 웹훅 보내기 -----

    def deliver(self, send: Callable[[dict[str, str], str], Any], *, keep: bool = False) -> list[Any]:
        """쌓인 웹훅을 순서대로 보낸다. send(headers, body)의 결과들을 돌려준다."""
        with self.lock:
            pending = list(self.outbox)
            if not keep:
                self.outbox.clear()
        return [send(item["headers"], item["body"]) for item in pending]


CHECKOUT_PAGE = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><title>가짜 결제창</title>
<style>body{{font-family:system-ui,sans-serif;max-width:420px;margin:48px auto;padding:0 16px}}button{{padding:12px 16px;margin:8px 8px 0 0;font-size:16px}}
.note{{background:#fff7e0;padding:12px;border-radius:8px}}</style></head>
<body><h1>가짜 결제창</h1>
<p class="note">실습용 화면입니다. 실제 돈은 움직이지 않습니다. 실제 포트원 테스트 채널을 연결하면 이 자리에 포트원 결제창이 뜹니다.</p>
<p>주문: <b>{order}</b><br>금액: <b>{amount}원</b><br>결제 번호: <code>{payment_id}</code></p>
<form method="post" action="/_fake/browser/pay">
<input type="hidden" name="paymentId" value="{payment_id}"><input type="hidden" name="totalAmount" value="{amount_raw}">
<input type="hidden" name="orderName" value="{order}"><input type="hidden" name="redirect" value="{redirect}">
<button name="outcome" value="PAID">결제하기</button><button name="outcome" value="FAILED">결제 실패시키기</button>
</form></body></html>"""


def _handler(gateway: Gateway, api_secret: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:  # 조용히
            return

        def _send(self, status: int, body: Any, content_type: str = "application/json") -> None:
            data = body.encode() if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self) -> bool:
            if self.headers.get("Authorization") == f"PortOne {api_secret}":
                return True
            self._send(401, {"type": "UNAUTHORIZED", "message": "인증 정보가 맞지 않습니다."})
            return False

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def _hang(self, moment: str) -> bool:
            if gateway.hang_next == moment:
                gateway.hang_next = None
                time.sleep(gateway.hang_seconds)
                self.close_connection = True
                return True
            return False

        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            parts = [unquote(p) for p in url.path.strip("/").split("/")]
            if parts[0] == "_fake" and parts[1:] == ["checkout"]:
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                try:
                    amount = int(q.get("totalAmount", "0"))
                except ValueError:
                    amount = 0
                page = CHECKOUT_PAGE.format(order=html.escape(q.get("orderName", "")), amount=f"{amount:,}", amount_raw=amount, payment_id=html.escape(q.get("paymentId", "")), redirect=html.escape(q.get("redirect", "")))
                return self._send(200, page, "text/html")
            if not self._authorized():
                return
            if len(parts) == 2 and parts[0] == "payments":
                return self._send(*gateway.payment_json(parts[1]))
            if len(parts) == 2 and parts[0] == "billing-keys":
                return self._send(*gateway.billing_key_json(parts[1]))
            self._send(404, {"type": "INVALID_REQUEST", "message": "없는 주소입니다."})

        def do_POST(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            parts = [unquote(p) for p in url.path.strip("/").split("/")]
            raw = self._body()
            if parts == ["_fake", "browser", "pay"]:
                if self.headers.get("Content-Type", "").startswith("application/json"):
                    form = json.loads(raw or b"{}")
                else:
                    form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
                try:
                    result = gateway.browser_pay(payment_id=str(form["paymentId"]), total_amount=int(form["totalAmount"]), order_name=str(form.get("orderName", "")), customer_id=form.get("customerId"), outcome=str(form.get("outcome", "PAID")))
                except (KeyError, ValueError):
                    return self._send(400, {"type": "INVALID_REQUEST", "message": "요청 값이 맞지 않습니다."})
                redirect = str(form.get("redirect", ""))
                if redirect.startswith("http://127.0.0.1") or redirect.startswith("http://localhost"):
                    self.send_response(303)
                    self.send_header("Location", redirect)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self._send(200, result)
            if not self._authorized():
                return
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                return self._send(400, {"type": "INVALID_REQUEST", "message": "JSON이 아닙니다."})
            if len(parts) == 3 and parts[0] == "payments" and parts[2] in ("billing-key", "cancel"):
                if self._hang("before"):
                    return
                status, answer = gateway.charge(parts[1], body) if parts[2] == "billing-key" else gateway.cancel(parts[1], body)
                if self._hang("after"):
                    return
                return self._send(status, answer)
            self._send(404, {"type": "INVALID_REQUEST", "message": "없는 주소입니다."})

    return Handler


class FakePortOneServer:
    """가짜 포트원 서버를 스레드로 띄운다. 127.0.0.1의 빈 포트를 쓴다."""

    def __init__(self, *, port: int = 0, api_secret: str = FAKE_API_SECRET, webhook_secret: str = FAKE_WEBHOOK_SECRET) -> None:
        self.api_secret = api_secret
        self.gateway = Gateway(webhook_secret)
        self._httpd = ThreadingHTTPServer(("127.0.0.1", port), _handler(self.gateway, api_secret))
        self._httpd.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def start(self) -> "FakePortOneServer":
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="fake-portone", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def provider(self, *, timeout_seconds: float = 0.6, api_secret: str | None = None) -> Any:
        """이 서버를 가리키는 포트원 어댑터(공식 SDK 사용)."""
        from moa.payments.portone import PortOneProvider

        return PortOneProvider(
            api_secret=api_secret or self.api_secret, store_id=FAKE_STORE_ID, channel_key=FAKE_CHANNEL_KEY, webhook_secret=self.gateway.webhook_secret,
            base_url=self.base_url, timeout_seconds=timeout_seconds, mock_checkout_url=f"{self.base_url}/_fake/checkout",
        )
