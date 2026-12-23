"""긴급 정지. 켜지면 새 결제와 정산 지급이 멈춘다.

- 대사가 원장의 항등식이 깨진 것을 찾으면 스스로 켠다.
- 운영자도 켤 수 있다. 끄는 것은 운영자만, 이유를 적어야 하고, 항등식이 맞을 때만 된다.
"""

from __future__ import annotations

from typing import Any

from moa import auth, clock, errors, hooks
from moa.auth import Actor, require_human, require_operator
from moa.db.core import Conn, one
from moa.services import audit, ledger

KILL_SWITCH = "KILL_SWITCH"


def state(conn: Conn) -> dict[str, Any]:
    row = one(conn, "SELECT * FROM system_flags WHERE name = %s", (KILL_SWITCH,))
    return {"enabled": bool(row and row["enabled"]), "reason": row["reason"] if row else "", "set_by": row["set_by"] if row else "", "set_at": row["set_at"] if row else None}


def is_on(conn: Conn) -> bool:
    return state(conn)["enabled"]


def _set(conn: Conn, enabled: bool, reason: str, by: str) -> None:
    conn.execute(
        "INSERT INTO system_flags (name, enabled, reason, set_by, set_at) VALUES (%s,%s,%s,%s,%s) "
        "ON CONFLICT (name) DO UPDATE SET enabled = EXCLUDED.enabled, reason = EXCLUDED.reason, set_by = EXCLUDED.set_by, set_at = EXCLUDED.set_at",
        (KILL_SWITCH, enabled, reason, by, clock.now()),
    )


def trip(conn: Conn, reason: str, actor: Actor = auth.SYSTEM) -> None:
    """긴급 정지를 켠다. 이미 켜져 있으면 그대로 둔다."""
    if is_on(conn):
        return
    _set(conn, True, reason, actor.id)
    audit.record(conn, actor, "kill_switch.on", "system", KILL_SWITCH, {"reason": reason})


def turn_on(conn: Conn, actor: Actor, reason: str) -> dict[str, Any]:
    require_operator(actor)
    if not reason.strip():
        raise errors.invalid("이유를 적어야 합니다.")
    trip(conn, reason.strip(), actor)
    return state(conn)


def turn_off(conn: Conn, actor: Actor, reason: str) -> dict[str, Any]:
    require_operator(actor)
    require_human(actor, "긴급 정지 해제")
    if not reason.strip():
        raise errors.invalid("이유를 적어야 합니다.")
    check = ledger.identity(conn)
    if not check["balanced"]:
        raise errors.conflict("identity_broken", "원장의 항등식이 맞지 않는 동안에는 해제할 수 없습니다.", difference=check["difference"])
    _set(conn, False, reason.strip(), actor.id)
    audit.record(conn, actor, "kill_switch.off", "system", KILL_SWITCH, {"reason": reason.strip()})
    return state(conn)


def require_off(conn: Conn, what: str) -> None:
    if is_on(conn):
        raise errors.MoaError("kill_switch", 503, f"긴급 정지 중입니다. {what}을(를) 할 수 없습니다.")


def _guard_payment(conn: Conn, what: str) -> None:
    require_off(conn, {"charge": "결제", "checkout": "결제"}.get(what, what))


hooks.register("payments.guard", _guard_payment)
