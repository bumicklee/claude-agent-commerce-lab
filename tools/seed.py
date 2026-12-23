"""실습용 DB(moa)에 샘플 데이터를 넣는다. 여러 번 실행해도 같은 상태가 된다.

가상의 회사와 example.com 주소만 쓴다. 비밀번호는 실습용 가짜 값이다.
"""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

PASSWORD = "FAKE-password-for-lab"

SKUS = [
    dict(code="COFFEE-1KG", name="커피 원두 1kg", kind="커피", base_unit="g", pack_quantity=1000, reference_unit_price=26_000, aliases=["원두", "커피"]),
    dict(code="CATFOOD-2KG", name="고양이 사료 2kg", kind="반려동물", base_unit="g", pack_quantity=2000, reference_unit_price=22_000, aliases=["고양이 사료", "캣푸드"]),
    dict(code="DOGGUM-20", name="강아지 껌 20개입", kind="반려동물", base_unit="ea", pack_quantity=20, reference_unit_price=12_000, aliases=["강아지 껌", "개껌"]),
]
POOLS = {
    "COFFEE-1KG": dict(list_unit_price=28_000, tiers=[{"min_quantity": 50, "unit_price": 26_000}, {"min_quantity": 100, "unit_price": 24_500}, {"min_quantity": 200, "unit_price": 23_000}], target_quantity=100),
    "CATFOOD-2KG": dict(list_unit_price=22_000, tiers=[{"min_quantity": 50, "unit_price": 20_500}, {"min_quantity": 100, "unit_price": 19_800}], target_quantity=50),
    "DOGGUM-20": dict(list_unit_price=12_000, tiers=[{"min_quantity": 30, "unit_price": 11_000}], target_quantity=30),
}
PRODUCTS = [
    ("seller1@example.com", "COFFEE-1KG", dict(list_unit_price=26_000, tiers=[{"min_quantity": 50, "unit_price": 24_800}, {"min_quantity": 100, "unit_price": 24_000}, {"min_quantity": 150, "unit_price": 23_200}], floor_unit_price=22_000, stock_cap=400, lead_time_days=5)),
    ("seller2@example.com", "CATFOOD-2KG", dict(list_unit_price=21_000, tiers=[{"min_quantity": 50, "unit_price": 20_000}, {"min_quantity": 100, "unit_price": 19_400}], floor_unit_price=18_500, stock_cap=300, lead_time_days=4)),
    ("seller2@example.com", "DOGGUM-20", dict(list_unit_price=11_500, tiers=[{"min_quantity": 30, "unit_price": 10_800}], floor_unit_price=9_500, stock_cap=200, lead_time_days=3)),
]
ACCOUNTS = [
    ("PLATFORM", "moa 운영", "operator@example.com"),
    ("BUYER", "카페 모아", "buyer1@example.com"),
    ("BUYER", "가상 캣카페", "buyer2@example.com"),
    ("SELLER", "가상 로스터리", "seller1@example.com"),
    ("SELLER", "예시 반려용품", "seller2@example.com"),
]


def main() -> int:
    import importlib.util

    from moa import clock, runtime
    from moa.services import accounts, catalog, mandates, pools

    rt = runtime.build()
    made: list[str] = []
    with rt.db.tx() as conn:
        actors = {}
        for kind, org, email in ACCOUNTS:
            user = conn.execute("SELECT id FROM users WHERE email = %s", (email,)).fetchone()
            if user is None:
                user = accounts.register(conn, kind=kind, org_name=org, email=email, password=PASSWORD, display_name=org)["user"]
                made.append(f"계정 {email}")
            actors[email] = accounts.actor_for_user(conn, str(user["id"]))
        operator = actors["operator@example.com"]
        skus = {}
        for spec in SKUS:
            found = conn.execute("SELECT * FROM skus WHERE code = %s", (spec["code"],)).fetchone()
            if found is None:
                found = catalog.create_sku(conn, operator, **spec)
                made.append(f"상품 {spec['code']}")
            skus[spec["code"]] = found
        for code, spec in POOLS.items():
            if conn.execute("SELECT 1 FROM pools WHERE sku_id = %s AND status = 'OPEN'", (skus[code]["id"],)).fetchone() is None:
                pools.create(conn, operator, sku_id=skus[code]["id"], region="KR-11", deadline_at=clock.now() + timedelta(days=7), max_quantity=500, **spec)
                made.append(f"공동구매 {code}")
        for email, code in (("buyer1@example.com", "COFFEE-1KG"), ("buyer2@example.com", "CATFOOD-2KG"), ("buyer2@example.com", "DOGGUM-20")):
            buyer = actors[email]
            if conn.execute("SELECT 1 FROM mandates WHERE buyer_org_id = %s AND sku_id = %s AND status = 'ACTIVE'", (buyer.org_id, skus[code]["id"])).fetchone() is None:
                price = POOLS[code]["list_unit_price"]
                mandates.sign(conn, buyer, sku_id=skus[code]["id"], max_unit_price=price, max_order_amount=1_000_000, monthly_limit=3_000_000, expires_at=clock.now() + timedelta(days=90))
                made.append(f"위임장 {email} {code}")
        if importlib.util.find_spec("moa.services.negotiation"):
            from moa.services import negotiation

            for email, code, spec in PRODUCTS:
                seller = actors[email]
                if conn.execute("SELECT 1 FROM seller_products WHERE seller_org_id = %s AND sku_id = %s", (seller.org_id, skus[code]["id"])).fetchone() is None:
                    negotiation.register_product(conn, seller, sku_id=skus[code]["id"], **spec)
                    made.append(f"공급 단가표 {email} {code}")
    if importlib.util.find_spec("moa.services.webaccounts"):
        from moa.services import webaccounts

        with rt.db.tx() as conn:  # 화면(v8)은 이메일을 확인한 계정만 로그인된다. 샘플 계정은 확인된 것으로 해 둔다
            for _kind, _org, email in ACCOUNTS:
                webaccounts.mark_verified(conn, email)
    rt.db.close()
    fake_server = getattr(rt.provider, "fake_server", None)
    if fake_server is not None:
        fake_server.stop()
    print("샘플 데이터: " + (", ".join(made) if made else "이미 들어 있습니다."))
    print("로그인 계정(실습용 가짜 비밀번호: FAKE-password-for-lab)")
    for kind, org, email in ACCOUNTS:
        print(f"  {kind:<8} {org:<10} {email}")
    if importlib.util.find_spec("moa.services.webaccounts"):
        print("다음: make run → http://127.0.0.1:8000/ (구매자와 공급자), http://127.0.0.1:8000/admin/login (운영자), http://127.0.0.1:8000/docs (API)")
    else:
        print("다음: make run → http://127.0.0.1:8000/docs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
