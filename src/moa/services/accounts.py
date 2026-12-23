"""계정과 조직. 가입, 로그인, 세션."""

from __future__ import annotations

import re
import secrets
from datetime import timedelta
from typing import Any

from moa import auth, clock, errors
from moa.auth import Actor
from moa.db.core import Conn, is_unique_violation, one
from moa.services import audit

EMAIL = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$")
SESSION_HOURS = 12


def register(conn: Conn, *, kind: str, org_name: str, email: str, password: str, display_name: str = "", biz_no: str | None = None, region: str = "KR-11") -> dict[str, Any]:
    """조직과 그 조직의 첫 사용자(OWNER)를 만든다."""
    if kind not in ("BUYER", "SELLER", "PLATFORM"):
        raise errors.invalid("조직 종류는 BUYER, SELLER, PLATFORM 가운데 하나여야 합니다.")
    email = email.strip().lower()
    if not EMAIL.match(email):
        raise errors.invalid("이메일 주소의 모양이 맞지 않습니다.")
    if not org_name.strip():
        raise errors.invalid("조직 이름이 비어 있습니다.")
    password_hash = auth.hash_password(password)
    if one(conn, "SELECT 1 FROM users WHERE email = %s", (email,)):
        raise errors.conflict("email_taken", "이미 가입한 이메일입니다.")
    now = clock.now()
    org = one(conn, "INSERT INTO organizations (kind, name, biz_no, region, created_at) VALUES (%s, %s, %s, %s, %s) RETURNING *", (kind, org_name.strip(), biz_no, region, now))
    try:
        with conn.transaction():
            user = one(conn, "INSERT INTO users (org_id, email, password_hash, role, display_name, created_at) VALUES (%s, %s, %s, 'OWNER', %s, %s) RETURNING id, org_id, email, role, display_name", (org["id"], email, password_hash, display_name, now))
    except Exception as exc:
        if is_unique_violation(exc):
            raise errors.conflict("email_taken", "이미 가입한 이메일입니다.") from None
        raise
    actor = Actor("user", str(user["id"]), str(org["id"]), kind, "OWNER", display_name)
    audit.record(conn, actor, "account.register", "organization", org["id"], {"kind": kind})
    return {"org": org, "user": user}


def login(conn: Conn, *, email: str, password: str) -> dict[str, Any]:
    row = one(conn, "SELECT id, password_hash FROM users WHERE email = %s", (email.strip().lower(),))
    # 없는 계정과 비밀번호가 다른 계정을 같은 문장으로 답한다.
    if row is None or not auth.verify_password(password, row["password_hash"]):
        raise errors.unauthorized("이메일 또는 비밀번호가 맞지 않습니다.")
    token = auth.new_token("moa_sess")
    now = clock.now()
    csrf = secrets.token_urlsafe(24)
    conn.execute("INSERT INTO sessions (token_hash, user_id, csrf_token, created_at, expires_at) VALUES (%s, %s, %s, %s, %s)", (auth.hash_token(token), row["id"], csrf, now, now + timedelta(hours=SESSION_HOURS)))
    return {"token": token, "csrf_token": csrf, "expires_in_hours": SESSION_HOURS}


def logout(conn: Conn, token: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash = %s", (auth.hash_token(token),))


def actor_for_session(conn: Conn, token: str) -> Actor | None:
    row = one(
        conn,
        "SELECT u.id, u.org_id, u.role, u.display_name, o.kind FROM sessions s "
        "JOIN users u ON u.id = s.user_id JOIN organizations o ON o.id = u.org_id "
        "WHERE s.token_hash = %s AND s.expires_at > %s",
        (auth.hash_token(token), clock.now()),
    )
    if row is None:
        return None
    return Actor("user", str(row["id"]), str(row["org_id"]), row["kind"], row["role"], row["display_name"])


def actor_for_user(conn: Conn, user_id: str) -> Actor:
    row = one(conn, "SELECT u.id, u.org_id, u.role, u.display_name, o.kind FROM users u JOIN organizations o ON o.id = u.org_id WHERE u.id = %s", (user_id,))
    if row is None:
        raise errors.not_found("사용자")
    return Actor("user", str(row["id"]), str(row["org_id"]), row["kind"], row["role"], row["display_name"])
