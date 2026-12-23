"""누가 요청했는가. 사람(user), 에이전트(agent), 시스템(system)을 구분한다."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass

from moa import errors


@dataclass(frozen=True)
class Actor:
    kind: str  # user | agent | system
    id: str
    org_id: str | None = None
    org_kind: str | None = None  # BUYER | SELLER | PLATFORM
    role: str | None = None  # OWNER | MEMBER (사람만)
    name: str = ""

    @property
    def is_user(self) -> bool:
        return self.kind == "user"

    @property
    def is_agent(self) -> bool:
        return self.kind == "agent"

    @property
    def is_operator(self) -> bool:
        return self.kind == "user" and self.org_kind == "PLATFORM"


SYSTEM = Actor(kind="system", id="system", name="시스템")


def require_operator(actor: Actor) -> None:
    if not actor.is_operator:
        raise errors.forbidden("operator_only", "운영자만 할 수 있는 일입니다.")


def require_org(actor: Actor, kind: str) -> str:
    """요청한 쪽이 이 종류의 조직에 속하는지 확인하고 조직 ID를 돌려준다."""
    if actor.org_id is None or actor.org_kind != kind:
        label = {"BUYER": "구매자", "SELLER": "공급자", "PLATFORM": "운영자"}[kind]
        raise errors.forbidden("wrong_role", f"{label} 계정으로만 할 수 있는 일입니다.")
    return actor.org_id


def require_human(actor: Actor, what: str) -> None:
    """사람만 할 수 있는 일. 에이전트 키로는 통과하지 못한다."""
    if not actor.is_user:
        raise errors.forbidden("human_only", f"{what}은(는) 사람만 할 수 있습니다. 에이전트는 할 수 없습니다.")


# ---------- 비밀번호와 토큰 ----------

_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    if len(password) < 10:
        raise errors.invalid("비밀번호는 10자 이상이어야 합니다.")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=_N, r=_R, p=_P, dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


def new_token(prefix: str) -> str:
    return f"{prefix}_{secrets.token_urlsafe(32)}"


def hash_token(token: str) -> str:
    """토큰은 원문을 저장하지 않는다. 해시만 저장한다."""
    return hashlib.sha256(token.encode()).hexdigest()
