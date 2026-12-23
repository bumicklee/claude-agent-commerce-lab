"""v2: 에이전트 인터페이스와 승인 대기함. 수용 기준은 specs/v2-에이전트-인터페이스.md."""

import asyncio
import json
from datetime import timedelta

import psycopg
import pytest
from mcp import Client

from helpers import PASSWORD, run_together
from moa import clock, errors
from moa.auth import Actor
from moa.mcp.server import build_server
from moa.services import agent_surface, approvals, pools


def issue(rt, owner, name="구매 에이전트"):
    with rt.db.tx() as conn:
        return approvals.issue_key(conn, owner, name=name)


def agent_actor(rt, key):
    with rt.db.tx() as conn:
        return approvals.actor_for_key(conn, key)


@pytest.fixture(autouse=True)
def _reset_rate():
    approvals.reset_rate_limits()


@pytest.fixture()
def setup(rt, world):
    buyer, sku = world.buyer(), world.sku()
    world.mandate(buyer, sku, max_unit_price=25_000, max_order_amount=300_000, monthly_limit=600_000)
    pool = world.pool(sku)  # 성사됐을 때의 최대 단가 24,500
    key = issue(rt, buyer)["key"]
    return dict(buyer=buyer, sku=sku, pool=pool, key=key, agent=agent_actor(rt, key))


def login(client, world, actor):
    r = client.post("/v1/login", json={"email": world.email_of(actor), "password": PASSWORD})
    return {"Authorization": f"Bearer {r.json()['token']}"}


# ---------- 키 ----------


def test_K1_key_is_shown_once_and_stored_hashed(rt, world):
    buyer = world.buyer()
    out = issue(rt, buyer)
    assert out["key"].startswith("moa_agent_") and out["key_hint"] == out["key"][-4:]
    row = world.row("SELECT * FROM agent_keys")
    assert out["key"] not in json.dumps(row, default=str) and len(row["key_hash"]) == 64
    with rt.db.tx() as conn:
        assert "key" not in approvals.list_keys(conn, buyer)[0]


def test_K2_only_human_owner_issues_keys(rt, world, setup):
    for actor, code in ((setup["agent"], "human_only"), (world.operator(), "owner_only"), (Actor("user", setup["buyer"].id, setup["buyer"].org_id, "BUYER", "MEMBER"), "owner_only")):
        with pytest.raises(errors.MoaError) as exc:
            issue(rt, actor)
        assert exc.value.code == code


def test_K3_revoked_key_stops_working_immediately(rt, world, setup):
    key_id = world.row("SELECT id FROM agent_keys")["id"]
    with rt.db.tx() as conn:
        approvals.revoke_key(conn, setup["buyer"], key_id)
    assert agent_actor(rt, setup["key"]) is None
    assert agent_actor(rt, "moa_agent_does-not-exist") is None
    other = world.buyer("다른 카페")
    with pytest.raises(errors.MoaError), rt.db.tx() as conn:
        approvals.revoke_key(conn, other, key_id)


def test_K4_rate_limit_per_key(rt, setup):
    approvals.reset_rate_limits()
    for _ in range(approvals.RATE_LIMIT_PER_MINUTE):
        assert agent_actor(rt, setup["key"]) is not None
    with pytest.raises(errors.MoaError) as exc:
        agent_actor(rt, setup["key"])
    assert exc.value.status == 429


# ---------- 위임 범위 안과 밖 ----------


def test_J1_within_mandate_agent_joins_by_itself(rt, world, setup):
    with rt.db.tx() as conn:
        out = agent_surface.join(conn, setup["agent"], setup["pool"]["id"], 10)
    assert out["participation"]["status"] == "JOINED" and out["approval"] is None
    assert out["participation"]["ceiling_amount"] == 245_000 and out["pool"]["current_quantity"] == 10
    assert world.row("SELECT joined_via FROM participations")["joined_via"] == "AGENT"


def test_J2_over_mandate_goes_to_pending_and_is_not_counted(rt, world, setup):
    with rt.db.tx() as conn:
        out = agent_surface.join(conn, setup["agent"], setup["pool"]["id"], 13)  # 318,500 > 300,000
    assert out["participation"]["status"] == "PENDING_APPROVAL"
    assert out["decision"] == {"outcome": "NEEDS_APPROVAL", "reasons": ["OVER_ORDER_LIMIT"]}
    assert out["pool"]["current_quantity"] == 0
    assert "에이전트는 승인할 수 없습니다" in out["next_step"]
    request = world.row("SELECT * FROM approval_requests")
    assert request["status"] == "PENDING" and request["terms"]["amount"] == 318_500 and request["requested_by_kind"] == "agent"


