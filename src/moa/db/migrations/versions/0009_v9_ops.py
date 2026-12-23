"""v9: 운영. 알림함, 주기 작업 기록, 작업 상태"""

from alembic import op

revision = "0009"
down_revision = "0008"

UP = """
CREATE TABLE notifications (
    id          bigserial PRIMARY KEY,
    dedupe_key  text NOT NULL UNIQUE,             -- 같은 일을 2번 알리지 않는다
    org_id      uuid REFERENCES organizations(id),-- 운영자에게 가는 알림은 NULL
    audience    text NOT NULL CHECK (audience IN ('BUYER', 'SELLER', 'OPERATOR')),
    kind        text NOT NULL,
    severity    text NOT NULL DEFAULT 'INFO' CHECK (severity IN ('INFO', 'ACTION', 'URGENT')),
    title       text NOT NULL,
    body        text NOT NULL DEFAULT '',
    link        text NOT NULL DEFAULT '',
    target_kind text NOT NULL DEFAULT '',
    target_id   text NOT NULL DEFAULT '',
    created_at  timestamptz NOT NULL,
    read_at     timestamptz
);
CREATE INDEX notifications_by_org ON notifications (org_id, id DESC);
CREATE INDEX notifications_for_operator ON notifications (audience, id DESC);

CREATE TABLE job_runs (
    id          bigserial PRIMARY KEY,
    tick_id     text NOT NULL,
    job         text NOT NULL,
    started_at  timestamptz NOT NULL,
    finished_at timestamptz NOT NULL,
    ok          boolean NOT NULL,
    summary     jsonb NOT NULL DEFAULT '{}',
    error       text NOT NULL DEFAULT ''
);
CREATE INDEX job_runs_by_job ON job_runs (job, id DESC);

CREATE TABLE job_state (
    name       text PRIMARY KEY,
    value      bigint NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL
);
"""

DOWN = "DROP TABLE job_state, job_runs, notifications;"


def upgrade() -> None:
    op.execute(UP)


def downgrade() -> None:
    op.execute(DOWN)
