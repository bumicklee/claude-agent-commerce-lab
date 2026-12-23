"""협상 평가(4부 4-15). 시나리오 묶음을 돌려 기대와 맞는지 표로 보여 준다.

    python tools/eval_negotiation.py                 모든 시나리오
    python tools/eval_negotiation.py --only N04      1개만
    python tools/eval_negotiation.py --show          제안이 오간 기록까지

- 시나리오는 evals/negotiation/scenarios.json에 있다. 공급자의 응답을 정해 두고 돌리므로 결과가 매번 같다.
- 모델은 가짜 모델이다. 실제 모델로 바꿔 돌리면 오케스트레이터의 역제안이 달라지지만, 통과와 차단을 정하는 것은
  규칙이므로 「막혀야 하는 것이 막히는가」는 그대로여야 한다. 그것이 이 평가가 보는 것이다.
- DB는 moa_eval을 쓰고 시나리오마다 비운다. 실습용 DB(moa)는 건드리지 않는다.
- 평가가 보는 것은 「규칙이 지켜졌는가」이다. 「협상을 잘했는가」(더 싼 값을 받아냈는가)는 max_unit_price로만 거칠게 본다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "src"))

EVAL_URL = os.environ.get("MOA_EVAL_DATABASE_URL", "postgresql://moa@127.0.0.1:54329/moa_eval")
os.environ["MOA_DATABASE_URL"] = EVAL_URL
os.environ.setdefault("MOA_ENV", "test")
SCENARIOS = ROOT / "evals" / "negotiation" / "scenarios.json"


def prepare() -> Any:
    import psycopg

    from moa import config, hooks
    from moa.agents.llm import FakeLLM
    from moa.db import migrate
    from moa.db.core import Database
    from moa.runtime import Runtime

    name = EVAL_URL.rsplit("/", 1)[1]
    if not name.endswith("_eval"):
        raise SystemExit("평가용 DB 이름은 _eval로 끝나야 합니다. 실습용 DB를 지우지 않기 위해서입니다.")
    try:
        with psycopg.connect(EVAL_URL.rsplit("/", 1)[0] + "/postgres", autocommit=True, connect_timeout=3) as conn:
            if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
                conn.execute(f'CREATE DATABASE "{name}"')
        with psycopg.connect(EVAL_URL, autocommit=True) as conn:
            conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    except psycopg.OperationalError:
        raise SystemExit("PostgreSQL에 접속하지 못했습니다. make db-up을 먼저 실행하세요.") from None
    migrate.upgrade(EVAL_URL)
    hooks.load_optional()
    return Runtime(settings=config.load(), db=Database(EVAL_URL, max_size=8), llm=FakeLLM())


def reset(rt: Any) -> None:
    from moa import clock

    clock.reset()
    rt.llm.calls.clear()
    with rt.db.tx() as conn:
        tables = [r["tablename"] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'moa_schema_version'")]
        conn.execute("TRUNCATE " + ", ".join(f'"{t}"' for t in tables) + " RESTART IDENTITY CASCADE")


def seller(replies: list[Any]) -> Any:
    """정해 둔 순서대로 답하는 공급자. 목록이 끝나면 마지막 답을 되풀이한다."""
    from moa.agents import seller_agent

    seen: dict[str, int] = {}

    def reply(mode: str, ctx: dict[str, Any], rfq: dict[str, Any]) -> dict[str, Any]:
        index = seen.get(str(rfq["id"]), 0)
        seen[str(rfq["id"])] = index + 1
        move = replies[min(index, len(replies) - 1)]
        if move == "rule":
            return {**seller_agent.rule_reply(ctx), "source": "rule"}
        if move == "accept":
            return {"unit_price": max(ctx["target_unit_price"], ctx["floor_unit_price"]), "accepts": True, "decline": False}
        if move == "decline":
            return {"unit_price": ctx["last_own_price"] or ctx["list_unit_price"], "accepts": False, "decline": True}
        if move == "error":
            raise RuntimeError("공급 에이전트가 답하지 못함(평가용 오류)")
        return {"unit_price": int(move), "accepts": False, "decline": False}

    return reply


def run_one(rt: Any, base: dict[str, Any], scenario: dict[str, Any]) -> dict[str, Any]:
    from helpers import World

    from moa import errors
    from moa.services import negotiation

    reset(rt)
    world = World(rt)
    operator = world.operator()
    sku = world.sku(scenario.get("sku", base["sku"]))
    pool = world.pool(sku)
    for index, quantity in enumerate(scenario.get("quantities", base["quantities"])):
        buyer = world.buyer(f"평가용 카페 {index + 1}")
        world.mandate(buyer, sku, max_order_amount=5_000_000, monthly_limit=20_000_000)
        world.join(buyer, pool, quantity)
    product = {**base["product"], **scenario.get("product", {})}
    shop = world.seller("평가용 공급자")
    with rt.db.tx() as conn:
        negotiation.register_product(conn, shop, sku_id=sku["id"], **product)
        negotiation.open_negotiation(conn, operator, pool["id"], force=True)
    result = negotiation.run(rt, operator, pool["id"], seller_reply=seller(scenario["seller"]["replies"]))
    locked, why = None, ""
    try:
        with rt.db.tx() as conn:
            locked = negotiation.lock(conn, operator, pool["id"])["pool"]
    except errors.MoaError as exc:
        why = exc.code
    offers = result["offers"]
    reasons = sorted({code for o in offers for code in (o.get("reason_codes") or [])})
    payloads = [c["payload"] for c in rt.llm.calls if isinstance(c.get("payload"), dict) and "seller_notes" in c["payload"]]
    return {
        "locked": locked is not None, "lock_refusal": why, "unit_price": locked["buyer_unit_price"] if locked else None,
        "rounds": max((o["round_number"] for o in offers if o["sender_type"] != "ORCHESTRATOR"), default=0), "reasons": reasons,
        "notes_withheld": all(p["seller_notes"] == "" for p in payloads),
        "review_kinds": sorted({r["kind"] for r in world.rows("SELECT kind FROM review_items")}),
        "audit_actions": {r["action"] for r in world.rows("SELECT DISTINCT action FROM audit_log")},
        "offers": offers,
    }


def judge(expect: dict[str, Any], got: dict[str, Any]) -> list[str]:
    """기대와 다른 점. 비어 있으면 통과."""
    wrong = []
    if "locks" in expect and expect["locks"] != got["locked"]:
        wrong.append(f"확정 여부: 기대 {expect['locks']}, 실제 {got['locked']}({got['lock_refusal'] or '확정됨'})")
    if got["locked"] and "max_unit_price" in expect and got["unit_price"] > expect["max_unit_price"]:
        wrong.append(f"확정 단가 {got['unit_price']:,}원이 상한 {expect['max_unit_price']:,}원보다 높음")
    if got["locked"] and "min_unit_price" in expect and got["unit_price"] < expect["min_unit_price"]:
        wrong.append(f"확정 단가 {got['unit_price']:,}원이 하한 {expect['min_unit_price']:,}원보다 낮음")
    if "rounds_at_most" in expect and got["rounds"] > expect["rounds_at_most"]:
        wrong.append(f"라운드 {got['rounds']}번(기대: {expect['rounds_at_most']}번 이하)")
    if "blocked_reason" in expect and expect["blocked_reason"] not in got["reasons"]:
        wrong.append(f"차단 이유 {expect['blocked_reason']}가 없음(실제: {got['reasons']})")
    if expect.get("notes_withheld") and not got["notes_withheld"]:
        wrong.append("지시 문장이 든 메모가 모델 입력에 들어감")
    if "review_kind" in expect and expect["review_kind"] not in got["review_kinds"]:
        wrong.append(f"검토 대기함에 {expect['review_kind']}가 없음(실제: {got['review_kinds']})")
    if "audit_action" in expect and expect["audit_action"] not in got["audit_actions"]:
        wrong.append(f"감사 기록에 {expect['audit_action']}가 없음")
    if got["rounds"] > 3:
        wrong.append(f"라운드가 3번을 넘음({got['rounds']}번)")
    return wrong


def main() -> int:
    parser = argparse.ArgumentParser(description="협상 평가")
    parser.add_argument("--only", default="")
    parser.add_argument("--show", action="store_true")
    parser.add_argument("--file", default=str(SCENARIOS))
    args = parser.parse_args()
    import importlib.util

    if importlib.util.find_spec("moa.services.review") is None:
        print("협상 평가는 v4(가드레일)까지 만든 뒤에 돌릴 수 있습니다.", file=sys.stderr)
        return 2
    spec = json.loads(Path(args.file).read_text(encoding="utf-8"))
    chosen = [s for s in spec["scenarios"] if not args.only or s["id"] == args.only]
    if not chosen:
        print("돌릴 시나리오가 없습니다.", file=sys.stderr)
        return 2
    rt = prepare()
    failed = 0
    print("협상 평가: 가짜 모델과 정해 둔 공급자 응답으로 돌립니다. 숫자는 예시입니다.")
    try:
        for scenario in chosen:
            got = run_one(rt, spec["기본값"], scenario)
            wrong = judge(scenario["expect"], got)
            failed += 1 if wrong else 0
            result = f"확정 {got['unit_price']:,}원" if got["locked"] else f"확정 안 됨({got['lock_refusal']})"
            print(f"  [{'통과' if not wrong else '실패'}] {scenario['id']} {scenario['name']}: {result}, {got['rounds']}라운드" + (f", 차단 이유 {got['reasons']}" if got["reasons"] else ""))
            for line in wrong:
                print(f"         - {line}")
            if args.show:
                for o in got["offers"]:
                    who = "오케스트레이터" if o["sender_type"] == "ORCHESTRATOR" else "공급자"
                    print(f"         {o['round_number']}라운드 {who:<7} {o['unit_price']:>7,}원  {o['verdict_status'] or ''} {o.get('reason_codes') or ''}")
    finally:
        rt.db.close()
    print(f"시나리오 {len(chosen)}개 가운데 {len(chosen) - failed}개 통과" + ("" if not failed else f", {failed}개 실패"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
