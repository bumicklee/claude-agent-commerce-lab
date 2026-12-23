"""테스트와 시연이 함께 쓰는 준비 도구. 가상의 회사와 사람만 쓴다."""

from __future__ import annotations

import threading
from datetime import timedelta
from typing import Any, Callable

from moa import clock
from moa.auth import Actor
from moa.services import accounts, catalog, mandates, pools

PASSWORD = "FAKE-password-for-lab"

SKUS = {
    "COFFEE-1KG": dict(name="커피 원두 1kg", kind="커피", base_unit="g", pack_quantity=1000, reference_unit_price=26_000, aliases=["원두", "커피"]),
    "CATFOOD-2KG": dict(name="고양이 사료 2kg", kind="반려동물", base_unit="g", pack_quantity=2000, reference_unit_price=22_000, aliases=["고양이 사료", "캣푸드"]),
    "DOGGUM-20": dict(name="강아지 껌 20개입", kind="반려동물", base_unit="ea", pack_quantity=20, reference_unit_price=12_000, aliases=["강아지 껌", "개껌"]),
}
TIERS = [{"min_quantity": 50, "unit_price": 26_000}, {"min_quantity": 100, "unit_price": 24_500}, {"min_quantity": 200, "unit_price": 23_000}]


class World:
    def __init__(self, rt: Any) -> None:
        self.rt, self.db = rt, rt.db
        self._n = 0
        self._operator: Actor | None = None

    def _register(self, kind: str, name: str) -> Actor:
        self._n += 1
        with self.db.tx() as conn:
            out = accounts.register(conn, kind=kind, org_name=name, email=f"user{self._n}@example.com", password=PASSWORD, display_name=name)
            return accounts.actor_for_user(conn, str(out["user"]["id"]))

    def operator(self) -> Actor:
        if self._operator is None:
            self._operator = self._register("PLATFORM", "moa 운영")
        return self._operator

    def buyer(self, name: str = "카페 모아") -> Actor:
        return self._register("BUYER", name)

    def seller(self, name: str = "가상 로스터리") -> Actor:
        return self._register("SELLER", name)

    def email_of(self, actor: Actor) -> str:
        with self.db.tx() as conn:
            return conn.execute("SELECT email FROM users WHERE id = %s", (actor.id,)).fetchone()["email"]

    def sku(self, code: str = "COFFEE-1KG") -> dict[str, Any]:
        with self.db.tx() as conn:
            found = conn.execute("SELECT * FROM skus WHERE code = %s", (code,)).fetchone()
            return found or catalog.create_sku(conn, self.operator(), code=code, **SKUS[code])

    def mandate(self, buyer: Actor, sku: dict[str, Any], **over: Any) -> dict[str, Any]:
        args = dict(sku_id=sku["id"], max_unit_price=28_000, max_order_amount=1_000_000, monthly_limit=3_000_000, expires_at=clock.now() + timedelta(days=90))
        args.update(over)
        with self.db.tx() as conn:
            return mandates.sign(conn, buyer, **args)

    def pool(self, sku: dict[str, Any], **over: Any) -> dict[str, Any]:
        args = dict(sku_id=sku["id"], region="KR-11", list_unit_price=28_000, tiers=TIERS, target_quantity=100, deadline_at=clock.now() + timedelta(days=3))
        args.update(over)
        with self.db.tx() as conn:
            return pools.create(conn, self.operator(), **args)

    def join(self, buyer: Actor, pool: dict[str, Any], quantity: int, **kw: Any) -> dict[str, Any]:
        with self.db.tx() as conn:
            return pools.join(conn, buyer, pool["id"], quantity, **kw)

    def row(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        with self.db.tx() as conn:
            return conn.execute(sql, params).fetchone()

    def rows(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self.db.tx() as conn:
            return conn.execute(sql, params).fetchall()


def run_together(jobs: list[Callable[[], Any]]) -> list[Any]:
    """여러 일을 스레드로 동시에 시작한다. 결과 또는 예외를 순서대로 돌려준다."""
    barrier = threading.Barrier(len(jobs))
    results: list[Any] = [None] * len(jobs)

    def run(index: int, job: Callable[[], Any]) -> None:
        barrier.wait()
        try:
            results[index] = job()
        except Exception as exc:  # noqa: BLE001 - 테스트가 예외를 결과로 받는다
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i, job)) for i, job in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


