"""테스트 공통 준비.

- v0은 DB 없이 돈다.
- v1부터는 PostgreSQL이 필요하다. 접속하지 못하면 그 테스트들을 건너뛰고 이유를 알려 준다.
- 테스트 DB는 moa_test다. 실습용 DB(moa)를 건드리지 않는다.
- 모델은 가짜 모델, 결제사는 127.0.0.1의 가짜 포트원 서버만 쓴다.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

TEST_URL = os.environ.get("MOA_TEST_DATABASE_URL", "postgresql://moa@127.0.0.1:54329/moa_test")
os.environ.setdefault("MOA_ENV", "test")
os.environ["MOA_DATABASE_URL"] = TEST_URL


def pytest_collection_modifyitems(config, items):
    for item in items:
        if "rt" in getattr(item, "fixturenames", ()) or "db" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.pg)


@pytest.fixture(scope="session")
def pg_url() -> str:
    import psycopg

    admin = TEST_URL.rsplit("/", 1)[0] + "/postgres"
    name = TEST_URL.rsplit("/", 1)[1]
    if not name.endswith("_test"):
        pytest.exit("테스트 DB 이름은 _test로 끝나야 합니다. 실습용 DB를 지우지 않기 위해서입니다.")
    try:
        with psycopg.connect(admin, autocommit=True, connect_timeout=3) as conn:
            if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
                conn.execute(f'CREATE DATABASE "{name}"')
        with psycopg.connect(TEST_URL, autocommit=True) as conn:
            conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    except psycopg.OperationalError:
        pytest.skip("PostgreSQL에 접속하지 못했습니다. `make db-up`을 먼저 실행하세요.")
    from moa.db import migrate

    migrate.upgrade(TEST_URL)
    return TEST_URL


@pytest.fixture(scope="session")
def db(pg_url):
    from moa.db.core import Database

    database = Database(pg_url, max_size=24)
    yield database
    database.close()


@pytest.fixture(scope="session")
def fake_portone():
    """가짜 포트원 서버(v5부터). 없으면 None."""
    try:
        from moa.payments import fake_portone as module
    except ImportError:
        yield None
        return
    server = module.FakePortOneServer()
    server.start()
    server.shared_provider = server.provider()  # SDK 클라이언트를 만드는 데 시간이 걸려 한 번만 만든다
    yield server
    server.stop()


@pytest.fixture()
def rt(db, fake_portone):
    """테스트 1개가 쓰는 실행 환경. 시작할 때 모든 테이블을 비운다."""
    from moa import clock, config, hooks
    from moa.agents.llm import FakeLLM
    from moa.runtime import Runtime

    clock.reset()
    hooks.load_optional()
    with db.tx() as conn:
        tables = [r["tablename"] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'moa_schema_version'")]
        if tables:
            conn.execute("TRUNCATE " + ", ".join(f'"{t}"' for t in tables) + " RESTART IDENTITY CASCADE")
    runtime = Runtime(settings=config.load(), db=db, llm=FakeLLM())
    if fake_portone is not None:
        fake_portone.gateway.reset()
        runtime.provider = fake_portone.shared_provider
        runtime.extras["gateway"] = fake_portone.gateway
    yield runtime
    clock.reset()


@pytest.fixture()
def world(rt):
    from helpers import World

    return World(rt)


@pytest.fixture()
def client(rt):
    from fastapi.testclient import TestClient

    from moa.api.app import create_app

    with TestClient(create_app(rt)) as test_client:
        yield test_client
