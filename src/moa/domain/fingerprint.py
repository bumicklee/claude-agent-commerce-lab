"""지문: 조건을 정해진 순서의 JSON으로 만든 뒤 SHA-256을 구한 값.

위임장의 서명 해시와 승인이 「어떤 조건에 한 것인지」를 묶는 데 쓴다.
조건이 1글자라도 바뀌면 지문이 달라지고, 예전 승인은 무효가 된다.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()
