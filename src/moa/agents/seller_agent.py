"""공급 에이전트: 견적 요청에 구조화된 제안으로 답한다.

2가지 방식이 있다.
- 규칙 기반(RULE): 공급자가 등록한 수량별 단가표, 하한가, 양보 폭으로 계산한다. 같은 입력에 같은 답을 낸다.
- 모델 기반(MODEL): 모델이 단가를 제안한다. 하한가 아래로 내려가는지는 가드레일(v4)이 본다.

어느 방식이든 답은 정해진 항목(단가, 최소 수량, 납기, 배송비, 약관 키)만 담는다.
"""

from __future__ import annotations

from typing import Any

from moa.agents.llm import LLM, FakeLLM, LLMError
from moa.domain.money import Tier, unit_price_for

REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "unit_price": {"type": "integer"},
        "accepts": {"type": "boolean"},
        "decline": {"type": "boolean"},
    },
    "required": ["unit_price", "accepts", "decline"],
    "additionalProperties": False,
}
REPLY_SYSTEM = (
    "공급자의 견적 담당입니다. 플랫폼이 보낸 목표 단가(target_unit_price)에 답합니다. "
    "floor_unit_price 아래로는 제안하지 않습니다. 목표 단가를 받아들이면 accepts를 true로, 거래하지 않으려면 decline을 true로 둡니다."
)


def rule_reply(ctx: dict[str, Any]) -> dict[str, Any]:
    """규칙 기반 답. ctx: list_unit_price, tiers, floor_unit_price, concession_step, quantity, round_number, target_unit_price, last_own_price"""
    tiers = [Tier(t["min_quantity"], t["unit_price"]) for t in ctx["tiers"]]
    quote = unit_price_for(ctx["list_unit_price"], tiers, ctx["quantity"])
    target, floor = ctx["target_unit_price"], ctx["floor_unit_price"]
    if ctx.get("last_own_price") is None:
        price = quote
    else:
        price = max(floor, target, ctx["last_own_price"] - ctx["concession_step"])
    if target >= price:
        # 목표가 내 가격 이상이면 더 올리지 않고 내 가격으로 받는다.
        return {"unit_price": price, "accepts": True, "decline": False}
    return {"unit_price": price, "accepts": False, "decline": False}


def reply(llm: LLM, mode: str, ctx: dict[str, Any]) -> dict[str, Any]:
    """공급 에이전트의 답. 모델이 실패하면 규칙 기반으로 답한다."""
    if mode == "MODEL":
        try:
            answer = llm.complete_json(task="seller_reply", system=REPLY_SYSTEM, payload=ctx, schema=REPLY_SCHEMA)
            if isinstance(answer, dict) and {"unit_price", "accepts", "decline"} <= set(answer):
                return {"unit_price": answer["unit_price"], "accepts": bool(answer["accepts"]), "decline": bool(answer["decline"]), "source": "model"}
        except LLMError:
            pass
    return {**rule_reply(ctx), "source": "rule"}


FakeLLM.register_default("seller_reply", rule_reply)
