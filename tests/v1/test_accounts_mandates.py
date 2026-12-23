"""v1: 계정, 조직 경계, 위임장. 수용 기준은 specs/v1-코어-거래.md."""

from datetime import timedelta

import psycopg
import pytest

from helpers import PASSWORD
from moa import clock, errors
from moa.auth import Actor
from moa.services import accounts, audit, mandates


def test_A1_register_and_login(rt, world):
    buyer = world.buyer()
    with rt.db.tx() as conn:
        session = accounts.login(conn, email=world.email_of(buyer), password=PASSWORD)
        actor = accounts.actor_for_session(conn, session["token"])
    assert actor.org_kind == "BUYER" and actor.role == "OWNER" and actor.id == buyer.id


def test_A1_token_is_stored_hashed(rt, world):
    buyer = world.buyer()
    with rt.db.tx() as conn:
        token = accounts.login(conn, email=world.email_of(buyer), password=PASSWORD)["token"]
        stored = conn.execute("SELECT token_hash FROM sessions").fetchone()["token_hash"]
        password_hash = conn.execute("SELECT password_hash FROM users").fetchone()["password_hash"]
    assert token not in stored and len(stored) == 64
    assert PASSWORD not in password_hash and password_hash.startswith("scrypt$")


@pytest.mark.parametrize("email,password", [("user1@example.com", "wrong-password-123"), ("nobody@example.com", PASSWORD)])
def test_A2_login_failure_gives_same_answer(rt, world, email, password):
    world.buyer()
    with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
        accounts.login(conn, email=email, password=password)
    assert exc.value.status == 401 and exc.value.message == "이메일 또는 비밀번호가 맞지 않습니다."


def test_A2_expired_session_is_rejected(rt, world):
    buyer = world.buyer()
    with rt.db.tx() as conn:
        token = accounts.login(conn, email=world.email_of(buyer), password=PASSWORD)["token"]
    clock.advance(hours=13)
    with rt.db.tx() as conn:
        assert accounts.actor_for_session(conn, token) is None


@pytest.mark.parametrize("kw", [dict(email="not-an-email"), dict(password="short"), dict(org_name="  "), dict(kind="ADMIN")])
def test_A3_register_validation(rt, kw):
    args = dict(kind="BUYER", org_name="카페 모아", email="a@example.com", password=PASSWORD)
    args.update(kw)
    with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
        accounts.register(conn, **args)
    assert exc.value.status == 422


def test_A3_duplicate_email(rt, world):
    world.buyer()
    with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
        accounts.register(conn, kind="SELLER", org_name="다른 회사", email="USER1@example.com", password=PASSWORD)
    assert exc.value.code == "email_taken"


def test_A4_operator_cannot_be_created_through_api(client):
    r = client.post("/v1/signup", json=dict(kind="PLATFORM", org_name="x", email="op@example.com", password=PASSWORD))
    assert r.status_code == 403 and r.json()["error"] == "operator_signup_closed"


def test_W1_sign_mandate_stores_terms_hash(rt, world):
    buyer, sku = world.buyer(), world.sku()
    m = world.mandate(buyer, sku)
    assert len(m["terms_hash"]) == 64 and str(m["signed_by"]) == buyer.id
    with rt.db.tx() as conn:
        assert mandates.verify_terms_hash(conn, m["id"])
        log = audit.search(conn, target_kind="mandate", target_id=str(m["id"]))
    assert log[0]["action"] == "mandate.sign" and log[0]["detail"]["terms_hash"] == m["terms_hash"]


def test_W1_tampering_with_limits_breaks_the_hash(rt, world):
    m = world.mandate(world.buyer(), world.sku())
    with rt.db.tx() as conn:
        conn.execute("UPDATE mandates SET monthly_limit = monthly_limit * 10 WHERE id = %s", (m["id"],))
        assert not mandates.verify_terms_hash(conn, m["id"])


def test_W2_only_a_human_owner_can_sign(rt, world):
    buyer, sku = world.buyer(), world.sku()
    agent = Actor("agent", "agent-1", buyer.org_id, "BUYER")
    member = Actor("user", buyer.id, buyer.org_id, "BUYER", "MEMBER")
    seller = world.seller()
    for actor, code in ((agent, "human_only"), (member, "owner_only"), (seller, "wrong_role")):
        with pytest.raises(errors.MoaError) as exc:
            world.mandate(actor, sku)
        assert exc.value.code == code and exc.value.status == 403


def test_W3_one_active_mandate_per_sku_and_replace(rt, world):
    buyer, sku = world.buyer(), world.sku()
    first = world.mandate(buyer, sku)
    with pytest.raises(errors.MoaError) as exc:
        world.mandate(buyer, sku)
    assert exc.value.code == "mandate_exists"
    second = world.mandate(buyer, sku, max_unit_price=25_000, replace=True)
    assert second["terms_hash"] != first["terms_hash"]
    statuses = {str(r["id"]): r["status"] for r in world.rows("SELECT id, status FROM mandates")}
    assert statuses == {str(first["id"]): "REVOKED", str(second["id"]): "ACTIVE"}


def test_W3_database_refuses_second_active_mandate(rt, world):
    buyer, sku = world.buyer(), world.sku()
    m = world.mandate(buyer, sku)
    with pytest.raises(psycopg.errors.UniqueViolation), rt.db.tx() as conn:
        conn.execute(
            "INSERT INTO mandates (buyer_org_id, sku_id, max_unit_price, max_order_amount, monthly_limit, terms_hash, signed_by, signed_at) "
            "SELECT buyer_org_id, sku_id, 1, 1, 1, terms_hash, signed_by, signed_at FROM mandates WHERE id = %s",
            (m["id"],),
        )


@pytest.mark.parametrize("over", [dict(max_unit_price=0), dict(max_order_amount=10), dict(monthly_limit=100), dict(max_lead_time_days=0)])
def test_W4_invalid_terms_are_rejected(world, over):
    with pytest.raises(errors.MoaError) as exc:
        world.mandate(world.buyer(), world.sku(), **over)
    assert exc.value.status == 422


def test_W4_expiry_in_the_past_is_rejected(world):
    with pytest.raises(errors.MoaError):
        world.mandate(world.buyer(), world.sku(), expires_at=clock.now() - timedelta(seconds=1))


def test_W5_revoke_and_other_org_cannot_see(rt, world):
    a, b, sku = world.buyer("카페 A"), world.buyer("카페 B"), world.sku()
    m = world.mandate(a, sku)
    with pytest.raises(errors.MoaError) as exc, rt.db.tx() as conn:
        mandates.revoke(conn, b, m["id"])
    assert exc.value.status == 404
    with rt.db.tx() as conn:
        assert mandates.list_for_org(conn, b) == []
        assert mandates.revoke(conn, a, m["id"])["status"] == "REVOKED"


def test_L1_audit_log_is_append_only(rt, world):
    world.mandate(world.buyer(), world.sku())
    for sql in ("UPDATE audit_log SET action = 'x'", "DELETE FROM audit_log"):
        with pytest.raises(psycopg.errors.RestrictViolation), rt.db.tx() as conn:
            conn.execute(sql)
    assert world.row("SELECT count(*) AS n FROM audit_log")["n"] >= 3
