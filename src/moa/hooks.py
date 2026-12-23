"""버전 사이의 연결 지점.

앞 버전의 코드는 뒤 버전의 모듈을 직접 불러오지 않는다. 뒤 버전이 여기에 함수를 등록하고,
앞 버전은 등록된 것이 있으면 부른다. 그래서 뒤 버전의 파일이 없어도 앞 버전은 그대로 돈다.
(tools/make_starter.py가 버전별 출발 상태를 만들 수 있는 이유다.)
"""

from __future__ import annotations

import importlib
from typing import Any, Callable

_registry: dict[str, list[Callable[..., Any]]] = {}

# 있으면 불러오는 모듈. 버전 순서대로 적는다.
OPTIONAL_MODULES = [
    "moa.services.approvals",   # v2
    "moa.services.negotiation",  # v3
    "moa.services.review",      # v4
    "moa.services.payments",    # v5
    "moa.services.refunds",     # v6
    "moa.services.settlement",  # v6
    "moa.services.reconcile",   # v6
    "moa.services.latejoin",    # v7
    "moa.services.reorder",     # v7
    "moa.services.webaccounts",  # v8
    "moa.services.notify",      # v9
    "moa.services.scheduler",   # v9
]


def register(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    handlers = _registry.setdefault(name, [])
    if fn not in handlers:
        handlers.append(fn)
    return fn


def handlers(name: str) -> list[Callable[..., Any]]:
    return list(_registry.get(name, []))


def first(name: str) -> Callable[..., Any] | None:
    found = _registry.get(name)
    return found[-1] if found else None


def run(name: str, *args: Any, **kwargs: Any) -> list[Any]:
    return [fn(*args, **kwargs) for fn in handlers(name)]


def load_optional() -> list[str]:
    """있는 버전의 모듈만 불러온다. 불러온 모듈 이름을 돌려준다."""
    loaded = []
    for name in OPTIONAL_MODULES:
        try:
            importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name and (exc.name == name or name.startswith(exc.name + ".")):
                continue
            raise
        loaded.append(name)
    return loaded
