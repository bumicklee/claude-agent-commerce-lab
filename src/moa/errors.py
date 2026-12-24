"""서비스가 내는 오류. 코드, HTTP 상태, 사람이 읽을 문장을 함께 가진다."""

from __future__ import annotations

import re
from typing import Any


def josa(word: str, pair: str) -> str:
    """낱말 뒤에 맞는 조사를 붙인다. pair는 「을를」, 「이가」, 「은는」처럼 2글자.

    한글로 끝나지 않는 낱말은 받침을 알 수 없어 「을(를)」처럼 둘 다 적는다.
    """
    last = word.rstrip()[-1:] if word.strip() else ""
    if "가" <= last <= "힣":
        return word + (pair[0] if (ord(last) - 0xAC00) % 28 else pair[1])
    return f"{word}{pair[0]}({pair[1]})"


_BOTH = re.compile(r"([가-힣])(을\(를\)|이\(가\)|은\(는\))")


def settle_josa(message: str) -> str:
    """문장 안에 「결제을(를)」처럼 둘 다 적힌 조사를 앞 글자의 받침에 맞는 하나로 바꾼다(「결제를」)."""
    return _BOTH.sub(lambda m: josa(m[1], m[2][0] + m[2][2]), message)


class MoaError(Exception):
    def __init__(self, code: str, status: int, message: str, **extra: Any) -> None:
        message = settle_josa(message)
        super().__init__(message)
        self.code, self.status, self.message, self.extra = code, status, message, extra

    def as_dict(self) -> dict[str, Any]:
        return {"error": self.code, "message": self.message, **self.extra}


class RuleError(ValueError):
    """도메인 규칙에 맞지 않는 값. 순수 함수가 낸다."""


def unauthorized(message: str = "인증 정보가 없거나 맞지 않습니다.") -> MoaError:
    return MoaError("unauthorized", 401, message)


def forbidden(code: str, message: str) -> MoaError:
    return MoaError(code, 403, message)


def not_found(what: str) -> MoaError:
    # 남의 것인지 없는 것인지 구분해서 알려 주지 않는다.
    return MoaError("not_found", 404, f"{josa(what, '을를')} 찾을 수 없습니다.")


def conflict(code: str, message: str, **extra: Any) -> MoaError:
    return MoaError(code, 409, message, **extra)


def invalid(message: str, code: str = "invalid_request", **extra: Any) -> MoaError:
    return MoaError(code, 422, message, **extra)


def rate_limited(limit: int) -> MoaError:
    return MoaError("rate_limited", 429, f"호출이 너무 잦습니다(1분에 {limit}번까지). 잠시 뒤에 다시 하세요.")
