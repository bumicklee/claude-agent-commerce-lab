"""DB 연결. psycopg 3과 연결 풀을 얇게 감싼다. SQL은 서비스가 직접 쓴다(ORM 없음).

규칙
- 트랜잭션 1개는 `with db.tx() as conn:` 블록 1개다. 블록이 끝나면 커밋하고, 예외가 나면 되돌린다.
- 격리 수준은 READ COMMITTED이고, 잔액과 상태를 바꿀 때는 행을 잠근다(SELECT ... FOR UPDATE).
- 잠금 순서는 항상 mandates → pools → participations → payments → settlements다. 교착 상태를 피하기 위해서다.
- 바깥 서비스(결제사, 모델)를 부르는 동안에는 트랜잭션을 열어 두지 않는다.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

Conn = psycopg.Connection[dict[str, Any]]


class Database:
    def __init__(self, url: str, *, max_size: int = 16, lock_timeout_ms: int = 5000) -> None:
        self.url = url
        self.lock_timeout_ms = lock_timeout_ms
        self.pool = ConnectionPool(url, kwargs={"row_factory": dict_row}, min_size=1, max_size=max_size, open=True)
        self.pool.wait(timeout=10)

    @contextmanager
    def tx(self) -> Iterator[Conn]:
        with self.pool.connection() as conn:
            conn.execute(f"SET LOCAL lock_timeout = '{int(self.lock_timeout_ms)}ms'")
            yield conn

    def close(self) -> None:
        self.pool.close()


def one(conn: Conn, sql: str, params: tuple | dict | None = None) -> dict[str, Any] | None:
    return conn.execute(sql, params).fetchone()


def all_(conn: Conn, sql: str, params: tuple | dict | None = None) -> list[dict[str, Any]]:
    return conn.execute(sql, params).fetchall()


def is_unique_violation(exc: Exception) -> bool:
    return isinstance(exc, psycopg.errors.UniqueViolation)