def test_J3_agent_cannot_approve_its_own_request(rt, world, setup):
    with rt.db.tx() as conn:
        agent_surface.join(conn, setup["agent"], setup["pool"]["id"], 13)
    request_id = world.row("SELECT id FROM approval_requests")["id"]
    with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
        approvals.decide(conn, setup["agent"], request_id, approve=True)
    assert exc.value.code == "human_only"
    assert world.row("SELECT status FROM approval_requests")["status"] == "PENDING"


def test_J3_database_refuses_approval_without_a_human(rt, world, setup):
    with rt.db.tx() as conn:
        agent_surface.join(conn, setup["agent"], setup["pool"]["id"], 13)
    with pytest.raises(psycopg.errors.CheckViolation), rt.db.tx() as conn:
        conn.execute("UPDATE approval_requests SET status = 'APPROVED'")


def test_J4_owner_approves_and_quantity_is_counted(rt, world, setup):
    with rt.db.tx() as conn:
        agent_surface.join(conn, setup["agent"], setup["pool"]["id"], 13)
    request_id = world.row("SELECT id FROM approval_requests")["id"]
    with rt.db.tx() as conn:
        out = approvals.decide(conn, setup["buyer"], request_id, approve=True, note="이번만 허용")
    assert out["request"]["status"] == "APPROVED" and str(out["request"]["decided_by"]) == setup["buyer"].id
    assert out["participation"]["status"] == "JOINED"
    assert world.row("SELECT current_quantity FROM pools")["current_quantity"] == 13
    with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
        approvals.decide(conn, setup["buyer"], request_id, approve=True)
    assert exc.value.code == "already_decided"


def test_J4_owner_rejects(rt, world, setup):
    with rt.db.tx() as conn:
        agent_surface.join(conn, setup["agent"], setup["pool"]["id"], 13)
        request_id = conn.execute("SELECT id FROM approval_requests").fetchone()["id"]
        approvals.decide(conn, setup["buyer"], request_id, approve=False)
    assert world.row("SELECT status FROM participations")["status"] == "WITHDRAWN"
    assert world.row("SELECT current_quantity FROM pools")["current_quantity"] == 0


def test_J5_other_org_and_member_cannot_decide(rt, world, setup):
    with rt.db.tx() as conn:
        agent_surface.join(conn, setup["agent"], setup["pool"]["id"], 13)
    request_id = world.row("SELECT id FROM approval_requests")["id"]
    other = world.buyer("다른 카페")
    member = Actor("user", setup["buyer"].id, setup["buyer"].org_id, "BUYER", "MEMBER")
    for actor, status in ((other, 404), (member, 403), (world.operator(), 403)):
        with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
            approvals.decide(conn, actor, request_id, approve=True)
        assert exc.value.status == status


def test_J6_approval_is_bound_to_the_terms_seen(rt, world, setup):
    """요청을 만든 뒤에 조건이 바뀌면 승인은 무효다."""
    with rt.db.tx() as conn:
        agent_surface.join(conn, setup["agent"], setup["pool"]["id"], 13)
        conn.execute("UPDATE pools SET list_unit_price = 30000, tiers = '[]' WHERE id = %s", (setup["pool"]["id"],))
    request_id = world.row("SELECT id FROM approval_requests")["id"]
    with rt.db.tx() as conn:
        out = approvals.decide(conn, setup["buyer"], request_id, approve=True)
    assert out["error"] == "terms_changed" and out["request"]["status"] == "EXPIRED"
    assert world.row("SELECT status FROM participations")["status"] == "PENDING_APPROVAL"
    assert world.row("SELECT current_quantity FROM pools")["current_quantity"] == 0


def test_J7_no_answer_means_excluded(rt, world, setup):
    with rt.db.tx() as conn:
        agent_surface.join(conn, setup["agent"], setup["pool"]["id"], 13)
    clock.advance(hours=approvals.APPROVAL_HOURS + 1)
    with rt.db.tx() as conn:
        assert approvals.expire_due(conn) == 1
        assert approvals.expire_due(conn) == 0
    assert world.row("SELECT status FROM approval_requests")["status"] == "EXPIRED"
    assert world.row("SELECT status FROM participations")["status"] == "WITHDRAWN"


