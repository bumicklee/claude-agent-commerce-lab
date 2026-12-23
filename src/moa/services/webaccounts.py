"""v8: 화면에 필요한 계정 기능. 이메일 확인, 비밀번호 재설정, 로그인 시도 제한, 발송함, 문의.

가입과 로그인 자체는 v1의 accounts를 그대로 쓴다. 여기서는 그 앞뒤에 붙는 것만 다룬다.
메일은 실제로 보내지 않는다. outbox_mail에 쌓는다.
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import timedelta
from typing import Any

from moa import auth, clock, errors, hooks
from moa.auth import Actor, require_operator
from moa.db.core import Conn, all_, one
from moa.services import accounts, audit

VERIFY_HOURS = 24
RESET_MINUTES = 30
MAX_FAILS = 5
LOCK_MINUTES = 15
SURFACES = ("WEB", "ADMIN")
TOPICS = ("이용 문의", "결제와 환불", "공급자 입점", "기타")


# ---------- 발송함 ----------


def send_mail(conn: Conn, to_email: str, kind: str, subject: str, body: str) -> int:
    row = one(conn, "INSERT INTO outbox_mail (to_email, kind, subject, body, created_at) VALUES (%s, %s, %s, %s, %s) RETURNING id", (to_email, kind, subject, body, clock.now()))
    return row["id"]


def outbox(conn: Conn, actor: Actor, *, to_email: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    require_operator(actor)
    return all_(conn, "SELECT * FROM outbox_mail WHERE (%s::text IS NULL OR to_email = %s) ORDER BY id DESC LIMIT %s", (to_email, to_email, max(1, min(limit, 500))))


# ---------- 이메일 확인과 비밀번호 재설정 ----------


def _issue(conn: Conn, user_id: object, purpose: str, lifetime: timedelta) -> str:
    token = auth.new_token("moa_mail")
    now = clock.now()
    conn.execute("UPDATE email_tokens SET used_at = %s WHERE user_id = %s AND purpose = %s AND used_at IS NULL", (now, user_id, purpose))
    conn.execute("INSERT INTO email_tokens (token_hash, user_id, purpose, created_at, expires_at) VALUES (%s, %s, %s, %s, %s)", (auth.hash_token(token), user_id, purpose, now, now + lifetime))
    return token


def _consume(conn: Conn, token: str, purpose: str) -> dict[str, Any] | None:
    """토큰을 1번만 쓴다. 맞으면 사용자 행을 돌려준다."""
    return one(
        conn,
        "UPDATE email_tokens t SET used_at = %s FROM users u WHERE t.token_hash = %s AND t.purpose = %s AND t.used_at IS NULL AND t.expires_at > %s AND u.id = t.user_id RETURNING u.id, u.email",
        (clock.now(), auth.hash_token(token), purpose, clock.now()),
    )


def send_verification(conn: Conn, user_id: object, email: str, base_url: str) -> None:
    token = _issue(conn, user_id, "VERIFY", timedelta(hours=VERIFY_HOURS))
    send_mail(conn, email, "VERIFY", "[moa] 이메일 주소를 확인해 주세요", f"아래 주소를 열면 가입이 끝납니다({VERIFY_HOURS}시간 동안 쓸 수 있습니다).\n\n{base_url}/verify?token={token}\n\n가입한 적이 없다면 이 메일을 무시하세요.")


def signup(conn: Conn, *, kind: str, org_name: str, email: str, password: str, display_name: str, biz_no: str | None, base_url: str) -> None:
    """가입시키고 확인 메일을 쌓는다. 이미 가입한 주소여도 같은 화면을 보여 주기 위해 예외를 내지 않는다."""
    if kind not in ("BUYER", "SELLER"):
        raise errors.invalid("구매자 또는 공급자를 골라 주세요.")
    try:
        with conn.transaction():
            out = accounts.register(conn, kind=kind, org_name=org_name, email=email, password=password, display_name=display_name, biz_no=biz_no or None)
    except errors.MoaError as exc:
        if exc.code != "email_taken":
            raise
        send_mail(conn, email.strip().lower(), "ALREADY", "[moa] 이미 가입한 주소입니다", f"이 주소로 다시 가입하려는 시도가 있었습니다. 본인이라면 로그인하거나 비밀번호를 다시 설정하세요.\n\n{base_url}/login")
        return
    send_verification(conn, out["user"]["id"], out["user"]["email"], base_url)


def resend_verification(conn: Conn, email: str, base_url: str) -> None:
    row = one(conn, "SELECT id, email FROM users WHERE email = %s AND email_verified_at IS NULL", (email.strip().lower(),))
    if row:
        send_verification(conn, row["id"], row["email"], base_url)


def verify(conn: Conn, token: str) -> bool:
    row = _consume(conn, token, "VERIFY")
    if row is None:
        return False
    conn.execute("UPDATE users SET email_verified_at = COALESCE(email_verified_at, %s) WHERE id = %s", (clock.now(), row["id"]))
    return True


def mark_verified(conn: Conn, email: str) -> None:
    """시드와 시연용. 메일을 거치지 않고 확인된 계정으로 만든다."""
    conn.execute("UPDATE users SET email_verified_at = COALESCE(email_verified_at, %s) WHERE email = %s", (clock.now(), email.strip().lower()))


def request_reset(conn: Conn, email: str, base_url: str) -> None:
    """가입한 주소면 재설정 메일을 쌓는다. 화면의 답은 언제나 같다."""
    row = one(conn, "SELECT u.id, u.email, o.kind FROM users u JOIN organizations o ON o.id = u.org_id WHERE u.email = %s", (email.strip().lower(),))
    if row is None:
        return
    token = _issue(conn, row["id"], "RESET", timedelta(minutes=RESET_MINUTES))
    path = "/admin/reset" if row["kind"] == "PLATFORM" else "/reset"
    send_mail(conn, row["email"], "RESET", "[moa] 비밀번호 다시 설정하기", f"아래 주소에서 새 비밀번호를 정하세요({RESET_MINUTES}분 동안, 1번만 쓸 수 있습니다).\n\n{base_url}{path}/{token}\n\n요청한 적이 없다면 이 메일을 무시하세요.")


def reset_token_alive(conn: Conn, token: str) -> bool:
    return one(conn, "SELECT 1 FROM email_tokens WHERE token_hash = %s AND purpose = 'RESET' AND used_at IS NULL AND expires_at > %s", (auth.hash_token(token), clock.now())) is not None


def reset_password(conn: Conn, token: str, new_password: str) -> bool:
    password_hash = auth.hash_password(new_password)  # 짧으면 여기서 거절한다(토큰은 쓰지 않은 채로 둔다)
    row = _consume(conn, token, "RESET")
    if row is None:
        return False
    conn.execute("UPDATE users SET password_hash = %s, email_verified_at = COALESCE(email_verified_at, %s) WHERE id = %s", (password_hash, clock.now(), row["id"]))
    conn.execute("DELETE FROM sessions WHERE user_id = %s", (row["id"],))  # 기존 세션을 모두 끊는다
    audit.record(conn, Actor("user", str(row["id"])), "account.password_reset", "user", row["id"])
    return True


# ---------- 화면 로그인 ----------


def _attempt_key(email: str, ip: str) -> str:
    return hashlib.sha256(f"{email.strip().lower()}|{ip}".encode()).hexdigest()


def login(conn: Conn, *, email: str, password: str, surface: str, ip: str) -> dict[str, Any]:
    """화면 로그인. 실패해도 예외를 내지 않고 {"error": 코드, "message": 문장}을 돌려준다.

    예외를 내면 트랜잭션이 되돌아가 실패 횟수가 남지 않기 때문이다.
    없는 계정, 틀린 비밀번호, 다른 화면의 계정은 모두 같은 문장으로 답한다.
    """
    if surface not in SURFACES:
        raise errors.invalid("surface가 맞지 않습니다.")
    key, now = _attempt_key(email, ip), clock.now()
    fails = one(conn, "SELECT count(*)::int AS n FROM login_attempts WHERE key = %s AND NOT ok AND at > %s", (key, now - timedelta(minutes=LOCK_MINUTES)))["n"]
    if fails >= MAX_FAILS:
        return {"error": "login_locked", "message": f"로그인 시도가 많아 잠시 막았습니다. {LOCK_MINUTES}분 뒤에 다시 하세요."}
    row = one(conn, "SELECT u.id, u.email_verified_at, o.kind FROM users u JOIN organizations o ON o.id = u.org_id WHERE u.email = %s", (email.strip().lower(),))
    wrong_door = row is not None and ((surface == "ADMIN") != (row["kind"] == "PLATFORM"))
    out = None
    if not wrong_door:
        try:
            with conn.transaction():
                out = accounts.login(conn, email=email, password=password)
        except errors.MoaError:
            out = None
    if out is None:
        conn.execute("INSERT INTO login_attempts (key, at, ok) VALUES (%s, %s, false)", (key, now))
        return {"error": "unauthorized", "message": "이메일 또는 비밀번호가 맞지 않습니다."}
    if row["email_verified_at"] is None and surface == "WEB":
        conn.execute("DELETE FROM sessions WHERE token_hash = %s", (auth.hash_token(out["token"]),))
        return {"error": "email_not_verified", "message": "이메일 확인이 끝나지 않았습니다. 받은 메일의 주소를 열어 주세요."}
    conn.execute("UPDATE sessions SET surface = %s WHERE token_hash = %s", (surface, auth.hash_token(out["token"])))
    conn.execute("DELETE FROM login_attempts WHERE key = %s AND NOT ok", (key,))
    conn.execute("INSERT INTO login_attempts (key, at, ok) VALUES (%s, %s, true)", (key, now))
    return out


def session(conn: Conn, token: str, surface: str) -> dict[str, Any] | None:
    """쿠키의 토큰으로 세션을 찾는다. 다른 화면용 세션은 없는 것으로 본다."""
    if not token.startswith("moa_sess_"):
        return None
    row = one(
        conn,
        "SELECT s.csrf_token, u.id AS user_id, u.email, u.display_name, u.role, o.id AS org_id, o.kind AS org_kind, o.name AS org_name "
        "FROM sessions s JOIN users u ON u.id = s.user_id JOIN organizations o ON o.id = u.org_id WHERE s.token_hash = %s AND s.surface = %s AND s.expires_at > %s",
        (auth.hash_token(token), surface, clock.now()),
    )
    if row is None or ((surface == "ADMIN") != (row["org_kind"] == "PLATFORM")):
        return None
    return row


def same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def cleanup(conn: Conn) -> dict[str, int]:
    """기한이 지난 세션, 메일 토큰, 오래된 로그인 시도를 지운다. v9의 주기 작업이 부른다."""
    now = clock.now()
    sessions = conn.execute("DELETE FROM sessions WHERE expires_at <= %s", (now,)).rowcount
    tokens = conn.execute("DELETE FROM email_tokens WHERE expires_at <= %s", (now - timedelta(days=7),)).rowcount
    attempts = conn.execute("DELETE FROM login_attempts WHERE at <= %s", (now - timedelta(days=1),)).rowcount
    return {"sessions": sessions, "email_tokens": tokens, "login_attempts": attempts}


# ---------- 문의 ----------


def create_inquiry(conn: Conn, *, email: str, name: str, topic: str, message: str) -> int:
    email = email.strip().lower()
    if not accounts.EMAIL.match(email):
        raise errors.invalid("이메일 주소의 모양이 맞지 않습니다.")
    if topic not in TOPICS:
        raise errors.invalid("문의 종류를 골라 주세요.")
    message = message.strip()
    if not 1 <= len(message) <= 4000:
        raise errors.invalid("문의 내용은 1자 이상 4,000자 이하로 적어 주세요.")
    recent = one(conn, "SELECT count(*)::int AS n FROM inquiries WHERE email = %s AND created_at > %s", (email, clock.now() - timedelta(hours=1)))["n"]
    if recent >= 5:
        raise errors.MoaError("too_many", 429, "문의를 너무 자주 보냈습니다. 잠시 뒤에 다시 보내 주세요.")
    row = one(conn, "INSERT INTO inquiries (email, name, topic, message, created_at) VALUES (%s, %s, %s, %s, %s) RETURNING id", (email, name.strip()[:80], topic, message, clock.now()))
    send_mail(conn, email, "INQUIRY", "[moa] 문의를 받았습니다", f"문의 번호 {row['id']}번으로 접수했습니다. 답변은 이 주소로 보내 드립니다.")
    return row["id"]


def list_inquiries(conn: Conn, actor: Actor, *, status: str | None = None) -> list[dict[str, Any]]:
    require_operator(actor)
    return all_(conn, "SELECT * FROM inquiries WHERE (%s::text IS NULL OR status = %s) ORDER BY id DESC LIMIT 200", (status, status))


def answer_inquiry(conn: Conn, actor: Actor, inquiry_id: int, *, answer: str, close: bool = False) -> dict[str, Any]:
    require_operator(actor)
    answer = answer.strip()
    row = one(conn, "SELECT * FROM inquiries WHERE id = %s FOR UPDATE", (inquiry_id,))
    if row is None:
        raise errors.not_found("문의")
    if not answer and not close:
        raise errors.invalid("답변 내용이 비어 있습니다.")
    status = "CLOSED" if close and not answer else "ANSWERED"
    out = one(conn, "UPDATE inquiries SET status = %s, answer = %s, answered_by = %s, answered_at = %s WHERE id = %s RETURNING *", (status, answer or row["answer"], actor.id, clock.now(), inquiry_id))
    if answer:
        send_mail(conn, row["email"], "INQUIRY_ANSWER", f"[moa] 문의 {inquiry_id}번에 답변드립니다", answer)
    audit.record(conn, actor, "inquiry.answer", "inquiry", inquiry_id, {"status": status})
    return out


hooks.register("mail.send", send_mail)  # v9의 알림이 사람에게 메일을 보낼 때 쓴다
hooks.register("web.cleanup", cleanup)  # v9의 주기 작업이 부른다
