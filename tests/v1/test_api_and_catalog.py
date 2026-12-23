"""v1: HTTP API의 조직 경계와 상품 표준화. 수용 기준은 specs/v1-코어-거래.md."""

from datetime import timedelta

import pytest

from helpers import PASSWORD
from moa import clock, errors
from moa.agents.llm import FakeLLM, LLMError
from moa.services import catalog


def login(client, world, actor):
    r = client.post("/v1/login", json={"email": world.email_of(actor), "password": PASSWORD})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_H1_requests_without_token_are_rejected(client):
    for path in ("/v1/me", "/v1/pools", "/v1/mandates", "/v1/audit"):
        assert client.get(path).status_code == 401
    assert client.get("/v1/me", headers={"Authorization": "Bearer moa_sess_wrong"}).status_code == 401
    assert client.get("/healthz").json()["status"] == "ok"


def test_H2_full_flow_over_http(client, world):
    op, buyer = world.operator(), world.buyer()
    sku = world.sku()
    op_h, buyer_h = login(client, world, op), login(client, world, buyer)
    body = dict(sku_id=str(sku["id"]), list_unit_price=28_000, tiers=[{"min_quantity": 50, "unit_price": 26_000}], target_quantity=50, deadline_at=(clock.now() + timedelta(days=2)).isoformat())
    assert client.post("/v1/pools", json=body, headers=buyer_h).status_code == 403
    pool = client.post("/v1/pools", json=body, headers=op_h)
    assert pool.status_code == 201
    pool_id = pool.json()["id"]
    r = client.post("/v1/mandates", headers=buyer_h, json=dict(sku_id=str(sku["id"]), max_unit_price=27_000, max_order_amount=300_000, monthly_limit=600_000))
    assert r.status_code == 201
    r = client.post(f"/v1/pools/{pool_id}/join", headers=buyer_h, json={"quantity": 10})
    assert r.status_code == 201 and r.json()["pool"]["achievement_bps"] == 2_000
    assert client.post(f"/v1/pools/{pool_id}/join", headers=buyer_h, json={"quantity": 10.5}).status_code == 422
    assert client.post(f"/v1/pools/{pool_id}/join", headers=buyer_h, json={"quantity": 20}).json()["error"] == "already_joined"
    part_id = client.get("/v1/participations", headers=buyer_h).json()[0]["id"]
    assert client.post(f"/v1/participations/{part_id}/withdraw", headers=buyer_h).json()["pool"]["current_quantity"] == 0
    assert client.get("/v1/audit", headers=buyer_h).status_code == 403
    actions = [row["action"] for row in client.get("/v1/audit", headers=op_h).json()]
    assert {"pool.create", "mandate.sign", "participation.join", "participation.withdraw"} <= set(actions)


def test_H3_org_boundary(client, world):
    a, b, sku = world.buyer("A"), world.buyer("B"), world.sku()
    world.mandate(a, sku)
    part = world.join(a, world.pool(sku), 3)["participation"]
    b_h = login(client, world, b)
    assert client.get("/v1/mandates", headers=b_h).json() == []
    assert client.get("/v1/participations", headers=b_h).json() == []
    assert client.post(f"/v1/participations/{part['id']}/withdraw", headers=b_h).status_code == 404
    assert client.post("/v1/logout", headers=b_h).status_code == 204
    assert client.get("/v1/me", headers=b_h).status_code == 401


@pytest.mark.parametrize(
    "text,code,quantity",
    [
        ("원두 3kg 필요해요", "COFFEE-1KG", 3),
        ("커피 원두 1kg 5봉", "COFFEE-1KG", 5),
        ("강아지 껌 낱개 40개", "DOGGUM-20", 2),
        ("개껌 3봉 주문", "DOGGUM-20", 3),
        ("고양이 사료 4kg", "CATFOOD-2KG", 2),
        ("고양이 사료 6000g", "CATFOOD-2KG", 3),
    ],
)
def test_S1_standardize_maps_text_to_sale_units(rt, world, text, code, quantity):
    for c in ("COFFEE-1KG", "CATFOOD-2KG", "DOGGUM-20"):
        world.sku(c)
    with rt.db.tx() as conn:
        out = catalog.standardize(conn, rt.llm, text)
    assert (out["sku_code"], out["quantity"]) == (code, quantity)
    assert out["basis"]["model"] == "fake" and out["basis"]["base_total"] == quantity * out["basis"]["pack_quantity"]


@pytest.mark.parametrize("text,code", [("강아지 껌 낱개 30개", "unit_mismatch"), ("고양이 사료 3kg", "unit_mismatch"), ("노트북 1대", "standardize_failed")])
def test_S2_standardize_rejects_what_rules_cannot_confirm(rt, world, text, code):
    for c in ("COFFEE-1KG", "CATFOOD-2KG", "DOGGUM-20"):
        world.sku(c)
    with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
        catalog.standardize(conn, rt.llm, text)
    assert exc.value.code == code


@pytest.mark.parametrize(
    "answer",
    [
        {"sku_code": "NO-SUCH", "quantity": 1, "quoted_pack_quantity": 1},
        {"sku_code": "COFFEE-1KG", "quantity": -3, "quoted_pack_quantity": 1000},
        {"sku_code": "COFFEE-1KG", "quantity": 2.5, "quoted_pack_quantity": 1000},
        {"sku_code": "COFFEE-1KG", "quantity": 1, "quoted_pack_quantity": 12},  # 12g? 판매 단위로 떨어지지 않는다
        LLMError("모델 장애"),
    ],
)
def test_S3_model_answer_is_never_trusted(rt, world, answer):
    world.sku()
    with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
        catalog.standardize(conn, FakeLLM(script=[answer]), "원두 주세요")
    assert exc.value.status == 422


def test_S4_intent_from_text_keeps_the_basis(client, world):
    buyer = world.buyer()
    world.sku("DOGGUM-20")
    h = login(client, world, buyer)
    preview = client.post("/v1/intents/preview", headers=h, json={"text": "강아지 껌 낱개 60개", "max_unit_price": 12_000})
    assert preview.status_code == 200 and preview.json()["quantity"] == 3
    r = client.post("/v1/intents", headers=h, json={"text": "강아지 껌 낱개 60개", "max_unit_price": 12_000, "cycle_days": 30})
    assert r.status_code == 201
    row = r.json()
    assert row["quantity"] == 3 and row["mapping"]["base_total"] == 60 and row["raw_text"] == "강아지 껌 낱개 60개"
    assert len(client.get("/v1/intents", headers=h).json()) == 1
