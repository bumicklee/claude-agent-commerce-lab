"""상품(표준 상품 코드)과 상품 표준화.

상품 표준화: 구매자가 쓴 말을 표준 상품과 판매 단위 수량으로 바꾼다.
모델이 후보를 고르고, 규칙이 그 결과를 다시 계산해 확인한다. 규칙을 통과하지 못하면 등록하지 않는다.
"""

from __future__ import annotations

import re
from typing import Any

from moa import clock, errors
from moa.agents.llm import LLM, FakeLLM, LLMError
from moa.auth import Actor, require_operator
from moa.db.core import Conn, all_, is_unique_violation, one
from moa.domain.money import Pack, whole
from moa.errors import RuleError
from moa.services import audit

STANDARDIZE_SCHEMA = {
    "type": "object",
    "properties": {
        "sku_code": {"type": "string"},
        "quantity": {"type": "integer"},
        "quoted_pack_quantity": {"type": "integer"},
    },
    "required": ["sku_code", "quantity", "quoted_pack_quantity"],
    "additionalProperties": False,
}
STANDARDIZE_SYSTEM = (
    "구매자가 쓴 문장을 표준 상품으로 바꿉니다. candidates 가운데 하나를 고르고, "
    "문장에 적힌 수량(quantity)과 그 수량이 세는 묶음의 크기(quoted_pack_quantity, 기준 단위의 개수)를 적습니다. "
    "예: 「20개입 3봉」은 quantity 3, quoted_pack_quantity 20. 「낱개 40개」는 quantity 40, quoted_pack_quantity 1. "
    "「2kg」은 quantity 2, quoted_pack_quantity 1000. 맞는 후보가 없으면 sku_code를 빈 문자열로 둡니다."
)


def create_sku(conn: Conn, actor: Actor, *, code: str, name: str, kind: str, base_unit: str, pack_quantity: int, reference_unit_price: int, aliases: list[str] | None = None, description: str = "") -> dict[str, Any]:
    require_operator(actor)
    try:
        Pack(base_unit, pack_quantity)
        whole(reference_unit_price, "기준 단가", 1)
    except RuleError as exc:
        raise errors.invalid(str(exc)) from None
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{2,39}", code):
        raise errors.invalid("상품 코드는 영문 대문자, 숫자, 하이픈으로 3~40자여야 합니다.")
    try:
        with conn.transaction():
            row = one(
                conn,
                "INSERT INTO skus (code, name, kind, base_unit, pack_quantity, reference_unit_price, aliases, description, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
                (code, name.strip(), kind.strip(), base_unit, pack_quantity, reference_unit_price, aliases or [], description, clock.now()),
            )
    except Exception as exc:
        if is_unique_violation(exc):
            raise errors.conflict("sku_exists", "이미 있는 상품 코드입니다.") from None
        raise
    audit.record(conn, actor, "sku.create", "sku", row["id"], {"code": code})
    return row


def list_skus(conn: Conn) -> list[dict[str, Any]]:
    return all_(conn, "SELECT * FROM skus ORDER BY code")


def get_sku(conn: Conn, sku_id: object) -> dict[str, Any]:
    row = one(conn, "SELECT * FROM skus WHERE id = %s", (sku_id,))
    if row is None:
        raise errors.not_found("상품")
    return row


def get_sku_by_code(conn: Conn, code: str) -> dict[str, Any]:
    row = one(conn, "SELECT * FROM skus WHERE code = %s", (code,))
    if row is None:
        raise errors.not_found("상품")
    return row


def pack_of(sku: dict[str, Any]) -> Pack:
    return Pack(sku["base_unit"], sku["pack_quantity"])


