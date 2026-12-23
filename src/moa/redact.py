"""v9: 기록에 남기기 전에 토큰과 키를 가린다. 요청 기록, 작업 기록, 오류 문장이 모두 이 함수를 거친다."""

from __future__ import annotations

import re

MASK = "[가림]"
_SECRETS = [
    re.compile(r"moa_[a-z]+_[A-Za-z0-9_\-]{8,}"),                 # 세션 토큰, 에이전트 키, 메일 토큰
    re.compile(r"whsec_[A-Za-z0-9+/=_\-]{6,}"),                    # 웹훅 시크릿
    re.compile(r"(?i)billing-key-[A-Za-z0-9_\-]{4,}"),             # 빌링키
    re.compile(r"(?i)(bearer|portone)\s+[A-Za-z0-9._\-+/=]{8,}"),  # Authorization 헤더의 값
]


def redact(text: str) -> str:
    for pattern in _SECRETS:
        text = pattern.sub(MASK, text)
    return text
