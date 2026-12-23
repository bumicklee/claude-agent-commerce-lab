"""포트원 V2 어댑터. 공식 서버 SDK(portone-server-sdk)만 쓴다.

- base_url을 바꾸면 같은 코드가 127.0.0.1의 가짜 포트원 서버로 간다. 테스트와 make demo가 이 경로를 쓴다.
- SDK는 결과를 상태별 클래스로, 오류를 예외로 돌려준다. 여기서 우리 쪽 모양(PaymentView, ProviderError)으로 바꾼다.
- SDK의 결제 함수에는 멱등키 인수가 없다. 포트원은 같은 paymentId를 1번만 성공시키므로,
  paymentId를 참여 ID와 확정 조건의 버전으로 정해 두고(services/payments.py) 우리 쪽 멱등성 테이블과 함께 쓴다.
"""

from __future__ import annotations

from typing import Any, Mapping

import httpx
import portone_server_sdk as portone
from portone_server_sdk import errors as sdk_errors
from portone_server_sdk import payment as sdk_payment
from portone_server_sdk import webhook as sdk_webhook
from portone_server_sdk.common import CustomerInput, PaymentAmountInput

from moa.payments.provider import PaymentView, ProviderError, WebhookEvent, WebhookRejected

BROWSER_SDK_URL = "https://cdn.portone.io/v2/browser-sdk.js"

STATUS_BY_CLASS = {
    "PaidPayment": "PAID",
    "ReadyPayment": "READY",
    "FailedPayment": "FAILED",
    "CancelledPayment": "CANCELLED",
    "PartialCancelledPayment": "PARTIAL_CANCELLED",
    "PayPendingPayment": "PENDING",
    "VirtualAccountIssuedPayment": "PENDING",
}


WEBHOOK_TYPES = {
    "WebhookTransactionPaid": "Transaction.Paid",
    "WebhookTransactionFailed": "Transaction.Failed",
    "WebhookTransactionReady": "Transaction.Ready",
    "WebhookTransactionPayPending": "Transaction.PayPending",
    "WebhookTransactionCancelledCancelled": "Transaction.Cancelled",
    "WebhookTransactionCancelledPartialCancelled": "Transaction.PartialCancelled",
    "WebhookTransactionCancelledCancelPending": "Transaction.CancelPending",
    "WebhookBillingKeyIssued": "BillingKey.Issued",
    "WebhookBillingKeyDeleted": "BillingKey.Deleted",
}


def _error_code(exc: Exception) -> str:
    """SDK 예외의 이름에서 포트원의 오류 종류를 만든다. 예: AlreadyPaidError → ALREADY_PAID"""
    name = type(exc).__name__.removesuffix("Error")
    return "".join("_" + c if c.isupper() and i else c for i, c in enumerate(name)).upper()


def _message(exc: Exception) -> str:
    for attr in ("pg_message", "message"):
        value = getattr(exc, attr, None)
        if isinstance(value, str) and value:
            return value
    return type(exc).__name__


