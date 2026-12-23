"""주요 화면을 docs/screens/ 아래에 PNG로 찍는다(v8 이상).

    python tools/screens.py                 모든 화면
    python tools/screens.py --only buyer    이름에 buyer가 들어간 화면만

- 가상의 회사와 가짜 결제사만 쓴다. DB는 moa_screens를 쓰고 시작할 때 비운다.
- 서버는 127.0.0.1의 빈 포트에 잠깐 띄웠다가 내린다. 헤드리스 크롬은 127.0.0.1 밖으로 나가지 못하게 막아 둔다.
- 로그인한 화면은 이 도구 안에서만 쓰는 포장(?__as=buyer)으로 세션 쿠키를 넣어 찍는다. 앱의 코드에는 그런 문이 없다.
- 크롬이 없으면 찍지 않고 이유를 알려 준다. 찍은 화면은 사람이 직접 열어 확인한다.
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "src"))

DB_URL = os.environ.get("MOA_SCREENS_DATABASE_URL", "postgresql://moa@127.0.0.1:54329/moa_screens")
os.environ["MOA_DATABASE_URL"] = DB_URL
os.environ.setdefault("MOA_ENV", "test")
OUT = ROOT / "docs" / "screens"
CHROME = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
]
COOKIES = {"buyer": "moa_session", "seller": "moa_session", "admin": "moa_admin"}


def find_chrome() -> str | None:
    for name in CHROME:
        if os.path.isabs(name) and os.path.exists(name):
            return name
        found = shutil.which(name)
        if found:
            return found
    return None


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def prepare() -> dict[str, Any]:
    """화면에 보여 줄 가상의 상황을 만든다: 모집 중 1건, 결제 대기 1건, 출고와 분쟁 1건, 정기 구매, 알림."""
    import psycopg
    from helpers import PASSWORD, World, locked_pool, paid_pool

    from moa import clock, config, hooks
    from moa.agents.llm import FakeLLM
    from moa.db import migrate
    from moa.db.core import Database
    from moa.payments import fake_portone
    from moa.runtime import Runtime
    from moa.services import approvals, catalog, payments, refunds, reorder, scheduler, settlement, webaccounts

    name = DB_URL.rsplit("/", 1)[1]
    if not name.endswith("_screens"):
        raise SystemExit("화면용 DB 이름은 _screens로 끝나야 합니다. 실습용 DB를 지우지 않기 위해서입니다.")
    try:
        with psycopg.connect(DB_URL.rsplit("/", 1)[0] + "/postgres", autocommit=True, connect_timeout=3) as conn:
            if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
                conn.execute(f'CREATE DATABASE "{name}"')
        with psycopg.connect(DB_URL, autocommit=True) as conn:
            conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    except psycopg.OperationalError:
        raise SystemExit("PostgreSQL에 접속하지 못했습니다. make db-up을 먼저 실행하세요.") from None
    migrate.upgrade(DB_URL)
    clock.reset()
    hooks.load_optional()
    server = fake_portone.FakePortOneServer().start()
    rt = Runtime(settings=config.load(), db=Database(DB_URL, max_size=16), llm=FakeLLM(), provider=server.provider())
    rt.extras["gateway"] = server.gateway
    world = World(rt)
    operator = world.operator()
    cafe, cat_cafe = world.buyer("카페 모아"), world.buyer("가상 캣카페")
    coffee, catfood = world.sku("COFFEE-1KG"), world.sku("CATFOOD-2KG")

    # 1) 출고까지 간 커피 원두: 카페 모아가 분쟁을 열고, 가상 캣카페는 수령을 확인한다
    done = paid_pool(world, (60, 40), buyers=[cafe, cat_cafe])
    seller = done["seller"]
    with rt.db.tx() as conn:
        settlement.place_order(conn, operator, done["pool"]["id"])
        settlement.mark_shipped(conn, seller, done["pool"]["id"], carrier="가상택배", tracking_no="FAKE-0000-1234")
        settlement.confirm_receipt(conn, cat_cafe, done["parts"][1]["id"])
        refunds.open_dispute(conn, cafe, done["parts"][0]["id"], reason="상자 2개가 젖은 채로 왔습니다.")
    # 2) 조건이 확정돼 결제를 기다리는 고양이 사료
    waiting = locked_pool(world, (30, 20), sku_code="CATFOOD-2KG", unit_price=19_800, buyers=[cafe, cat_cafe], target_quantity=50)
    payments.prepare_checkout(rt, cafe, waiting["parts"][0]["id"])
    # 3) 모집 중인 커피 원두: 캣카페가 참여했고, 카페 모아의 에이전트는 한도를 넘어 승인을 기다린다
    recruiting = world.pool(coffee, deadline_at=clock.now() + timedelta(days=5), max_quantity=400)
    world.join(cat_cafe, recruiting, 45)
    payments.register_billing_key(rt, cafe, fake_portone.FAKE_BILLING_KEY)
    with rt.db.tx() as conn:
        key = approvals.issue_key(conn, cafe, name="매장 구매 에이전트")
        agent = approvals.actor_for_key(conn, key["key"])
        approvals.join_or_ask(conn, agent, recruiting["id"], 250)
        catalog.create_intent(conn, cafe, sku_id=coffee["id"], quantity=20, max_unit_price=27_000, raw_text="원두 1kg 20봉지, 다음 달 초까지")
        reorder.create(conn, cafe, sku_id=catfood["id"], quantity=30, interval_days=30, first_run_in_days=30)
        webaccounts.create_inquiry(conn, email="visitor@example.com", name="가상 방문자", topic=webaccounts.TOPICS[0], message="공급자로 입점하고 싶습니다. 절차를 알려 주세요.")
    scheduler.tick(rt)

    tokens = {}
    with rt.db.tx() as conn:
        for who, actor, surface in (("buyer", cafe, "WEB"), ("seller", seller, "WEB"), ("admin", operator, "ADMIN")):
            email = world.email_of(actor)
            webaccounts.mark_verified(conn, email)
            tokens[who] = webaccounts.login(conn, email=email, password=PASSWORD, surface=surface, ip="127.0.0.1")["token"]
    return {"rt": rt, "server": server, "tokens": tokens, "open": recruiting["id"], "pay": waiting["parts"][0]["id"], "done_part": done["parts"][0]["id"], "done_pool": done["pool"]["id"], "payment": done["payment_ids"][0]}


def wrap(app: Any, tokens: dict[str, str]) -> Any:
    """?__as=buyer가 붙은 요청에 그 사람의 세션 쿠키를 넣는다. 이 도구가 띄운 서버에서만 쓴다."""

    async def wrapped(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            query = parse_qsl(scope.get("query_string", b"").decode(), keep_blank_values=True)
            who = dict(query).get("__as")
            if who in tokens:
                scope = dict(scope)
                scope["query_string"] = urlencode([(k, v) for k, v in query if k != "__as"]).encode()
                scope["headers"] = [(k, v) for k, v in scope["headers"] if k != b"cookie"] + [(b"cookie", f"{COOKIES[who]}={tokens[who]}".encode())]
        await app(scope, receive, send)

    return wrapped


def pages(state: dict[str, Any]) -> list[tuple[str, str | None, str, int]]:
    """(파일 이름, 누구로, 주소, 창 높이)"""
    o, pay, part, pool, payment = state["open"], state["pay"], state["done_part"], state["done_pool"], state["payment"]
    return [
        ("01-home", None, "/", 1900), ("02-pools", None, "/pools", 1200), ("03-pool", None, f"/pools/{o}", 1500), ("04-agents", None, "/agents", 1500),
        ("05-signup", None, "/signup", 1300), ("06-login", None, "/login", 900), ("07-terms", None, "/terms", 1700), ("08-refund-policy", None, "/refund-policy", 1500), ("09-contact", None, "/contact", 1100),
        ("10-buyer-dashboard", "buyer", "/app", 1300), ("11-buyer-intents", "buyer", "/app/intents", 1100), ("12-buyer-mandates", "buyer", "/app/mandates", 1500),
        ("13-buyer-pools", "buyer", "/app/pools", 1200), ("14-buyer-participations", "buyer", "/app/participations", 1000), ("15-buyer-participation", "buyer", f"/app/participations/{part}", 1400),
        ("16-buyer-approvals", "buyer", "/app/approvals", 1000), ("17-buyer-pay", "buyer", f"/app/pay/{pay}", 1200), ("18-buyer-payments", "buyer", "/app/payments", 900),
        ("19-buyer-receipt", "buyer", f"/app/payments/{payment}/receipt", 1100), ("20-buyer-subscriptions", "buyer", "/app/subscriptions", 1400), ("21-buyer-agent-keys", "buyer", "/app/agent-keys", 1000),
        ("22-buyer-notifications", "buyer", "/app/notifications", 1100),
        ("30-seller-dashboard", "seller", "/app/seller", 1100), ("31-seller-products", "seller", "/app/seller/products", 1400), ("32-seller-rfqs", "seller", "/app/seller/rfqs", 1200),
        ("33-seller-orders", "seller", "/app/seller/orders", 1000), ("34-seller-settlements", "seller", "/app/seller/settlements", 1000),
        ("40-admin-login", None, "/admin/login", 900), ("41-admin-dashboard", "admin", "/admin", 1400), ("42-admin-orgs", "admin", "/admin/orgs", 1100), ("43-admin-pools", "admin", "/admin/pools", 1700),
        ("44-admin-pool", "admin", f"/admin/pools/{pool}", 2200), ("45-admin-review", "admin", "/admin/review", 1200), ("46-admin-disputes", "admin", "/admin/disputes", 1100),
        ("47-admin-settlements", "admin", "/admin/settlements", 1200), ("48-admin-recon", "admin", "/admin/recon", 1200), ("49-admin-safety", "admin", "/admin/safety", 1000),
        ("50-admin-audit", "admin", "/admin/audit", 1500), ("51-admin-inquiries", "admin", "/admin/inquiries", 1000), ("52-admin-outbox", "admin", "/admin/outbox", 1500), ("53-admin-jobs", "admin", "/admin/jobs", 1600),
    ]


def shoot(chrome: str, profile: str, url: str, target: Path, height: int) -> bool:
    command = [
        chrome, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check", "--hide-scrollbars",
        "--disable-background-networking", "--disable-component-update", "--disable-sync", "--disable-extensions",
        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",  # 127.0.0.1 밖의 이름은 풀리지 않는다
        f"--user-data-dir={profile}", f"--window-size=1280,{height}", f"--screenshot={target}", url,
    ]
    try:
        subprocess.run(command, capture_output=True, timeout=60, check=False)
    except subprocess.TimeoutExpired:
        return False
    return target.exists() and target.stat().st_size > 5_000


def main() -> int:
    parser = argparse.ArgumentParser(description="주요 화면 찍기")
    parser.add_argument("--only", default="")
    parser.add_argument("--out", default=str(OUT))
    args = parser.parse_args()
    chrome = find_chrome()
    if chrome is None:
        print("크롬을 찾지 못해 화면을 찍지 않았습니다. 크롬이나 크로미움을 설치한 뒤 다시 실행하세요.", file=sys.stderr)
        return 2
    import uvicorn

    from moa.api.app import create_app

    state = prepare()
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(wrap(create_app(state["rt"]), state["tokens"]), host="127.0.0.1", port=port, log_level="warning", access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    failed = []
    try:
        with tempfile.TemporaryDirectory(prefix="moa-chrome-") as profile:
            for name, who, path, height in pages(state):
                if args.only and args.only not in name:
                    continue
                joiner = "&" if "?" in path else "?"
                url = f"http://127.0.0.1:{port}{path}" + (f"{joiner}__as={who}" if who else "")
                done = shoot(chrome, profile, url, out / f"{name}.png", height)
                print(f"  {'찍음' if done else '실패'}  {name}.png  {path}")
                if not done:
                    failed.append(name)
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        state["server"].stop()
        state["rt"].db.close()
    print(f"화면을 {out} 아래에 찍었습니다. 사람이 열어 확인하세요." if not failed else f"찍지 못한 화면 {len(failed)}개: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
