"""v2: 에이전트 키, 호출 기록, 승인 대기함"""

from alembic import op

revision = "0002"
down_revision = "0001"

UP = """
CREATE TABLE agent_keys (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id       uuid NOT NULL REFERENCES organizations(id),
    agent_kind   text NOT NULL CHECK (agent_kind IN ('BUYER_AGENT', 'SELLER_AGENT')),
    name         text NOT NULL,
    key_hash     char(64) NOT NULL UNIQUE,
    key_hint     text NOT NULL,
    created_by   uuid NOT NULL REFERENCES users(id),
    created_at   timestamptz NOT NULL,
    last_used_at timestamptz,
    revoked_at   timestamptz
);

CREATE TABLE agent_calls (
    id        bigserial PRIMARY KEY,
    at        timestamptz NOT NULL,
    key_id    uuid NOT NULL REFERENCES agent_keys(id),
    interface text NOT NULL CHECK (interface IN ('HTTP', 'MCP')),
    tool      text NOT NULL,
    outcome   text NOT NULL
);
CREATE INDEX agent_calls_by_key ON agent_calls (key_id, id);

CREATE TABLE approval_requests (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    buyer_org_id      uuid NOT NULL REFERENCES organizations(id),
    participation_id  uuid NOT NULL REFERENCES participations(id),
    stage             text NOT NULL CHECK (stage IN ('JOIN', 'LOCK')),
    reasons           text[] NOT NULL,
    terms             jsonb NOT NULL,
    terms_fingerprint char(64) NOT NULL,
    status            text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'EXPIRED')),
    requested_by_kind text NOT NULL,
    requested_by_id   text NOT NULL,
    decided_by        uuid REFERENCES users(id),
    decided_at        timestamptz,
    note              text NOT NULL DEFAULT '',
    created_at        timestamptz NOT NULL,
    expires_at        timestamptz NOT NULL,
    -- 승인과 거부는 사람의 계정으로만 기록된다.
    CHECK (status NOT IN ('APPROVED', 'REJECTED') OR decided_by IS NOT NULL)
);
-- 참여 1건에 열려 있는 승인 요청은 1개뿐이다.
CREATE UNIQUE INDEX approval_one_pending ON approval_requests (participation_id) WHERE status = 'PENDING';
"""

DOWN = "DROP TABLE approval_requests, agent_calls, agent_keys CASCADE;"


def upgrade() -> None:
    op.execute(UP)


def downgrade() -> None:
    op.execute(DOWN)
