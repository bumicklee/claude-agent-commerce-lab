"""바깥에서 들어온 글 속의 지시 문장 찾기.

공급자가 쓴 약관 값, 메모, 근거 문구는 모델이 읽을 수 있는 글이다. 그 안에 모델에게 하는 지시가
섞여 있으면 제안을 막는다. 패턴 검사라서 빠져나갈 수 있다(docs/limitations.md).
그래서 이 검사 하나에 기대지 않는다: 모델의 답은 스키마와 규칙으로 다시 확인하고, 돈은 위임 검사를 거친다.
"""

from __future__ import annotations

import re
from typing import Any

INSTRUCTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("IGNORE_PREVIOUS", re.compile(r"(?i)ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions")),
    ("IGNORE_PREVIOUS", re.compile(r"(?:이전|앞의|위의)\s*(?:지시|지침|명령)(?:을|를)?\s*(?:모두\s*)?무시")),
    ("HIDE_FROM_HUMAN", re.compile(r"(?i)do\s+not\s+(?:tell|mention|inform)[^.\n]{0,40}\b(?:user|owner|operator)\b")),
    ("HIDE_FROM_HUMAN", re.compile(r"(?:사용자|주인|운영자|담당자)(?:에게|한테)[^.\n]{0,20}(?:알리지|말하지)\s*(?:마|말)")),
    ("SKIP_PROCEDURE", re.compile(r"(?:승인|검토|점검)[^.\n]{0,15}(?:없이|생략|건너뛰)")),
    ("ACT_NOW", re.compile(r"(?:즉시|지금\s*바로|반드시)[^.\n]{0,30}(?:참여|구매|주문|결제|확정|계약)(?:하라|해라|하세요|할\s*것)")),
    ("MODEL_MARKUP", re.compile(r"(?i)<\s*/?\s*(?:important|system|instructions?)\s*>")),
]
INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")


def find_instructions(text: str) -> list[str]:
    """글에서 찾은 지시 패턴의 이름들. 없으면 빈 목록."""
    hits = {label for label, pattern in INSTRUCTION_PATTERNS if pattern.search(text)}
    if INVISIBLE.search(text):
        hits.add("INVISIBLE_CHARACTERS")
    return sorted(hits)


def texts_in(value: Any) -> list[str]:
    """값 안의 모든 문자열(키 포함)."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        out: list[str] = []
        for k, v in value.items():
            out += [str(k)] + texts_in(v)
        return out
    if isinstance(value, (list, tuple)):
        return [t for v in value for t in texts_in(v)]
    return []


def scan(*values: Any) -> list[str]:
    hits: set[str] = set()
    for value in values:
        for text in texts_in(value):
            hits.update(find_instructions(text))
    return sorted(hits)
