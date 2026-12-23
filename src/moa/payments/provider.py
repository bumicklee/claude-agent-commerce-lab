"""결제사 인터페이스. 서비스 코드는 이 모양만 알고, 포트원 SDK는 portone.py 안에만 있다."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol


@dataclass(frozen=True)
class PaymentView:
    """결제사에 조회한 결제 1건. 우리 쪽 상태를 정할 때 이것만 믿는다."""

    payment_id: str
    status: str  # PAID | READY | FAILED | CANCELLED | PARTIAL_CANCELLED | PENDING | UNKNOWN
    total: int = 0
    paid: int = 0
    cancelled: int = 0
    transaction_id: str = ""
    failure: str = ""


@dataclass(frozen=True)
class WebhookEvent:
    webhook_id: str
    type: str
    payment_id: str = ""
    transaction_id: str = ""
    billing_key: str = ""


class ProviderError(Exception):
    """결제사 호출 실패.

    code: 결제사의 오류 종류(ALREADY_PAID, PAYMENT_NOT_FOUND, PG_PROVIDER, NETWORK ...)
    outcome_unknown: 요청이 결제사에 닿았는지 알 수 없다(시간 초과, 연결 끊김).
                     이때는 다시 요청하지 말고 조회로 확인한다.
    """

    def __init__(self, code: str, message: str = "", *, outcome_unknown: bool = False) -> None:
        super().__init__(message or code)
        self.code, self.message, self.outcome_unknown = code, message or code, outcome_unknown


class WebhookRejected(Exception):
    """웹훅의 서명이나 시각이 맞지 않는다."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PaymentProvider(Protocol):
    name: str

    def get_payment(self, payment_id: str) -> PaymentView: ...

    def pay_with_billing_key(self, *, payment_id: str, billing_key: str, order_name: str, amount: int, customer_id: str) -> dict[str, Any]: ...

    def cancel_payment(self, *, payment_id: str, amount: int, reason: str, current_cancellable_amount: int) -> dict[str, Any]: ...

    def get_billing_key(self, billing_key: str) -> dict[str, Any]: ...

    def verify_webhook(self, raw_body: str, headers: Mapping[str, str]) -> WebhookEvent: ...

    def checkout_config(self) -> dict[str, Any]: ...