def test_J7_late_approval_is_refused(rt, world, setup):
    with rt.db.tx() as conn:
        agent_surface.join(conn, setup["agent"], setup["pool"]["id"], 13)
    request_id = world.row("SELECT id FROM approval_requests")["id"]
    clock.advance(hours=approvals.APPROVAL_HOURS + 1)
    with rt.db.tx() as conn:
        assert approvals.decide(conn, setup["buyer"], request_id, approve=True)["error"] == "expired"
    assert world.row("SELECT current_quantity FROM pools")["current_quantity"] == 0


def test_J8_revoked_mandate_cannot_be_approved_through(rt, world, setup):
    from moa.services import mandates

    with rt.db.tx() as conn:
        agent_surface.join(conn, setup["agent"], setup["pool"]["id"], 13)
        mandates.revoke(conn, setup["buyer"], conn.execute("SELECT id FROM mandates").fetchone()["id"])
    request_id = world.row("SELECT id FROM approval_requests")["id"]
    with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
        approvals.decide(conn, setup["buyer"], request_id, approve=True)
    assert exc.value.code == "mandate_denied"


def test_J9_splitting_the_order_does_not_bypass_the_monthly_limit(rt, world, setup):
    """수량을 쪼개 여러 풀에 넣어도 월 한도(600,000원)는 합계로 따진다."""
    second, third = world.pool(setup["sku"]), world.pool(setup["sku"])
    statuses = []
    for pool in (setup["pool"], second, third):
        with rt.db.tx() as conn:
            statuses.append(agent_surface.join(conn, setup["agent"], pool["id"], 10)["participation"]["status"])  # 245,000씩
    assert statuses == ["JOINED", "JOINED", "PENDING_APPROVAL"]


@pytest.mark.race
def test_R1_double_decide_applies_once(rt, world, setup):
    with rt.db.tx() as conn:
        agent_surface.join(conn, setup["agent"], setup["pool"]["id"], 13)
    request_id = world.row("SELECT id FROM approval_requests")["id"]

    def approve():
        with rt.db.tx() as conn:
            return approvals.decide(conn, setup["buyer"], request_id, approve=True)

    results = run_together([approve for _ in range(4)])
    assert sum(isinstance(r, dict) and not r.get("error") for r in results) == 1
    assert world.row("SELECT current_quantity FROM pools")["current_quantity"] == 13


# ---------- HTTP ----------


def test_H1_agent_http_surface(client, world, setup):
    h = {"Authorization": f"Bearer {setup['key']}"}
    listing = client.get("/agent/v1/pools", headers=h).json()["pools"]
    assert listing[0]["has_mandate"] is True and listing[0]["ceiling_unit_price"] == 24_500
    pool_id = setup["pool"]["id"]
    detail = client.get(f"/agent/v1/pools/{pool_id}", headers=h).json()
    assert detail["product_description"].startswith(agent_surface.OPEN_MARK)
    r = client.post(f"/agent/v1/pools/{pool_id}/join", headers=h, json={"quantity": 13})
    assert r.status_code == 201 and r.json()["participation"]["status"] == "PENDING_APPROVAL"
    assert client.get("/agent/v1/mandates", headers=h).json()["mandates"][0]["max_order_amount"] == 300_000
    assert client.get("/agent/v1/approvals", headers=h).json()["approvals"][0]["status"] == "PENDING"


def test_H2_agent_key_is_refused_on_human_paths(client, world, setup):
    h = {"Authorization": f"Bearer {setup['key']}"}
    client.post(f"/agent/v1/pools/{setup['pool']['id']}/join", headers=h, json={"quantity": 13})
    request_id = str(world.row("SELECT id FROM approval_requests")["id"])
    sku_id = str(setup["sku"]["id"])
    attempts = [
        client.post(f"/v1/approvals/{request_id}/decide", headers=h, json={"approve": True}),
        client.post("/v1/mandates", headers=h, json=dict(sku_id=sku_id, max_unit_price=99_000, max_order_amount=9_000_000, monthly_limit=9_000_000, replace=True)),
        client.post("/v1/agent-keys", headers=h, json={"name": "새 키"}),
        client.post(f"/v1/pools/{setup['pool']['id']}/join", headers=h, json={"quantity": 1}),
        client.get("/v1/agent-keys", headers=h),
    ]
    assert [r.status_code for r in attempts] == [403] * 5
    assert {r.json()["error"] for r in attempts} == {"human_only"}
    assert world.row("SELECT status FROM approval_requests")["status"] == "PENDING"


