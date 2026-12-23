"""시각. 서비스는 DB의 NOW()가 아니라 이 모듈의 now()를 쓴다.

테스트와 시연에서 시간을 옮길 수 있어야 마감, 만료, 정기 재주문을 재현할 수 있다.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Iterator

_offset = timedelta(0)
_frozen: datetime | None = None


def now() -> datetime:
    if _frozen is not None:
        return _frozen
    return datetime.now(timezone.utc) + _offset


def advance(**kwargs: float) -> datetime:
    """시간을 앞으로 옮긴다. 예: advance(hours=6)."""
    global _offset, _frozen
    delta = timedelta(**kwargs)
    if _frozen is not None:
        _frozen = _frozen + delta
    else:
        _offset += delta
    return now()


def freeze(at: datetime) -> None:
    global _frozen
    _frozen = at.astimezone(timezone.utc)


def reset() -> None:
    global _offset, _frozen
    _offset, _frozen = timedelta(0), None


@contextmanager
def frozen(at: datetime) -> Iterator[None]:
    freeze(at)
    try:
        yield
    finally:
        reset()
