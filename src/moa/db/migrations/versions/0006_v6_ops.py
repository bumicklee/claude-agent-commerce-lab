"""v6: 환불, 분쟁, 출고, 정산, 대사, 긴급 정지"""

from alembic import op

revision = "0006"
down_revision = "0005"

UP = """
CREATE TABLE system_flags (
    name    text PRIMARY KEY,
    enabled boolean NOT NULL,
    reason  text NOT NULL DEFAULT '',
    set_by  text NOT NULL DEFAULT '',
    set_at  timestamptz NOT NULL
);

CREATE TABLE refunds (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    cancel_key         text NOT NULL UNIQUE,          -- 같은 환불을 2번 하지 않게 하는 이름
    payment_id         text NOT NULL REFERENCES payments(payment_id),
    participation_id   uuid NOT NULL REFERENCES participations(id),
    pool_id            uuid NOT NULL REFERENCES pools(id),
    kind               text NOT NULL CHECK (kind IN ('FULL', 'QUANTITY', 'AMOUNT')),
    quantity           integer CHECK (quantity IS NULL OR quantity > 0),
    amount             bigint NOT NULL CHECK (amount > 0),
    reason             text NOT NULL CHECK (reason <> ''),
    status             text NOT NULL CHECK (status IN ('REQUESTED', 'SUCCEEDED', 'FAILED', 'UNKNOWN')),
    failure            text NOT NULL DEFAULT '',
    provider_cancel_id text NOT NULL DEFAULT '',
    requested_by_kind  text NOT NULL,
    requested_by_id    text NOT NULL,
    created_at         timestamptz NOT NULL,
    updated_at         timestamptz NOT NULL
);
-- 결제 1건에 진행 중인 환불은 1개뿐이다. 초과 환불을 막는 장치 가운데 하나다.
CREATE UNIQUE INDEX refunds_one_in_flight ON refunds (payment_id) WHERE status IN ('REQUESTED', 'UNKNOWN');

CREATE TABLE disputes (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    participation_id uuid NOT NULL REFERENCES participations(id),
    pool_id          uuid NOT NULL REFERENCES pools(id),
    reason           text NOT NULL CHECK (reason <> ''),
    status           text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'REFUNDED', 'REJECTED')),
    opened_by        uuid NOT NULL REFERENCES users(id),
    opened_at        timestamptz NOT NULL,
    resolved_by      uuid REFERENCES users(id),
    resolved_at      timestamptz,
    resolution_note  text NOT NULL DEFAULT '',
    refund_id        uuid REFERENCES refunds(id)
);
CREATE UNIQUE INDEX disputes_one_open ON disputes (participation_id) WHERE status = 'OPEN';

CREATE TABLE shipments (
    pool_id     uuid PRIMARY KEY REFERENCES pools(id),
    carrier     text NOT NULL,
    tracking_no text NOT NULL,
    shipped_by  text NOT NULL,
    shipped_at  timestamptz NOT NULL
);

-- 참여마다 1줄씩 있는 정산 항목. 분쟁이 열리면 그 참여의 항목만 보류한다.
CREATE TABLE settlement_items (
    participation_id uuid PRIMARY KEY REFERENCES participations(id),
    pool_id          uuid NOT NULL REFERENCES pools(id),
    status           text NOT NULL CHECK (status IN ('PENDING', 'RELEASABLE', 'HELD', 'APPROVED', 'PAID', 'VOID')),
    hold_reason      text NOT NULL DEFAULT '',
    resume_status    text,                              -- 보류가 풀리면 돌아갈 상태
    payout_id        uuid,
    updated_at       timestamptz NOT NULL
);

CREATE TABLE payouts (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pool_id       uuid NOT NULL REFERENCES pools(id),
    seller_org_id uuid NOT NULL REFERENCES organizations(id),
    amount        bigint NOT NULL CHECK (amount > 0),
    status        text NOT NULL CHECK (status IN ('APPROVED', 'PAID', 'STOPPED')),
    approved_by   uuid NOT NULL REFERENCES users(id),
    approved_at   timestamptz NOT NULL,
    transfer_ref  text NOT NULL DEFAULT '',
    paid_by       uuid REFERENCES users(id),
    paid_at       timestamptz
);

CREATE TABLE recon_runs (
    id          bigserial PRIMARY KEY,
    started_at  timestamptz NOT NULL,
    finished_at timestamptz,
    checked     integer NOT NULL DEFAULT 0,
    found       integer NOT NULL DEFAULT 0,
    run_by      text NOT NULL
);

CREATE TABLE recon_anomalies (
    id         bigserial PRIMARY KEY,
    run_id     bigint NOT NULL REFERENCES recon_runs(id),
    code       text NOT NULL,
    payment_id text NOT NULL DEFAULT '',
    pool_id    uuid,
    detail     jsonb NOT NULL DEFAULT '{}',
    action     text NOT NULL CHECK (action IN ('RECOVERED', 'HELD', 'KILL_SWITCH', 'REPORTED')),
    status     text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'RESOLVED')),
    resolved_by uuid REFERENCES users(id),
    resolved_at timestamptz,
    note       text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL,
    UNIQUE (run_id, payment_id, code, pool_id)
);
CREATE INDEX recon_anomalies_open ON recon_anomalies (status, pool_id);
"""

DOWN = "DROP TABLE recon_anomalies, recon_runs, payouts, settlement_items, shipments, disputes, refunds, system_flags;"


def upgrade() -> None:
    op.execute(UP)


def downgrade() -> None:
    op.execute(DOWN)
