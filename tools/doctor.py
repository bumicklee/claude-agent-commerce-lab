"""환경 점검. 무엇이 준비됐고 무엇이 빠졌는지 알려 준다. 값은 출력하지 않는다."""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

problems = 0
warnings = 0


def ok(label: str, detail: str = "") -> None:
    print(f"  [확인] {label}{' : ' + detail if detail else ''}")


def warn(label: str, how: str) -> None:
    global warnings
    warnings += 1
    print(f"  [주의] {label}\n         → {how}")


def bad(label: str, how: str) -> None:
    global problems
    problems += 1
    print(f"  [문제] {label}\n         → {how}")


def main() -> int:
    print("moa 환경 점검")
    if sys.version_info >= (3, 12):
        ok("파이썬", f"{sys.version_info.major}.{sys.version_info.minor}")
    else:
        bad("파이썬 3.12 이상이 필요합니다", "uv python install 3.12")
    if shutil.which("uv"):
        ok("uv")
    else:
        bad("uv가 없습니다", "https://docs.astral.sh/uv/ 의 설치 안내를 따르세요")

    missing = []
    for module in ("fastapi", "psycopg", "alembic", "cryptography", "httpx", "mcp", "portone_server_sdk", "pytest"):
        try:
            importlib.import_module(module)
        except ImportError:
            missing.append(module)
    if missing:
        bad("설치되지 않은 패키지: " + ", ".join(missing), "make install")
    else:
        ok("패키지")

    import devdb

    if devdb.reachable():
        ok("PostgreSQL", devdb.URL)
        try:
            import psycopg

            from moa import config
            from moa.db import migrate

            devdb.ensure_database()
            heads = migrate.current_heads()
            with psycopg.connect(config.load().database_url, connect_timeout=3) as conn:
                exists = conn.execute("SELECT to_regclass('moa_schema_version') IS NOT NULL").fetchone()[0]
                current = conn.execute("SELECT version_num FROM moa_schema_version").fetchone() if exists else None
            if current and current[0] in heads:
                ok("DB 스키마", f"최신({current[0]})")
            else:
                warn("DB 스키마가 최신이 아닙니다", "make migrate (make seed, make run은 스스로 올립니다)")
        except Exception as exc:  # noqa: BLE001 - 점검 도구는 멈추지 않고 알린다
            warn(f"DB 스키마를 확인하지 못했습니다({type(exc).__name__})", "make migrate")
    else:
        docker = shutil.which("docker") and subprocess.run(["docker", "info"], capture_output=True).returncode == 0
        local = devdb.find_pg("initdb") and devdb.find_pg("pg_ctl")
        how = "make db-up" if (docker or local) else "Docker Desktop을 켜거나 PostgreSQL을 설치한 뒤 make db-up (docs/operations.md)"
        warn("PostgreSQL이 꺼져 있습니다. v0은 DB 없이 돌고, v1부터는 DB가 필요합니다", how)

    env_file = ROOT / ".env"
    if env_file.exists():
        ok(".env가 있습니다(저장소에 올리지 않는 파일)")
        ignore = (ROOT / ".gitignore").read_text() if (ROOT / ".gitignore").exists() else ""
        if ".env" not in ignore.split():
            bad(".gitignore에 .env가 없습니다", ".gitignore에 .env를 추가하세요")
    else:
        ok(".env 없음: 기본값(가짜 결제사, 가짜 모델)으로 돕니다")

    provider = os.environ.get("PAYMENT_PROVIDER", "fake")
    if provider == "fake":
        ok("결제사", "fake(127.0.0.1의 가짜 포트원 서버)")
    else:
        from moa import config

        lacking = config.load().portone_missing()
        if lacking:
            bad("PAYMENT_PROVIDER=portone인데 값이 없습니다: " + ", ".join(lacking), "docs/portone-setup.md")
        else:
            ok("결제사", "portone(값이 채워져 있음. make portone-check로 연결을 확인하세요)")
    llm = os.environ.get("MOA_LLM", "fake")
    if llm == "fake":
        ok("모델", "fake(결정론적 가짜 모델)")
    elif not os.environ.get("ANTHROPIC_API_KEY"):
        warn("MOA_LLM=claude인데 ANTHROPIC_API_KEY가 없습니다", "키가 없으면 규칙 기반 응답으로 돕니다")
    else:
        ok("모델", "claude(실제 호출에는 비용이 듭니다)")

    print()
    if problems:
        print(f"문제 {problems}개를 먼저 해결하세요.")
        return 1
    print("준비됐습니다." if not warnings else f"쓸 수 있습니다. 주의 {warnings}개를 확인하세요.")
    print("다음: make db-up → make test → make demo")
    return 0


if __name__ == "__main__":
    sys.exit(main())