def test_H3_owner_decides_over_http_and_calls_are_logged(client, world, setup):
    agent_h = {"Authorization": f"Bearer {setup['key']}"}
    client.post(f"/agent/v1/pools/{setup['pool']['id']}/join", headers=agent_h, json={"quantity": 13})
    client.post(f"/agent/v1/pools/{setup['pool']['id']}/join", headers=agent_h, json={"quantity": 1})  # 이미 참여: 실패도 기록된다
    owner_h = login(client, world, setup["buyer"])
    inbox = client.get("/v1/approvals", headers=owner_h).json()
    assert len(inbox) == 1 and inbox[0]["reasons"] == ["OVER_ORDER_LIMIT"]
    r = client.post(f"/v1/approvals/{inbox[0]['id']}/decide", headers=owner_h, json={"approve": True})
    assert r.status_code == 200 and r.json()["participation"]["status"] == "JOINED"
    assert client.post(f"/v1/approvals/{inbox[0]['id']}/decide", headers=owner_h, json={"approve": True}).status_code == 409
    calls = client.get("/v1/agent-calls", headers=owner_h).json()
    assert [(c["tool"], c["outcome"]) for c in calls] == [("join_pool", "already_joined"), ("join_pool", "ok")]
    assert client.get("/agent/v1/pools", headers=owner_h).status_code == 403  # 사람의 세션으로는 에이전트 경로를 못 쓴다


def test_H4_seller_agent_cannot_use_buyer_surface(client, rt, world):
    seller = world.seller()
    key = issue(rt, seller)["key"]
    assert client.get("/agent/v1/pools", headers={"Authorization": f"Bearer {key}"}).status_code == 403


# ---------- MCP ----------


def mcp(rt, key, calls):
    async def go():
        async with Client(build_server(rt, key)) as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
            out = []
            for name, args in calls:
                result = await c.call_tool(name, args)
                out.append(json.loads(result.content[0].text))
            return tools, out

    return asyncio.run(go())


def test_M1_mcp_has_no_approval_tool_and_takes_no_key(rt, setup):
    tools, _ = mcp(rt, setup["key"], [])
    assert set(tools) >= {"search_pools", "get_pool", "join_pool", "withdraw", "my_participations", "my_mandates", "my_approvals"}  # 뒤 버전이 도구를 더할 수 있다
    for name, tool in tools.items():
        assert not any(word in name for word in ("approve", "decide", "mandate_sign"))
        assert "언제:" in tool.description and "돌려주는 것:" in tool.description
        assert not any(p in ("key", "token", "api_key") for p in tool.input_schema.get("properties", {}))
    assert "쓰지 말 것:" in tools["join_pool"].description


def test_M2_mcp_round_trip(rt, world, setup):
    pool_id = str(setup["pool"]["id"])
    _, out = mcp(rt, setup["key"], [("search_pools", {"sku_code": "COFFEE-1KG"}), ("get_pool", {"pool_id": pool_id}), ("my_mandates", {}), ("join_pool", {"pool_id": pool_id, "quantity": 13}), ("my_approvals", {}), ("join_pool", {"pool_id": pool_id, "quantity": 1})])
    search, detail, mandates_, joined, inbox, again = out
    assert search["ok"] and search["pools"][0]["id"] == pool_id
    assert agent_surface.OPEN_MARK in detail["product_description"]
    assert mandates_["mandates"][0]["max_unit_price"] == 25_000
    assert joined["participation"]["status"] == "PENDING_APPROVAL" and joined["decision"]["reasons"] == ["OVER_ORDER_LIMIT"]
    assert inbox["approvals"][0]["status"] == "PENDING"
    assert again == {"ok": False, "error": "already_joined", "message": again["message"]}
    logged = world.rows("SELECT interface, tool, outcome FROM agent_calls ORDER BY id")
    assert logged[-1] == {"interface": "MCP", "tool": "join_pool", "outcome": "already_joined"} and len(logged) == 6


def test_M3_mcp_with_revoked_key_fails_closed(rt, world, setup):
    with rt.db.tx() as conn:
        approvals.revoke_key(conn, setup["buyer"], conn.execute("SELECT id FROM agent_keys").fetchone()["id"])
    _, out = mcp(rt, setup["key"], [("search_pools", {}), ("join_pool", {"pool_id": str(setup["pool"]["id"]), "quantity": 1})])
    assert [o["ok"] for o in out] == [False, False] and out[0]["error"] == "unauthorized"
    assert world.row("SELECT count(*) AS n FROM participations")["n"] == 0
