"""로컬 실습용 PostgreSQL을 띄우고 내린다.

    python tools/devdb.py up      Docker가 되면 docker compose로, 안 되면 이 PC의 PostgreSQL 실행 파일로 띄운다
    python tools/devdb.py status
    python tools/devdb.py down    멈추고 데이터까지 지운다(컨테이너, 볼륨, 이미지 또는 .devdb 폴더)

주소는 항상 postgresql://moa@127.0.0.1:54329/moa 이다. 127.0.0.1에서만 접속된다.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".devdb"
PORT = 54329
URL = f"postgresql://moa@127.0.0.1:{PORT}/moa"
ADMIN_URL = f"postgresql://moa@127.0.0.1:{PORT}/postgres"
PG_DIRS = ["/opt/homebrew/bin", "/usr/local/bin"]
# 버전 번호가 폴더 이름에 들어가는 설치 위치. 설치된 것 가운데 가장 새 버전을 쓴다.
PG_VERSIONED = ["/opt/homebrew/opt/postgresql@*/bin", "/usr/local/opt/postgresql@*/bin", "/usr/lib/postgresql/*/bin"]
# 실습용 DB를 빠르게 하는 설정. 디스크에 썼는지 확인하며 기다리지 않는다. 테스트는 테이블을 계속 비우므로 차이가 크다.
# PC가 갑자기 꺼지면 이 DB가 깨질 수 있다. 그때는 make db-down, make db-up으로 다시 만든다. 운영 DB에는 쓰지 않는다.
FAST_OPTIONS = "-c fsync=off -c synchronous_commit=off -c full_page_writes=off"


def reachable(url: str = ADMIN_URL) -> bool:
    import psycopg

    try:
        with psycopg.connect(url, connect_timeout=2):
            return True
    except psycopg.Error:
        return False


def ensure_database(name: str = "moa") -> None:
    import psycopg

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            conn.execute(f'CREATE DATABASE "{name}"')


def docker_ready() -> bool:
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


def find_pg(binary: str) -> str | None:
    found = shutil.which(binary)
    if found:
        return found
    for folder in PG_DIRS + versioned_dirs():
        candidate = Path(folder) / binary
        if candidate.exists():
            return str(candidate)
    return None


def versioned_dirs() -> list[str]:
    """버전별 설치 폴더를 새 버전부터. 14, 15, 16뿐 아니라 설치된 어떤 버전이든 찾는다."""
    def major(folder: Path) -> int:
        digits = "".join(ch for ch in folder.parent.name.split("@")[-1].split(".")[0] if ch.isdigit())
        return int(digits or 0)

    found = [path for pattern in PG_VERSIONED for path in Path("/").glob(pattern.lstrip("/"))]
    return [str(path) for path in sorted(found, key=major, reverse=True)]


def wait_until_reachable(seconds: int = 30) -> bool:
    for _ in range(seconds * 2):
        if reachable():
            return True
        time.sleep(0.5)
    return False


def up() -> int:
    if reachable():
        ensure_database()
        print(f"이미 떠 있습니다: {URL}")
        return 0
    STATE.mkdir(exist_ok=True)
    if docker_ready():
        subprocess.run(["docker", "compose", "up", "-d", "--wait"], cwd=ROOT, check=True)
        (STATE / "mode").write_text("docker")
    else:
        initdb, pg_ctl = find_pg("initdb"), find_pg("pg_ctl")
        if not initdb or not pg_ctl:
            print("Docker도 PostgreSQL 실행 파일도 찾지 못했습니다. docs/operations.md의 설치 안내를 보세요.", file=sys.stderr)
            return 1
        data = STATE / "pg"
        if not data.exists():
            subprocess.run([initdb, "-D", str(data), "-U", "moa", "--auth=trust", "-E", "UTF8", "--locale=C"], check=True, capture_output=True)
        # 유닉스 소켓은 끈다. 소켓 경로에는 길이 제한이 있어 폴더 경로가 길면 뜨지 않는다. 접속은 127.0.0.1로만 한다.
        options = f"-p {PORT} -c listen_addresses=127.0.0.1 -c unix_socket_directories= {FAST_OPTIONS}"
        subprocess.run([pg_ctl, "-D", str(data), "-o", options, "-l", str(STATE / "pg.log"), "start"], check=True, capture_output=True)
        (STATE / "mode").write_text("local")
    if not wait_until_reachable():
        print("PostgreSQL이 뜨지 않았습니다.", file=sys.stderr)
        return 1
    ensure_database()
    print(f"PostgreSQL을 띄웠습니다({(STATE / 'mode').read_text()}): {URL}")
    return 0


def down() -> int:
    mode = (STATE / "mode").read_text() if (STATE / "mode").exists() else ""
    if mode == "docker":
        subprocess.run(["docker", "compose", "down", "--volumes", "--rmi", "all"], cwd=ROOT, check=False)
    elif mode == "local":
        pg_ctl = find_pg("pg_ctl")
        if pg_ctl:
            subprocess.run([pg_ctl, "-D", str(STATE / "pg"), "-m", "fast", "stop"], check=False, capture_output=True)
    else:
        print("tools/devdb.py가 띄운 DB가 없습니다. 다른 방법으로 띄운 DB는 건드리지 않습니다.")
        return 0
    shutil.rmtree(STATE, ignore_errors=True)
    print("PostgreSQL을 내리고 데이터를 지웠습니다.")
    return 0


def status() -> int:
    ok = reachable()
    print(f"{'떠 있음' if ok else '꺼져 있음'}: {URL}")
    return 0 if ok else 1


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "status"
    sys.exit({"up": up, "down": down, "status": status}.get(command, status)())
