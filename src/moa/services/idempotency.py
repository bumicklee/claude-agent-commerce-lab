"""멱등성 키. 같은 요청이 2번 와도 일은 1번만 하고 같은 답을 돌려준다.

- 같은 키, 같은 요청: 처음의 답을 그대로 돌려준다.
- 같은 키, 다른 요청: 409. 키를 잘못 다시 쓴 것이다.
- 같은 키의 요청이 아직 처리 중: 409. 잠시 뒤에 같은 키로 다시 하면 된다.
- 서버 쪽 실패(5xx)는 저장하지 않는다. 같은 키로 다시 시도할 수 있다.
결제사 쪽의 이중 결제는 paymentId가 막는다. 이 테이블은 우리 쪽 요청의 중복을 막는다.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any, Callable

from psycopg.types.json import Jsonb

from moa import clock, errors
from moa.db.core import Database, one
from moa.domain.fingerprint import fingerprint

KEY_PATTERN = re.compile(r"^[A-Za-z0-9_\-:.]{8,128}$")
STALE_AFTER = timedelta(minutes=5)


def jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def execute(db: Database, *, scope: str, key: str | None, request: Any, fn: Callable[[], Any]) -> tuple[int, Any, bool]:
    """fn을 멱등하게 실행한다. (상태 코드, 답, 다시 돌려준 것인지)를 돌려준다."""
    if not key:
        raise errors.invalid("Idempotency-Key 헤더가 필요합니다.", code="idempotency_key_required")
    if not KEY_PATTERN.match(key):
        raise errors.invalid("Idempotency-Key는 영문, 숫자, -_:. 로 된 8~128자여야 합니다.", code="idempotency_key_invalid")
    request_hash = fingerprint(jsonable(request))
    now = clock.now()
    with db.tx() as conn:
        mine = one(conn, "INSERT INTO idempotency_keys (scope, key, request_hash, status, created_at) VALUES (%s,%s,%s,'IN_PROGRESS',%s) ON CONFLICT DO NOTHING RETURNING key", (scope, key, request_hash, now))
        if mine is None:
            found = one(conn, "SELECT * FROM idempotency_keys WHERE scope = %s AND key = %s FOR UPDATE", (scope, key))
            if found["request_hash"] != request_hash:
                raise errors.conflict("idempotency_key_reused", "같은 Idempotency-Key로 다른 요청이 왔습니다. 새 요청에는 새 키를 쓰세요.")
            if found["status"] == "DONE":
                return found["status_code"], found["response"], True
            if now - found["created_at"] < STALE_AFTER:
                raise errors.conflict("request_in_progress", "같은 키의 요청을 처리하고 있습니다. 잠시 뒤에 같은 키로 다시 하세요.")
            # 처리 중에 서버가 죽은 흔적이다. 이 요청이 이어받는다.
            conn.execute("UPDATE idempotency_keys SET created_at = %s WHERE scope = %s AND key = %s", (now, scope, key))
    try:
        status_code, body = 200, jsonable(fn())
    except errors.MoaError as exc:
        if exc.status >= 500:
            _forget(db, scope, key)
            raise
        status_code, body = exc.status, jsonable(exc.as_dict())
    except BaseException:
        _forget(db, scope, key)
        raise
    with db.tx() as conn:
        conn.execute("UPDATE idempotency_keys SET status = 'DONE', status_code = %s, response = %s WHERE scope = %s AND key = %s", (status_code, Jsonb(body), scope, key))
    return status_code, body, False


def _forget(db: Database, scope: str, key: str) -> None:
    with db.tx() as conn:
        conn.execute("DELETE FROM idempotency_keys WHERE scope = %s AND key = %s AND status = 'IN_PROGRESS'", (scope, key))
