"""실행에 필요한 것들을 한곳에 모은다: 설정, DB, 모델, 결제사."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from moa import config, hooks
from moa.agents import llm as llm_module
from moa.db.core import Database


@dataclass
class Runtime:
    settings: config.Settings
    db: Database
    llm: llm_module.LLM
    provider: Any = None  # v5부터: moa.payments.provider.PaymentProvider
    extras: dict[str, Any] = field(default_factory=dict)


def build(settings: config.Settings | None = None, *, llm: llm_module.LLM | None = None, provider: Any = None, db: Database | None = None) -> Runtime:
    settings = settings or config.load()
    hooks.load_optional()
    rt = Runtime(settings=settings, db=db or Database(settings.database_url), llm=llm or llm_module.from_settings(settings), provider=provider)
    if rt.provider is None:
        make = hooks.first("runtime.provider")  # v5가 등록한다
        if make is not None:
            rt.provider = make(settings)
    return rt
