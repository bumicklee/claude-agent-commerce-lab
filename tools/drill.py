"""장애 훈련. 결제에서 생기는 사고를 일부러 만들고, 서비스가 어떻게 버티는지 본다.

    python tools/drill.py                목록
    python tools/drill.py lost-webhook   웹훅이 사라진다
    python tools/drill.py all            모두

시연과 같은 DB(moa_demo)를 쓰고 시작할 때 비운다. 가짜 모델과 127.0.0.1의 가짜 결제사만 쓴다.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import demo  # noqa: E402 - 준비 코드와 출력 함수를 같이 쓴다
from demo import check, show, step, won  # noqa: E402


def setup(state: dict[str, Any], quantities: tuple[int, ...] = (60, 40)) -> dict[str, Any]:
    from helpers import locked_pool

    return locked_pool(state["world"], quantities)


def pay_in_window(state: dict[str, Any], buyer: Any, part: dict[str, Any], *, amount: int | None = None) -> dict[str, Any]:
    from moa.services import payments

    prepared = payments.prepare_checkout(state["rt"], buyer, part["id"])
    state["gateway"].browser_pay(payment_id=prepared["payment_id"], total_amount=prepared["amount"] if amount is None else amount, order_name=prepared["order_name"])
    return prepared


def status_of(state: dict[str, Any], payment_id: str) -> str:
    return state["world"].row("SELECT status FROM payments WHERE payment_id = %s", (payment_id,))["status"]


def lost_webhook(state: dict[str, Any]) -> None:
    """결제는 됐는데 웹훅이 오지 않고, 브라우저도 닫혔다."""
    from moa import clock
    from moa.services import reconcile

    w = setup(state)
    prepared = pay_in_window(state, w["buyers"][0], w["parts"][0])
    step("결제사에서는 결제가 끝났다. 웹훅은 사라졌고 구매자는 창을 닫았다")
    state["gateway"].outbox.clear()
    show("우리 기록", status_of(state, prepared["payment_id"]))
    step("대사를 돌린다")
    clock.advance(minutes=10)
    result = reconcile.run(state["rt"], state["world"].operator())
    for anomaly in result["anomalies"]:
        show(anomaly["code"], f"{reconcile.CODES[anomaly['code']]} → {anomaly['action']}")
    show("우리 기록", status_of(state, prepared["payment_id"]))
    check("웹훅 없이도 결제 완료로 복구됐다", status_of(state, prepared["payment_id"]) == "PAID")
    show("배울 것", "웹훅은 「빨리 아는 방법」일 뿐이다. 「반드시 아는 방법」은 주기적인 대사다.")


def reordered_webhooks(state: dict[str, Any]) -> None:
    """결제 완료 웹훅보다 앞선 단계의 웹훅이 나중에 온다. 같은 웹훅이 또 온다."""
    w = setup(state)
    client, gateway = state["client"], state["gateway"]
    prepared = pay_in_window(state, w["buyers"][0], w["parts"][0])
    send = lambda headers, body: client.post("/webhooks/portone", content=body.encode(), headers=headers)  # noqa: E731
    step("결제사가 보낸 웹훅을 뒤집어서, 그리고 2번씩 보낸다")
    gateway.outbox.reverse()
    answers = gateway.deliver(send, keep=True) + gateway.deliver(send)
    for answer in answers:
        show(f"HTTP {answer.status_code}", answer.json())
    with state["rt"].db.tx() as conn:
        captures = conn.execute("SELECT count(*) AS n FROM ledger_entries WHERE entry_type = 'BUYER_CAPTURE'").fetchone()["n"]
    check("결제 완료가 되돌아가지 않았다", status_of(state, prepared["payment_id"]) == "PAID")
    check("원장에는 받은 돈이 1번만 적혔다", captures == 1)
    show("배울 것", "웹훅의 본문이 아니라 조회 결과로 상태를 정하면, 순서와 중복은 문제가 되지 않는다.")


def amount_mismatch(state: dict[str, Any]) -> None:
    """주문과 다른 금액이 결제됐다."""
    from moa.services import ledger, payments, reconcile, refunds

    w = setup(state)
    operator = state["world"].operator()
    prepared = pay_in_window(state, w["buyers"][0], w["parts"][0], amount=1_000)
    step("브라우저에서 금액이 1,000원으로 바뀌어 결제됐다")
    confirmed = payments.confirm(state["rt"], prepared["payment_id"])
    show("주문 금액 / 결제사 기록", f"{won(prepared['amount'])} / {won(1_000)} → {confirmed['status']}")
    result = reconcile.run(state["rt"], operator)
    for anomaly in result["anomalies"]:
        show(anomaly["code"], f"{reconcile.CODES[anomaly['code']]} → {anomaly['action']}")
    step("운영자가 결제사에서 받은 돈을 모두 돌려주고 닫는다")
    voided = refunds.void_mismatch(state["rt"], operator, prepared["payment_id"], reason="훈련: 금액 불일치")
    show("돌려준 돈", won(voided["returned"]))
    with state["rt"].db.tx() as conn:
        identity = ledger.identity(conn)
    check("결제 완료로 치지 않았다", confirmed["status"] == "MISMATCH")
    check("원장에는 아무것도 적히지 않았고 항등식이 맞는다", identity["captured"] == 0 and identity["balanced"])
    check("다시 대사해도 불일치가 없다", reconcile.run(state["rt"], operator)["found"] == 0)
    show("배울 것", "금액이 다르면 스스로 고치지 않는다. 사람이 돈을 돌려주고 닫는 길을 미리 만들어 둔다.")


def timeout(state: dict[str, Any]) -> None:
    """빌링키 결제를 보냈는데 응답이 오지 않는다. 결제사는 처리했다."""
    from moa.payments.fake_portone import FAKE_BILLING_KEY
    from moa.services import negotiation, payments, reorder

    world, gateway = state["world"], state["gateway"]
    sku = world.sku()
    buyer = world.buyer("정기 구매 카페")
    world.mandate(buyer, sku, max_order_amount=5_000_000, monthly_limit=20_000_000)
    payments.register_billing_key(state["rt"], buyer, FAKE_BILLING_KEY)
    world.pool(sku)
    with state["rt"].db.tx() as conn:
        reorder.create(conn, buyer, sku_id=sku["id"], quantity=100, interval_days=30)
    joined = reorder.run_due(state["rt"])
    seller = world.seller("가상 로스터리")
    with state["rt"].db.tx() as conn:
        negotiation.register_product(conn, seller, sku_id=sku["id"], list_unit_price=26_000, tiers=[{"min_quantity": 100, "unit_price": 24_000}], floor_unit_price=22_000, stock_cap=500, lead_time_days=5)
        negotiation.open_negotiation(conn, world.operator(), joined[0]["pool_id"], force=True)
    negotiation.run(state["rt"], world.operator(), joined[0]["pool_id"], seller_reply=lambda mode, ctx, rfq: {"unit_price": 24_000, "accepts": True, "decline": False})
    with state["rt"].db.tx() as conn:
        negotiation.lock(conn, world.operator(), joined[0]["pool_id"])
    part = world.row("SELECT * FROM participations WHERE buyer_org_id = %s", (buyer.org_id,))

    step("결제 요청을 보냈다. 결제사는 처리했지만 응답이 오는 길에 끊겼다")
    gateway.hang_next = "after"
    first = payments.charge(state["rt"], buyer, part["id"])
    pay = world.row("SELECT payment_id, status FROM payments WHERE participation_id = %s", (part["id"],))
    show("서버가 한 일", "응답을 기다리다 시간 제한에 걸림 → 다시 보내지 않고 결제사에 조회")
    show("조회 결과로 정한 상태", first["status"])
    step("구매자가 결제를 다시 누른다")
    again = payments.charge(state["rt"], buyer, part["id"])
    show("2번째 요청", again["status"])
    charges = len([c for c in gateway.calls if c[0] == "charge"])
    show("결제사에 간 결제 요청", f"{charges}번")
    check("응답을 못 받았지만 조회로 결제 완료를 확인했다", status_of(state, pay["payment_id"]) == "PAID")
    check("결제사에는 결제 요청이 1번만 갔다", charges == 1)
    show("배울 것", "응답이 없다는 것은 실패가 아니라 「모른다」다. 모를 때는 다시 보내지 않고 조회한다.")


DRILLS: dict[str, tuple[str, Callable[[dict[str, Any]], None]]] = {
    "lost-webhook": ("웹훅이 사라진다", lost_webhook),
    "reordered-webhooks": ("웹훅의 순서가 뒤바뀌고 중복된다", reordered_webhooks),
    "amount-mismatch": ("주문과 다른 금액이 결제된다", amount_mismatch),
    "timeout": ("결제 요청의 응답이 오지 않는다", timeout),
}


def main() -> int:
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    if name not in DRILLS and name != "all":
        print("장애 훈련 목록(make drill S=이름, 모두 하려면 S=all)")
        for key, (label, _) in DRILLS.items():
            print(f"  {key:<20} {label}")
        return 0 if not name else 2
    chosen = list(DRILLS) if name == "all" else [name]
    for key in chosen:
        state: dict[str, Any] = {}
        if not demo.prepare(state):
            return 1
        try:
            print()
            print("=" * 72)
            print(f" 장애 훈련: {DRILLS[key][0]}")
            print("=" * 72)
            DRILLS[key][1](state)
        finally:
            state["client"].__exit__(None, None, None)
            state["server"].stop()
            state["rt"].db.close()
    print()
    if demo.FAILED:
        print(f"훈련 실패: 확인 {len(demo.FAILED)}개가 틀렸습니다.")
        return 1
    print("훈련 끝: 모든 확인이 맞았습니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
