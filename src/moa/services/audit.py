"""감사 기록. 추가만 할 수 있다(DB 트리거가 수정과 삭제를 막는다)."""

from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

from moa import clock
from moa.auth import Actor
from moa.db.core import Conn, all_


def record(conn: Conn, actor: Actor, action: str, target_kind: str, target_id: object, detail: dict[str, Any] | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_log (at, actor_kind, actor_id, org_id, action, target_kind, target_id, detail) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (clock.now(), actor.kind, actor.id, actor.org_id, action, target_kind, str(target_id), Jsonb(detail or {})),
    )


def search(conn: Conn, *, target_kind: str | None = None, target_id: str | None = None, action: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    clauses, params = [], []
    for column, value in (("target_kind", target_kind), ("target_id", target_id), ("action", action)):
        if value:
            clauses.append(f"{column} = %s")
            params.append(value)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(max(1, min(limit, 1000)))
    return all_(conn, f"SELECT * FROM audit_log {where} ORDER BY id DESC LIMIT %s", tuple(params))