def locked_pool(world: World, quantities: tuple[int, ...] = (60, 40), *, via: str = "USER", unit_price: int = 24_000, sku_code: str = "COFFEE-1KG", stock_cap: int = 500, tiers: list[dict[str, int]] | None = None, buyers: list[Actor] | None = None, **pool_over: Any) -> dict[str, Any]:
    """조건이 확정된 공동구매(v3 이상). 공급자 1곳이 unit_price로 답해 확정된다."""
    from moa.services import negotiation

    sku = world.sku(sku_code)
    pool = world.pool(sku, **pool_over)
    buyers = buyers or [world.buyer(f"카페 {i + 1}호점") for i in range(len(quantities))]
    for buyer, quantity in zip(buyers, quantities):
        if not world.row("SELECT 1 FROM mandates WHERE buyer_org_id = %s AND sku_id = %s AND status = 'ACTIVE'", (buyer.org_id, sku["id"])):
            world.mandate(buyer, sku, max_order_amount=5_000_000, monthly_limit=20_000_000)
        world.join(buyer, pool, quantity, via=via)
    seller = world.seller("가상 로스터리")
    with world.db.tx() as conn:
        negotiation.register_product(
            conn, seller, sku_id=sku["id"], list_unit_price=26_000, tiers=tiers if tiers is not None else [{"min_quantity": 50, "unit_price": 24_800}, {"min_quantity": 100, "unit_price": 24_000}],
            floor_unit_price=min(21_000, unit_price - 1_000), stock_cap=stock_cap, lead_time_days=5,
        )
        negotiation.open_negotiation(conn, world.operator(), pool["id"], force=True)
    negotiation.run(world.rt, world.operator(), pool["id"], seller_reply=lambda mode, ctx, rfq: {"unit_price": unit_price, "accepts": True, "decline": False})
    with world.db.tx() as conn:
        out = negotiation.lock(conn, world.operator(), pool["id"])
    parts = [world.row("SELECT * FROM participations WHERE pool_id = %s AND buyer_org_id = %s", (pool["id"], b.org_id)) for b in buyers]
    return {"sku": sku, "pool": out["pool"], "buyers": buyers, "parts": parts, "seller": seller}


def login(client: Any, world: World, actor: Actor) -> dict[str, str]:
    token = client.post("/v1/login", json={"email": world.email_of(actor), "password": PASSWORD}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def paid_pool(world: World, quantities: tuple[int, ...] = (60, 40), **kw: Any) -> dict[str, Any]:
    """모든 참여자가 결제창에서 결제를 마친 공동구매(v5 이상)."""
    from moa.services import payments

    w = locked_pool(world, quantities, **kw)
    gateway = world.rt.extras["gateway"]
    w["payment_ids"] = []
    for buyer, part in zip(w["buyers"], w["parts"]):
        prepared = payments.prepare_checkout(world.rt, buyer, part["id"])
        gateway.browser_pay(payment_id=prepared["payment_id"], total_amount=prepared["amount"], order_name=prepared["order_name"])
        assert payments.confirm(world.rt, prepared["payment_id"])["status"] == "PAID"
        w["payment_ids"].append(prepared["payment_id"])
    gateway.outbox.clear()
    return w


def shipped_pool(world: World, quantities: tuple[int, ...] = (60, 40), **kw: Any) -> dict[str, Any]:
    """주문과 출고까지 끝난 공동구매(v6 이상)."""
    from moa.services import settlement

    w = paid_pool(world, quantities, **kw)
    with world.db.tx() as conn:
        settlement.place_order(conn, world.operator(), w["pool"]["id"])
        settlement.mark_shipped(conn, w["seller"], w["pool"]["id"], carrier="가상택배", tracking_no="FAKE-0000-0001")
    return w