class PortOneProvider:
    name = "portone"

    def __init__(self, *, api_secret: str, store_id: str, channel_key: str, webhook_secret: str, base_url: str | None = None, timeout_seconds: float = 10.0, mock_checkout_url: str | None = None) -> None:
        kwargs: dict[str, Any] = {"secret": api_secret, "store_id": store_id or None}
        if base_url:
            kwargs["base_url"] = base_url
        self.client = portone.PortOneClient(**kwargs)
        self.store_id, self.channel_key, self.webhook_secret = store_id, channel_key, webhook_secret
        self.base_url = base_url or "https://api.portone.io"
        self.mock_checkout_url = mock_checkout_url
        self._set_timeout(timeout_seconds)

    def _set_timeout(self, seconds: float) -> None:
        # SDK 생성자에는 시간 제한 인수가 없어, SDK가 가진 httpx 클라이언트의 값을 바꾼다.
        # SDK 안쪽 이름(_sync_client)에 기대는 부분이라, 없으면 SDK의 기본값을 그대로 쓴다.
        for part in (self.client.payment, getattr(self.client.payment, "billing_key", None)):
            http = getattr(part, "_sync_client", None)
            if isinstance(http, httpx.Client):
                http.timeout = httpx.Timeout(seconds)

    def _call(self, fn: Any, **kwargs: Any) -> Any:
        try:
            return fn(**kwargs)
        except httpx.TimeoutException as exc:
            raise ProviderError("NETWORK", f"결제사 응답 시간 초과: {type(exc).__name__}", outcome_unknown=True) from None
        except httpx.TransportError as exc:
            raise ProviderError("NETWORK", f"결제사 연결 실패: {type(exc).__name__}", outcome_unknown=True) from None
        except sdk_errors.PortOneError as exc:
            raise ProviderError(_error_code(exc), _message(exc)) from None
        except ValueError as exc:
            # SDK가 응답을 해석하지 못했다. 요청은 처리됐을 수 있다.
            raise ProviderError("UNEXPECTED_RESPONSE", str(exc)[:200], outcome_unknown=True) from None

    def get_payment(self, payment_id: str) -> PaymentView:
        result = self._call(self.client.payment.get_payment, payment_id=payment_id)
        if isinstance(result, dict):  # SDK가 모르는 상태
            return PaymentView(payment_id, "UNKNOWN")
        status = STATUS_BY_CLASS.get(type(result).__name__, "UNKNOWN")
        amount = result.amount
        failure = getattr(getattr(result, "failure", None), "reason", None) or ""
        return PaymentView(
            payment_id=payment_id,
            status=status,
            total=int(amount.total),
            paid=int(amount.paid),
            cancelled=int(amount.cancelled),
            transaction_id=getattr(result, "transaction_id", "") or "",
            failure=failure,
        )

    def pay_with_billing_key(self, *, payment_id: str, billing_key: str, order_name: str, amount: int, customer_id: str) -> dict[str, Any]:
        result = self._call(
            self.client.payment.pay_with_billing_key,
            payment_id=payment_id,
            billing_key=billing_key,
            order_name=order_name,
            amount=PaymentAmountInput(total=amount),
            currency="KRW",
            customer=CustomerInput(id=customer_id),
        )
        return {"pg_tx_id": result.payment.pg_tx_id, "paid_at": result.payment.paid_at}

    def cancel_payment(self, *, payment_id: str, amount: int, reason: str, current_cancellable_amount: int) -> dict[str, Any]:
        result = self._call(self.client.payment.cancel_payment, payment_id=payment_id, amount=amount, reason=reason, current_cancellable_amount=current_cancellable_amount)
        cancellation = result.cancellation
        status = {"SucceededPaymentCancellation": "SUCCEEDED", "RequestedPaymentCancellation": "REQUESTED", "FailedPaymentCancellation": "FAILED"}.get(type(cancellation).__name__, "UNKNOWN")
        return {"cancellation_id": getattr(cancellation, "id", ""), "status": status, "amount": int(getattr(cancellation, "total_amount", amount))}

    def get_billing_key(self, billing_key: str) -> dict[str, Any]:
        result = self._call(self.client.payment.billing_key.get_billing_key_info, billing_key=billing_key)
        if isinstance(result, dict):
            return {"status": "UNKNOWN"}
        status = {"IssuedBillingKeyInfo": "ISSUED", "DeletedBillingKeyInfo": "DELETED"}.get(type(result).__name__, "UNKNOWN")
        return {"status": status, "customer_id": getattr(getattr(result, "customer", None), "id", None)}

    def verify_webhook(self, raw_body: str, headers: Mapping[str, str]) -> WebhookEvent:
        lowered = {k.lower(): v for k, v in headers.items()}
        try:
            event = sdk_webhook.verify(self.webhook_secret, raw_body, lowered)
        except sdk_webhook.WebhookVerificationError as exc:
            raise WebhookRejected(str(getattr(exc, "reason", "INVALID"))) from None
        except Exception as exc:  # noqa: BLE001 - 시크릿 모양 오류, 깨진 JSON 등도 모두 거절이다
            raise WebhookRejected(type(exc).__name__) from None
        webhook_id = lowered["webhook-id"]
        if isinstance(event, dict):
            return WebhookEvent(webhook_id, str(event.get("type", "UNKNOWN")))
        data = getattr(event, "data", None)
        return WebhookEvent(
            webhook_id=webhook_id,
            type=WEBHOOK_TYPES.get(type(event).__name__, type(event).__name__),
            payment_id=getattr(data, "payment_id", "") or "",
            transaction_id=getattr(data, "transaction_id", "") or "",
            billing_key=getattr(data, "billing_key", "") or "",
        )

    def checkout_config(self) -> dict[str, Any]:
        """구매자 화면이 결제창을 열 때 쓰는 값. 시크릿은 들어가지 않는다."""
        return {
            "provider": "fake" if self.mock_checkout_url else "portone",
            "browser_sdk_url": BROWSER_SDK_URL,
            "store_id": self.store_id,
            "channel_key": self.channel_key,
            "mock_checkout_url": self.mock_checkout_url,
        }


def describe_payment_classes() -> list[str]:
    """SDK가 아는 결제 상태 클래스(문서와 점검 도구에서 쓴다)."""
    return sorted(name for name in STATUS_BY_CLASS if hasattr(sdk_payment, name))