def standardize(conn: Conn, llm: LLM, text: str) -> dict[str, Any]:
    """문장을 (표준 상품, 판매 단위 수량)으로 바꾼다. 모델의 답을 규칙으로 다시 확인한다."""
    text = text.strip()
    if not text or len(text) > 500:
        raise errors.invalid("구매 의도 문장은 1자 이상 500자 이하여야 합니다.")
    skus = list_skus(conn)
    candidates = [{"sku_code": s["code"], "name": s["name"], "aliases": s["aliases"], "base_unit": s["base_unit"], "pack_quantity": s["pack_quantity"]} for s in skus]
    try:
        answer = llm.complete_json(task="standardize", system=STANDARDIZE_SYSTEM, payload={"text": text, "candidates": candidates}, schema=STANDARDIZE_SCHEMA)
    except LLMError as exc:
        raise errors.invalid("문장에서 상품을 찾지 못했습니다. 상품을 직접 골라 주세요.", code="standardize_failed", detail=str(exc)) from None
    by_code = {s["code"]: s for s in skus}
    sku = by_code.get(str(answer.get("sku_code", "")))
    if sku is None:
        raise errors.invalid("문장에서 상품을 찾지 못했습니다. 상품을 직접 골라 주세요.", code="standardize_failed")
    try:
        quantity = whole(answer.get("quantity"), "수량", 1, 1_000_000)
        quoted_pack = whole(answer.get("quoted_pack_quantity"), "묶음 수량", 1, 10_000_000)
    except RuleError as exc:
        raise errors.invalid(f"모델의 답이 규칙에 맞지 않습니다: {exc}", code="standardize_failed") from None
    # 이중 계산: 기준 단위의 총량을 구한 뒤 판매 단위로 나눈다. 나누어떨어지지 않으면 거부한다.
    base_total = quantity * quoted_pack
    sale_units, remainder = divmod(base_total, sku["pack_quantity"])
    if remainder or sale_units < 1:
        raise errors.invalid(
            f"{base_total}{sku['base_unit']}은 판매 단위({sku['pack_quantity']}{sku['base_unit']})로 나누어떨어지지 않습니다.",
            code="unit_mismatch",
        )
    return {
        "sku_id": sku["id"],
        "sku_code": sku["code"],
        "sku_name": sku["name"],
        "quantity": sale_units,
        "basis": {
            "text": text,
            "model": llm.name,
            "model_answer": {"sku_code": answer["sku_code"], "quantity": quantity, "quoted_pack_quantity": quoted_pack},
            "base_total": base_total,
            "base_unit": sku["base_unit"],
            "pack_quantity": sku["pack_quantity"],
        },
    }


# ---------- 가짜 모델의 기본 처리 ----------

_NUMBER = r"(\d[\d,]*)"


def _fake_standardize(payload: dict[str, Any]) -> dict[str, Any]:
    text = payload["text"]
    chosen = None
    for cand in payload["candidates"]:
        names = [cand["name"], *cand["aliases"]]
        if any(alias and alias in text for alias in names):
            chosen = cand
            break
    if chosen is None:
        return {"sku_code": "", "quantity": 1, "quoted_pack_quantity": 1}

    def num(match: re.Match[str]) -> int:
        return int(match.group(1).replace(",", ""))

    if m := re.search(r"낱개\s*" + _NUMBER + r"\s*개", text):
        return {"sku_code": chosen["sku_code"], "quantity": num(m), "quoted_pack_quantity": 1}
    if m := re.search(_NUMBER + r"\s*(?:봉|포|팩|세트|박스|상자)", text):
        return {"sku_code": chosen["sku_code"], "quantity": num(m), "quoted_pack_quantity": chosen["pack_quantity"]}
    if chosen["base_unit"] == "g":
        if m := re.search(_NUMBER + r"\s*kg", text, re.I):
            return {"sku_code": chosen["sku_code"], "quantity": num(m), "quoted_pack_quantity": 1000}
        if m := re.search(_NUMBER + r"\s*g", text, re.I):
            return {"sku_code": chosen["sku_code"], "quantity": num(m), "quoted_pack_quantity": 1}
    if m := re.search(_NUMBER + r"\s*개", text):
        return {"sku_code": chosen["sku_code"], "quantity": num(m), "quoted_pack_quantity": chosen["pack_quantity"]}
    return {"sku_code": chosen["sku_code"], "quantity": 1, "quoted_pack_quantity": chosen["pack_quantity"]}


FakeLLM.register_default("standardize", _fake_standardize)


def create_intent(conn: Conn, actor: Actor, *, sku_id: object, quantity: int, max_unit_price: int, needed_by: Any = None, cycle_days: int | None = None, raw_text: str = "", mapping: dict[str, Any] | None = None) -> dict[str, Any]:
    from psycopg.types.json import Jsonb

    from moa.auth import require_org

    org_id = require_org(actor, "BUYER")
    try:
        whole(quantity, "수량", 1, 1_000_000)
        whole(max_unit_price, "상한 단가", 1)
        if cycle_days is not None:
            whole(cycle_days, "주기", 1, 365)
    except RuleError as exc:
        raise errors.invalid(str(exc)) from None
    get_sku(conn, sku_id)
    row = one(
        conn,
        "INSERT INTO intents (buyer_org_id, sku_id, quantity, max_unit_price, needed_by, cycle_days, raw_text, mapping, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
        (org_id, sku_id, quantity, max_unit_price, needed_by, cycle_days, raw_text, Jsonb(mapping or {}), clock.now()),
    )
    audit.record(conn, actor, "intent.create", "intent", row["id"], {"sku_id": str(sku_id), "quantity": quantity})
    return row


def list_intents(conn: Conn, actor: Actor) -> list[dict[str, Any]]:
    from moa.auth import require_org

    return all_(conn, "SELECT * FROM intents WHERE buyer_org_id = %s ORDER BY created_at DESC", (require_org(actor, "BUYER"),))
