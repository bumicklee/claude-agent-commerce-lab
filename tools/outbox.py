"""발송함 보기. moa는 실제 메일을 보내지 않고 outbox_mail 테이블에 쌓는다(v8).

    python tools/outbox.py                    최근 10통
    python tools/outbox.py --to a@example.com 그 주소로 간 것만

가입 확인이나 비밀번호 재설정을 손으로 해 볼 때, 메일에 들어 있는 주소를 여기서 복사한다.
운영에서는 이 테이블을 읽어 실제 메일 서비스로 보내는 작업을 붙인다(docs/launch-checklist.md).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def main() -> int:
    parser = argparse.ArgumentParser(description="발송함 보기")
    parser.add_argument("--to", default=None)
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    import psycopg

    from moa import config

    try:
        with psycopg.connect(config.load().database_url, connect_timeout=3) as conn:
            rows = conn.execute(
                "SELECT id, to_email, kind, subject, body, created_at FROM outbox_mail WHERE (%s::text IS NULL OR to_email = %s) ORDER BY id DESC LIMIT %s",
                (args.to, args.to, max(1, min(args.limit, 100))),
            ).fetchall()
    except psycopg.errors.UndefinedTable:
        print("발송함은 v8에서 생깁니다. make migrate를 먼저 실행하세요.", file=sys.stderr)
        return 1
    except psycopg.OperationalError:
        print("PostgreSQL에 접속하지 못했습니다. make db-up을 먼저 실행하세요.", file=sys.stderr)
        return 1
    if not rows:
        print("발송함이 비어 있습니다.")
        return 0
    for id_, to, kind, subject, body, at in reversed(rows):
        print("-" * 72)
        print(f"#{id_}  {at:%Y-%m-%d %H:%M}  {kind}  → {to}")
        print(subject)
        print()
        print(body)
    print("-" * 72)
    print("실제 메일은 나가지 않았습니다. 위 주소를 브라우저에 붙여 넣어 이어 가세요.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
