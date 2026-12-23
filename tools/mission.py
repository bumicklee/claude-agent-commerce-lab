"""미션 채점기. 3부, 4부, 5부의 끝에 있는 미션을 스스로 점검한다.

    python tools/mission.py 3    내 상품 1개를 추가하고 참여시키기(실습용 DB를 본다)
    python tools/mission.py 4    내 가드레일 규칙 1개와 테스트 추가
    python tools/mission.py 5    불일치 시나리오 1개를 만들고 잡아내기

채점기는 「했는가」를 볼 뿐 「잘했는가」는 보지 못한다. 항목마다 스스로 물어볼 질문을 함께 보여 준다.
미션의 내용은 docs/missions.md에 있다.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

SAMPLE_SKUS = ("COFFEE-1KG", "CATFOOD-2KG", "DOGGUM-20")
# 이 저장소가 처음부터 가진 판정 이유 코드. 미션 4는 여기에 없는 코드를 1개 더한다.
BASE_CODES = {
    "ABNORMALLY_HIGH_PRICE", "ABNORMALLY_LOW_PRICE", "BELOW_SELLER_FLOOR", "COLLUSION_CONFIRMED", "EMBEDDED_INSTRUCTION", "FX_RATE",
    "INVALID_NUMERIC_BOUNDS", "INVALID_TERMS_VALUE", "MAX_NEGOTIATION_ROUND_EXCEEDED", "QUANTITY_CHANGED", "RAW_MATERIAL_COST", "SHIPPING_COST",
    "SUBSTITUTE_REQUIRES_HUMAN", "UNAUTHORIZED_TERMS_KEY", "UNEXPLAINED_PRICE_INCREASE", "UNIT_PACK_MISMATCH", "BLOCKED", "PASSED",
    "ORCHESTRATOR", "SELLER_AGENT", "SELLER_HUMAN", "BELOW_MOQ", "LEAD_TIME_TOO_LONG", "OVER_STOCK_CAP", "SUBSTITUTE_NEEDS_HUMAN",
}

results: list[tuple[bool, str, str]] = []


def item(ok: bool, label: str, hint: str = "") -> bool:
    results.append((ok, label, hint))
    return ok


def run_pytest(*paths: str) -> tuple[bool, str]:
    done = subprocess.run([sys.executable, "-m", "pytest", "-o", "addopts=", "-q", "-p", "no:cacheprovider", *paths], cwd=ROOT, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    lines = [line for line in done.stdout.strip().splitlines() if line.strip()]
    return done.returncode == 0, lines[-1] if lines else "결과 없음"


def mission_files(number: int) -> list[Path]:
    folder = ROOT / "tests" / "missions"
    return sorted(folder.glob(f"test_mission{number}*.py")) if folder.exists() else []


def _seeded(conn: object) -> bool:
    """스키마가 올라가 있고 샘플 상품 3개가 들어 있는가."""
    import psycopg

    try:
        found = conn.execute("SELECT count(*) AS n FROM skus WHERE code = ANY(%s)", (list(SAMPLE_SKUS),)).fetchone()  # type: ignore[attr-defined]
        return found["n"] == len(SAMPLE_SKUS)
    except psycopg.errors.UndefinedTable:
        return False
    finally:
        conn.rollback()  # type: ignore[attr-defined]


def mission_3() -> None:
    import psycopg
    from psycopg.rows import dict_row

    from moa import config

    try:
        conn = psycopg.connect(config.load().database_url, connect_timeout=3, row_factory=dict_row)
    except psycopg.OperationalError:
        item(False, "실습용 DB에 접속", "DB가 꺼져 있습니다. make db-up을 실행한 뒤 다시 make mission-3을 실행하세요(샘플 데이터는 채점기가 스스로 넣습니다)")
        return
    if not _seeded(conn):
        conn.close()
        print("  샘플 데이터가 없어 먼저 넣습니다(make seed와 같은 일).")
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        done = subprocess.run([sys.executable, "-m", "moa.cli", "migrate"], cwd=ROOT, capture_output=True, text=True, env=env)
        if done.returncode == 0:
            done = subprocess.run([sys.executable, str(ROOT / "tools" / "seed.py")], cwd=ROOT, capture_output=True, text=True, env=env)
        prepared = False
        if done.returncode == 0:
            conn = psycopg.connect(config.load().database_url, connect_timeout=3, row_factory=dict_row)
            prepared = _seeded(conn)
        if not item(prepared, "샘플 데이터 준비", "스스로 넣지 못했습니다. make seed를 실행해 오류 문구를 확인하세요"):
            return
        print("  샘플 계정과 상품 3개를 넣었습니다. 이제 내 상품을 추가할 차례입니다(docs/missions.md의 3부 미션).")
    with conn:
        try:
            mine = conn.execute("SELECT id, code, name FROM skus WHERE code <> ALL(%s) ORDER BY created_at", (list(SAMPLE_SKUS),)).fetchall()
        except psycopg.errors.UndefinedTable:
            item(False, "DB 스키마", "make seed를 먼저 실행하세요")
            return
        if not item(bool(mine), "샘플 3개 말고 내 상품이 1개 이상 있다", "POST /v1/skus (운영자 계정). 판매 단위와 기준 단위를 정했나요?"):
            return
        ids = [m["id"] for m in mine]
        pools = conn.execute("SELECT id, sku_id, target_quantity, tiers FROM pools WHERE sku_id = ANY(%s)", (ids,)).fetchall()
        item(bool(pools), "내 상품의 공동구매가 열려 있다", "POST /v1/pools. 가격 단계가 수량이 늘수록 내려가나요?")
        mandates = conn.execute("SELECT 1 FROM mandates WHERE sku_id = ANY(%s) AND status = 'ACTIVE'", (ids,)).fetchall()
        item(bool(mandates), "구매자가 내 상품의 위임장에 서명했다", "POST /v1/mandates (구매자 계정). 상한 단가와 한도를 왜 그 값으로 정했나요?")
        joined = conn.execute("SELECT joined_via FROM participations WHERE pool_id = ANY(%s) AND status NOT IN ('WITHDRAWN', 'EXCLUDED')", ([p["id"] for p in pools],)).fetchall() if pools else []
        item(bool(joined), "내 상품의 공동구매에 참여가 1건 이상 있다", "POST /v1/pools/{id}/join 또는 에이전트 키로 /agent/v1/pools/{id}/join")
        by_agent = any(j["joined_via"] == "AGENT" for j in joined)
        item(by_agent, "(선택) 에이전트가 참여했다", "에이전트 키를 발급하고 클로드 코드를 MCP로 연결해 참여시켜 보세요(docs/operations.md)")
    print(f"  내 상품: {', '.join(m['code'] for m in mine)}")


def mission_4() -> None:
    files = mission_files(4)
    if not item(bool(files), "tests/missions/test_mission4_*.py가 있다", "테스트를 먼저 씁니다. 통과하는 제안 1개, 막히는 제안 1개"):
        return
    source = (ROOT / "src" / "moa" / "domain" / "guardrails.py").read_text(encoding="utf-8")
    in_rules = set(re.findall(r'"([A-Z][A-Z_]{5,})"', source))
    in_tests = set(re.findall(r'"([A-Z][A-Z_]{5,})"', "\n".join(f.read_text(encoding="utf-8") for f in files)))
    new_codes = sorted((in_rules & in_tests) - BASE_CODES)
    item(bool(new_codes), "새 이유 코드가 규칙(domain/guardrails.py)과 테스트에 모두 있다", "이유 코드는 「왜 막혔는지」를 사람이 알아볼 수 있는 이름인가요?")
    count = sum(len(re.findall(r"^def test_", f.read_text(encoding="utf-8"), flags=re.M)) for f in files)
    item(count >= 2, f"테스트가 2개 이상이다(지금 {count}개)", "경계값(딱 그 값, 1 모자란 값)을 넣었나요?")
    ok, summary = run_pytest(*[str(f.relative_to(ROOT)) for f in files])
    item(ok, f"미션 테스트가 통과한다({summary})")
    ok, summary = run_pytest("tests/v4")
    item(ok, f"원래 있던 v4 테스트가 그대로 통과한다({summary})", "새 규칙이 정상 제안을 막지 않나요?")
    if new_codes:
        print(f"  새 이유 코드: {', '.join(new_codes)}")
        print("  스스로 물어볼 것: 이 차단은 사람이 풀 수 있어야 하나요, 없어야 하나요? HARD_BLOCK에 넣을지 정했나요?")


def mission_5() -> None:
    files = mission_files(5)
    if not item(bool(files), "tests/missions/test_mission5_*.py가 있다", "tests/v6/test_reconcile.py와 tools/drill.py를 참고해 불일치를 1개 만듭니다"):
        return
    text = "\n".join(f.read_text(encoding="utf-8") for f in files)
    item("reconcile.run" in text, "테스트가 대사(reconcile.run)를 돌린다")
    codes = sorted(set(re.findall(r"REC-0[1-7]", text)))
    item(bool(codes), "어느 불일치 코드(REC-01~07)로 잡히는지 확인한다", "스스로 복구되는 유형인가요, 사람에게 넘어가는 유형인가요?")
    item("identity" in text or "balanced" in text, "처리 뒤에 원장의 항등식을 확인한다", "ledger.identity(conn)['balanced']")
    ok, summary = run_pytest(*[str(f.relative_to(ROOT)) for f in files])
    item(ok, f"미션 테스트가 통과한다({summary})")
    ok, summary = run_pytest("tests/v6/test_reconcile.py")
    item(ok, f"원래 있던 대사 테스트가 그대로 통과한다({summary})")
    if codes:
        print(f"  다룬 불일치: {', '.join(codes)}")
        print("  스스로 물어볼 것: 이 불일치를 대사가 놓쳤다면 누가, 언제 알게 되나요?")


MISSIONS = {"3": ("내 상품 1개를 추가하고 참여시키기", mission_3), "4": ("내 가드레일 규칙 1개와 테스트 추가", mission_4), "5": ("불일치 시나리오 1개를 만들고 잡아내기", mission_5)}


def main() -> int:
    number = sys.argv[1] if len(sys.argv) > 1 else ""
    if number not in MISSIONS:
        print("미션 번호는 3, 4, 5입니다. 예: make mission-4")
        for key, (label, _) in MISSIONS.items():
            print(f"  {key}부 미션: {label}")
        return 2
    label, grade = MISSIONS[number]
    print(f"{number}부 미션: {label}")
    grade()
    required = [r for r in results if not r[1].startswith("(선택)")]
    for ok, text, hint in results:
        print(f"  [{'확인' if ok else '아직'}] {text}")
        if not ok and hint:
            print(f"         → {hint}")
    passed = all(r[0] for r in required)
    print()
    print("미션 완료." if passed else f"아직 남았습니다: {len([r for r in required if not r[0]])}개. docs/missions.md를 보세요.")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
