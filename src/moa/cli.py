"""명령줄 도구: moa migrate | serve | tick | create-operator | version"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import sys
import time

from moa import __version__, config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="moa", description="에이전트 공동구매 플랫폼 moa")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("version")
    sub.add_parser("migrate", help="DB 스키마를 최신으로 올린다")
    serve = sub.add_parser("serve", help="HTTP API를 띄운다(127.0.0.1)")
    serve.add_argument("--port", type=int, default=8000)
    tick = sub.add_parser("tick", help="주기 작업을 1번 돌린다(v9). cron이 5분마다 부른다")
    tick.add_argument("--loop", type=int, default=0, metavar="초", help="끝내지 않고 이 간격으로 계속 돌린다(컨테이너의 작업 프로세스용)")
    op = sub.add_parser("create-operator", help="운영자 계정을 만든다")
    op.add_argument("--email", required=True)
    args = parser.parse_args(argv)

    if args.command == "version":
        print(__version__)
        return 0
    settings = config.load()
    if args.command == "migrate":
        from moa.db import migrate

        migrate.upgrade(settings.database_url)
        print("DB 스키마를 최신으로 올렸습니다.")
        return 0
    if args.command == "serve":
        import uvicorn

        from moa import runtime
        from moa.api.app import create_app

        host = os.environ.get("MOA_HOST", "127.0.0.1")  # 컨테이너 안에서만 0.0.0.0으로 바꾼다. 앞에 TLS를 끝내는 프록시를 둔다
        app = create_app(runtime.build(settings))
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        # v9가 있으면 요청 기록은 moa.access가 JSON으로 남긴다. uvicorn의 기록은 주소의 토큰을 가리지 않으므로 끈다.
        uvicorn.run(app, host=host, port=args.port, log_level="info", access_log="v9_ops" not in app.state.routers)
        return 0
    if args.command == "tick":
        return _tick(settings, args.loop)
    if args.command == "create-operator":
        from moa import runtime
        from moa.services import accounts

        password = getpass.getpass("비밀번호(10자 이상): ")
        rt = runtime.build(settings)
        with rt.db.tx() as conn:
            out = accounts.register(conn, kind="PLATFORM", org_name="moa 운영", email=args.email, password=password, display_name="운영자")
        print(f"운영자 계정을 만들었습니다: {out['user']['email']}")
        return 0
    return 2


def _tick(settings: config.Settings, loop: int) -> int:
    try:
        from moa import opscheck
        from moa.services import scheduler
    except ModuleNotFoundError:
        print("주기 작업은 v9에서 생깁니다.", file=sys.stderr)
        return 2
    from moa import runtime

    try:
        opscheck.require(settings, os.environ)
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 2
    rt = runtime.build(settings)
    while True:
        out = scheduler.tick(rt)
        failed = [j["job"] for j in out["jobs"] if not j["ok"]]
        print(json.dumps({"tick_id": out["tick_id"], "skipped": out["skipped"], "jobs": {j["job"]: (j["summary"] if j["ok"] else "FAILED") for j in out["jobs"]}}, ensure_ascii=False, default=str), flush=True)
        if loop <= 0:
            return 1 if failed else 0
        time.sleep(loop)


if __name__ == "__main__":
    sys.exit(main())
