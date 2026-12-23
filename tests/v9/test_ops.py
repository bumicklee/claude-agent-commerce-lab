"""v9 수용 기준(specs/v9-operations.md의 X1~X11)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta

import pytest

from helpers import PASSWORD, TIERS, World, locked_pool, login, paid_pool, run_together, shipped_pool
from moa import clock, config, opscheck
from moa.services import approvals, notify, pools, refunds, safety, scheduler, settlement

JOB_NAMES = ["approvals.expire", "pools.deadline", "payments.deadline", "settlement.release", "reorder", "reconcile", "notify", "cleanup"]


def notes(world: World, **where) -> list[dict]:
    clause = " AND ".join(f"{k} = %s" for k in where) or "true"
    return world.rows(f"SELECT * FROM notifications WHERE {clause} ORDER BY id", tuple(where.values()))


def pump(world: World) -> dict:
    with world.db.tx() as conn:
        return notify.pump(conn)


# ---------- X1 ~ X3 ----------


def test_X1_tick_runs_every_job(world, rt):
    out = scheduler.tick(rt)
    assert [j["job"] for j in out["jobs"]] == JOB_NAMES and all(j["ok"] for j in out["jobs"]) and not out["skipped"]
    rows = world.rows("SELECT job, ok, tick_id FROM job_runs ORDER BY id")
    assert [r["job"] for r in rows] == JOB_NAMES and {r["tick_id"] for r in rows} == {out["tick_id"]}
    # 대사는 하루 1번. 바로 다시 돌리면 건너뛴다
    again = {j["job"]: j["summary"] for j in scheduler.tick(rt)["jobs"]}
    assert again["reconcile"]["skipped"] is True
    assert world.row("SELECT count(*)::int AS n FROM recon_runs")["n"] == 1


def test_X2_one_failing_job_does_not_stop_the_rest(world, rt, monkeypatch):
    world.operator()

    def boom(_rt):
        raise RuntimeError("moa_sess_THIS-IS-A-FAKE-TOKEN-0123456789 가 섞인 오류")

    monkeypatch.setattr(scheduler, "JOBS", [(n, boom if n == "settlement.release" else fn) for n, fn in scheduler.JOBS])
    out = scheduler.tick(rt)
    by_name = {j["job"]: j for j in out["jobs"]}
    assert by_name["settlement.release"]["ok"] is False and all(j["ok"] for n, j in by_name.items() if n != "settlement.release")
    assert len(out["jobs"]) == len(JOB_NAMES)
    failed = world.row("SELECT * FROM job_runs WHERE NOT ok")
    assert failed["job"] == "settlement.release" and failed["error"].startswith("RuntimeError") and "moa_sess_" not in failed["error"]
    alarm = notes(world, kind="job.failed")
    assert len(alarm) == 1 and alarm[0]["audience"] == "OPERATOR" and alarm[0]["severity"] == "URGENT"
    assert "moa_sess_" not in alarm[0]["body"]  # 알림과 메일에는 오류의 종류만 나간다
    mail = world.rows("SELECT * FROM outbox_mail WHERE kind = 'NOTICE:job.failed'")
    assert len(mail) == 1 and "moa_sess_" not in mail[0]["body"]


def test_X3_concurrent_ticks_run_once(world, rt):
    results = run_together([lambda: scheduler.tick(rt) for _ in range(4)])
    assert not [r for r in results if isinstance(r, Exception)], results
    ran = [r for r in results if not r["skipped"]]
    assert len(ran) >= 1
    # 겹친 tick은 건너뛰었다. 돈 것은 차례로 돌았으므로 작업 기록이 tick마다 온전하다
    counts = world.rows("SELECT tick_id, count(*)::int AS n FROM job_runs GROUP BY tick_id")
    assert len(counts) == len(ran) and all(c["n"] == len(JOB_NAMES) for c in counts)
    assert len(ran) < 4 or len({r["tick_id"] for r in ran}) == 4


def test_X3_second_tick_is_skipped_while_first_holds_the_lock(world, rt):
    with world.db.tx() as conn:
        assert conn.execute("SELECT pg_try_advisory_xact_lock(%s) AS got", (scheduler.LOCK_KEY,)).fetchone()["got"]
        out = scheduler.tick(rt)
    assert out["skipped"] is True and out["jobs"] == []
    assert world.row("SELECT count(*)::int AS n FROM job_runs")["n"] == 0


# ---------- X4, X5 ----------


def test_X4_deadline_handling(world, rt):
    world.operator()
    sku, cat, gum = world.sku(), world.sku("CATFOOD-2KG"), world.sku("DOGGUM-20")
    empty, short, full = world.pool(sku), world.pool(cat), world.pool(gum, list_unit_price=12_000, tiers=[{"min_quantity": 50, "unit_price": 11_000}], target_quantity=50)
    later = world.pool(sku, region="KR-26", deadline_at=clock.now() + timedelta(days=30))
    buyer = world.buyer()
    world.mandate(buyer, cat)
    world.mandate(buyer, gum, max_unit_price=12_000)
    world.join(buyer, short, 10)
    world.join(buyer, full, 60)
    clock.advance(days=4)
    out = {j["job"]: j["summary"] for j in scheduler.tick(rt)["jobs"]}["pools.deadline"]
    assert out == {"due": 3, "cancelled": 1, "notified": 2}
    status = lambda p: world.row("SELECT status FROM pools WHERE id = %s", (p["id"],))["status"]  # noqa: E731
    assert (status(empty), status(short), status(full), status(later)) == ("CANCELLED", "OPEN", "OPEN", "OPEN")
    titles = {n["target_id"]: n["title"] for n in notes(world, kind="pool.deadline")}
    assert "못 미쳤습니다" in titles[str(short["id"])] and "채웠습니다" in titles[str(full["id"])]
    scheduler.tick(rt)  # 다시 돌려도 같은 알림이 또 생기지 않는다
    assert len(notes(world, kind="pool.deadline")) == 2
    with world.db.tx() as conn:  # 연장하면 새 마감에 대해 다시 알린다
        pools.extend(conn, world.operator(), short["id"], clock.now() + timedelta(days=1))
    clock.advance(days=2)
    scheduler.tick(rt)
    assert len(notes(world, kind="pool.deadline", target_id=str(short["id"]))) == 2


def test_X5_unpaid_participations_are_excluded(world, rt):
    from moa.services import payments

    w = locked_pool(world, (50, 30, 20))
    paid, unknown, late = w["parts"]
    gateway = rt.extras["gateway"]
    done = payments.prepare_checkout(rt, w["buyers"][0], paid["id"])
    gateway.browser_pay(payment_id=done["payment_id"], total_amount=done["amount"], order_name=done["order_name"])
    payments.confirm(rt, done["payment_id"])
    waiting = payments.prepare_checkout(rt, w["buyers"][1], unknown["id"])
    with world.db.tx() as conn:
        conn.execute("UPDATE payments SET status = 'UNKNOWN' WHERE payment_id = %s", (waiting["payment_id"],))
    clock.advance(hours=47)
    assert scheduler._payment_deadline(rt)["excluded"] == 0
    clock.advance(hours=2)
    assert scheduler._payment_deadline(rt) == {"late": 1, "excluded": 1, "pools": 1}
    status = lambda p: world.row("SELECT status FROM participations WHERE id = %s", (p["id"],))["status"]  # noqa: E731
    assert (status(paid), status(unknown), status(late)) == ("PAID", "CONFIRMED", "EXCLUDED")  # 결과를 모르는 결제는 건드리지 않는다
    assert world.row("SELECT current_quantity FROM pools WHERE id = %s", (w["pool"]["id"],))["current_quantity"] == 80
    assert world.row("SELECT detail FROM audit_log WHERE action = 'participation.exclude' AND target_id = %s", (str(late["id"]),))["detail"]["reason"] == "UNPAID_48H"
    pump(world)
    told = notes(world, kind="participation.exclude", org_id=w["buyers"][2].org_id)
    assert len(told) == 1 and "기한 안에 결제하지 않았습니다" in told[0]["body"]
    assert scheduler._payment_deadline(rt)["excluded"] == 0


# ---------- X6, X7 ----------


def test_X6_notifications_from_events(world, rt):
    w = shipped_pool(world)
    buyer, other, seller, operator = w["buyers"][0], w["buyers"][1], w["seller"], world.operator()
    with world.db.tx() as conn:
        dispute = refunds.open_dispute(conn, buyer, w["parts"][0]["id"], reason="상자가 젖어서 왔습니다")
    refunds.resolve_dispute(rt, operator, dispute["id"], outcome="REFUND_AMOUNT", amount=10_000, note="일부 환불로 합의")
    with world.db.tx() as conn:
        settlement.confirm_receipt(conn, other, w["parts"][1]["id"])
        settlement.approve_payout(conn, operator, w["pool"]["id"])
        safety.turn_on(conn, operator, "훈련")
    first = pump(world)
    assert first["made"] > 0
    kinds = lambda **where: sorted(n["kind"] for n in notes(world, **where))  # noqa: E731
    mine = kinds(org_id=buyer.org_id)
    for kind in ("pool.lock", "payment.paid", "order.shipped", "refund.succeeded", "dispute.resolve"):
        assert mine.count(kind) == 1, (kind, mine)
    theirs = kinds(org_id=seller.org_id)
    for kind in ("pool.lock", "order.placed", "dispute.open", "settlement.approve"):
        assert theirs.count(kind) == 1, (kind, theirs)
    ops = kinds(audience="OPERATOR")
    assert ops.count("dispute.open") == 1 and ops.count("kill_switch.on") == 1
    # 다른 구매자의 알림에 내 분쟁이 없다
    assert "dispute.resolve" not in kinds(org_id=other.org_id)
    # 다시 읽어도 늘지 않는다
    before = world.row("SELECT count(*)::int AS n FROM notifications")["n"]
    assert pump(world) == {"read": 0, "made": 0}
    with world.db.tx() as conn:
        conn.execute("UPDATE job_state SET value = 0 WHERE name = %s", (notify.CURSOR,))  # 읽은 곳을 잃어버려도
    assert pump(world)["made"] == 0 and world.row("SELECT count(*)::int AS n FROM notifications")["n"] == before
    # 사람에게는 메일도 간다(발송함에만 쌓인다)
    mail = world.rows("SELECT kind FROM outbox_mail WHERE to_email = %s", (world.email_of(buyer),))
    assert "NOTICE:refund.succeeded" in [m["kind"] for m in mail]
    assert world.rows("SELECT 1 FROM outbox_mail WHERE to_email = %s AND kind = 'NOTICE:kill_switch.on'", (world.email_of(operator),))


def test_X6_approval_request(world, rt):
    sku = world.sku()
    pool = world.pool(sku)
    buyer = world.buyer()
    world.mandate(buyer, sku, auto_approve=False)
    with world.db.tx() as conn:
        key = approvals.issue_key(conn, buyer, name="구매 에이전트")["key"]
        agent = approvals.actor_for_key(conn, key)
        out = approvals.join_or_ask(conn, agent, pool["id"], 10)
    assert out["participation"]["status"] == "PENDING_APPROVAL"
    pump(world)
    ask = notes(world, kind="approval.request")
    assert len(ask) == 1 and str(ask[0]["org_id"]) == buyer.org_id and ask[0]["severity"] == "ACTION" and ask[0]["link"] == "/app/approvals"


def test_X7_agent_reads_notifications(world, rt, client):
    from mcp import Client

    from moa.mcp.server import build_server
    from moa.services.agent_surface import CLOSE_MARK, OPEN_MARK

    w = paid_pool(world)
    buyer, stranger = w["buyers"][0], world.buyer("남의 회사")
    with world.db.tx() as conn:
        key = approvals.issue_key(conn, buyer, name="구매 에이전트")["key"]
        other_key = approvals.issue_key(conn, stranger, name="다른 에이전트")["key"]
    pump(world)
    mine = client.get("/agent/v1/notifications", headers={"Authorization": f"Bearer {key}"})
    assert mine.status_code == 200, mine.text
    items = mine.json()["notifications"]
    assert {"pool.lock", "payment.paid"} <= {n["kind"] for n in items}
    assert all(n["text"].startswith(OPEN_MARK) and n["text"].endswith(CLOSE_MARK) for n in items)
    assert all("link" not in n for n in items)
    assert client.get("/agent/v1/notifications", headers={"Authorization": f"Bearer {other_key}"}).json()["notifications"] == []
    # 에이전트는 사람의 알림함 경로를 쓰지 못하고, 읽음 표시도 못 한다
    assert client.get("/v1/notifications", headers={"Authorization": f"Bearer {key}"}).status_code == 403
    assert client.post("/v1/notifications/read", headers={"Authorization": f"Bearer {key}"}).status_code == 403
    # 사람은 자기 조직의 알림만 본다
    human = client.get("/v1/notifications", headers=login(client, world, buyer)).json()
    assert human["unread"] == len(human["items"]) > 0
    assert client.get("/v1/notifications", headers=login(client, world, stranger)).json() == {"items": [], "unread": 0}
    assert client.post("/v1/notifications/read", headers=login(client, world, buyer)).json()["read"] == human["unread"]
    assert client.get("/v1/notifications", headers=login(client, world, buyer)).json()["unread"] == 0

    async def scenario():
        async with Client(build_server(world.rt, key)) as session:
            names = [t.name for t in (await session.list_tools()).tools]
            result = await session.call_tool("my_notifications", {"limit": 5})
            return names, result.content[0].text

    names, text = asyncio.run(scenario())
    assert "my_notifications" in names and '"kind": "payment.paid"' in text and "바깥에서 온 글 시작" in text
    assert world.row("SELECT count(*)::int AS n FROM agent_calls WHERE tool = 'my_notifications'")["n"] >= 2


# ---------- X8 ----------


def test_X8_structured_log_and_redaction(world, rt, client, caplog):
    from moa.api import v9_ops

    buyer = world.buyer()
    headers = login(client, world, buyer)
    token = headers["Authorization"].split()[1]
    with caplog.at_level(logging.INFO, logger="moa.access"):
        first = client.get("/v1/participations", headers=headers)
        client.get(f"/reset/{'moa_mail_' + 'x' * 40}?next=/app", headers={"X-Request-Id": "trace-1234-abcd"})
        client.get("/v1/participations", headers={**headers, "X-Request-Id": "bad id\nwith newline"})
    lines = [json.loads(r.getMessage()) for r in caplog.records if r.name == "moa.access"]
    assert len(lines) == 3 and all(set(line) >= {"at", "request_id", "method", "path", "status", "ms"} for line in lines)
    assert lines[0]["path"] == "/v1/participations" and lines[0]["status"] == 200 and lines[0]["actor_kind"] == "user" and lines[0]["org_id"] == buyer.org_id
    assert first.headers["x-request-id"] == lines[0]["request_id"]
    assert lines[1]["request_id"] == "trace-1234-abcd" and lines[1]["path"] == "/reset/[가림]"
    assert lines[2]["request_id"] != "bad id\nwith newline"
    assert token not in caplog.text and "moa_mail_" not in caplog.text and "next=" not in caplog.text
    # 어떤 코드가 실수로 넣어도 가려진다
    sample = f"Authorization: Bearer {token} key=moa_agent_{'k' * 30} whsec_{'A' * 20} FAKE-billing-key-0123456789ab PortOne FAKE-api-secret-0000"
    cleaned = v9_ops.redact(sample)
    for piece in (token, "moa_agent_k", "whsec_A", "billing-key-0123", "FAKE-api-secret"):
        assert piece not in cleaned, piece
    with caplog.at_level(logging.INFO, logger="moa"):
        logging.getLogger("moa.payments").info("결제 실패 %s", f"whsec_{'B' * 24}")
    assert "whsec_B" not in caplog.text and "[가림]" in caplog.text


# ---------- X9, X10 ----------


def test_X9_metrics(world, rt, client):
    w = paid_pool(world)
    cancelled = world.pool(world.sku("CATFOOD-2KG"))
    with world.db.tx() as conn:
        pools.cancel(conn, world.operator(), cancelled["id"], "훈련")
    scheduler.tick(rt)
    operator = login(client, world, world.operator())
    m = client.get("/v1/ops/metrics", headers=operator).json()
    assert m["pools"] == {"open": 0, "negotiating": 0, "locked": 1, "finished": 2, "past_deadline": 0, "success_bps": 5000}
    assert m["payments"]["attempted"] == 2 and m["payments"]["paid"] == 2 and m["payments"]["completion_bps"] == 10_000 and m["payments"]["unknown"] == 0
    assert m["payments"]["captured"] == sum(world.row("SELECT amount FROM payments WHERE payment_id = %s", (p,))["amount"] for p in w["payment_ids"])
    assert m["ledger"]["balanced"] is True and m["kill_switch"] is False
    assert m["disputes"]["open"] == 0 and m["recon"]["open_anomalies"] == 0 and m["review"]["open"] == 0
    assert m["jobs"]["last_tick_at"] and m["jobs"]["failed_recent"] == 0
    jobs = client.get("/v1/ops/jobs", headers=operator).json()
    assert [j["job"] for j in jobs] == JOB_NAMES
    # 운영자만 본다
    buyer = login(client, world, w["buyers"][0])
    for method, path in (("GET", "/v1/ops/metrics"), ("GET", "/v1/ops/jobs"), ("POST", "/v1/ops/tick")):
        assert client.request(method, path, headers=buyer).status_code == 403, path
        assert client.request(method, path).status_code == 401, path
    assert client.post("/v1/ops/tick", headers=operator).json()["skipped"] is False


def test_X9_metrics_with_nothing_yet(world, rt, client):
    m = client.get("/v1/ops/metrics", headers=login(client, world, world.operator())).json()
    assert m["pools"]["success_bps"] is None and m["payments"]["completion_bps"] is None and m["jobs"]["last_tick_at"] is None


def test_X10_readyz(world, rt, client):
    ready = client.get("/readyz")
    assert ready.status_code == 200 and ready.json()["status"] == "ready" and ready.json()["kill_switch"] is False
    assert ready.json()["schema"]["current"] in ready.json()["schema"]["expected"]
    with world.db.tx() as conn:
        safety.turn_on(conn, world.operator(), "훈련")
    assert client.get("/readyz").json()["kill_switch"] is True
    current = ready.json()["schema"]["current"]
    try:
        with world.db.tx() as conn:
            conn.execute("UPDATE moa_schema_version SET version_num = '0001'")
        behind = client.get("/readyz")
        assert behind.status_code == 503 and behind.json()["status"] == "not_ready"
    finally:
        with world.db.tx() as conn:
            conn.execute("UPDATE moa_schema_version SET version_num = %s", (current,))
    assert client.get("/healthz").status_code == 200


# ---------- X11 ----------

GOOD = {
    "MOA_ENV": "production", "MOA_DATA_KEY": "k" * 40, "MOA_DATABASE_URL": "postgresql://moa:pw@db.internal:5432/moa", "PAYMENT_PROVIDER": "portone",
    "PORTONE_API_SECRET": "s" * 40, "PORTONE_STORE_ID": "store-00000000", "PORTONE_CHANNEL_KEY": "channel-key-00000000", "PORTONE_WEBHOOK_SECRET": "whsec_" + "w" * 30,
    "MOA_BASE_URL": "https://moa.example.com",
}


def _settings(monkeypatch, env: dict[str, str]) -> config.Settings:
    for name in list(GOOD) + ["MOA_FAKE_WEBHOOK_SECRET", "PORTONE_API_BASE"]:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return config.load()


def test_X11_production_config_is_validated(monkeypatch):
    assert opscheck.problems(_settings(monkeypatch, GOOD), GOOD) == []
    cases = {
        "PAYMENT_PROVIDER": {**GOOD, "PAYMENT_PROVIDER": "fake"},
        "PORTONE_API_SECRET": {**GOOD, "PORTONE_API_SECRET": "FAKE-api-secret"},
        "PORTONE_WEBHOOK_SECRET": {k: v for k, v in GOOD.items() if k != "PORTONE_WEBHOOK_SECRET"},
        "MOA_DATA_KEY": {**GOOD, "MOA_DATA_KEY": "short-key"},
        "MOA_DATABASE_URL": {**GOOD, "MOA_DATABASE_URL": config.DEFAULT_DATABASE_URL},
        "MOA_BASE_URL": {**GOOD, "MOA_BASE_URL": "http://moa.example.com"},
        "PORTONE_API_BASE": {**GOOD, "PORTONE_API_BASE": "http://127.0.0.1:9"},
        "MOA_FAKE_WEBHOOK_SECRET": {**GOOD, "MOA_FAKE_WEBHOOK_SECRET": "whsec_anything"},
    }
    for name, env in cases.items():
        found = opscheck.problems(_settings(monkeypatch, env), env)
        assert len(found) == 1 and found[0].startswith(name + ":"), (name, found)
        with pytest.raises(RuntimeError) as caught:
            opscheck.require(_settings(monkeypatch, env), env)
        for value in env.values():  # 값은 찍지 않는다
            assert len(value) < 12 or value not in str(caught.value), name
    # 운영 환경이 아니면 검사하지 않는다
    dev = {"MOA_ENV": "development"}
    assert opscheck.problems(_settings(monkeypatch, dev), dev) == []


def test_X11_app_and_tick_refuse_to_start(monkeypatch, db):
    from moa.agents.llm import FakeLLM
    from moa.api.app import create_app
    from moa.cli import main
    from moa.runtime import Runtime

    bad = {**GOOD, "PAYMENT_PROVIDER": "fake"}
    settings = _settings(monkeypatch, bad)
    with pytest.raises(RuntimeError, match="PAYMENT_PROVIDER"):
        create_app(Runtime(settings=settings, db=db, llm=FakeLLM()))
    assert main(["tick"]) == 2
