"""v5: 결제, 빌링키, 웹훅 수신 기록, 멱등성 키, 원장"""

from alembic import op

revision = "0005"
down_revision = "0004"

UP = """
-- 정기 구매용 결제 수단. 빌링키 원문은 저장하지 않고 암호문만 둔다.
CREATE TABLE billing_keys (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    buyer_org_id uuid NOT NULL REFERENCES organizations(id),
    key_cipher   text NOT NULL,
    key_hint     text NOT NULL,
    status       text NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'DELETED')),
    created_by   uuid NOT NULL REFERENCES users(id),
    created_at   timestamptz NOT NULL,
    deleted_at   timestamptz
);
CREATE UNIQUE INDEX billing_keys_one_active ON billing_keys (buyer_org_id) WHERE status = 'ACTIVE';

CREATE TABLE payments (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    payment_id       text NOT NULL UNIQUE,              -- 결제사에 보내는 번호. 참여 ID와 확정 조건의 버전으로 정한다
    participation_id uuid NOT NULL UNIQUE REFERENCES participations(id),
    pool_id          uuid NOT NULL REFERENCES pools(id),
    buyer_org_id     uuid NOT NULL REFERENCES organizations(id),
    path             text NOT NULL CHECK (path IN ('CHECKOUT', 'BILLING_KEY')),
    amount           bigint NOT NULL CHECK (amount > 0),
    fee_bps          integer NOT NULL CHECK (fee_bps BETWEEN 0 AND 3000),
    status           text NOT NULL CHECK (status IN ('READY', 'REQUESTED', 'PAID', 'FAILED', 'UNKNOWN', 'MISMATCH', 'PARTIAL_CANCELLED', 'CANCELLED')),
    cancelled_amount bigint NOT NULL DEFAULT 0,
    provider_tx_id   text NOT NULL DEFAULT '',
    order_name       text NOT NULL,
    failure          text NOT NULL DEFAULT '',
    attempts         integer NOT NULL DEFAULT 0,
    created_at       timestamptz NOT NULL,
    updated_at       timestamptz NOT NULL,
    paid_at          timestamptz,
    CHECK (cancelled_amount BETWEEN 0 AND amount)       -- 결제액보다 많이 환불할 수 없다
);
CREATE INDEX payments_by_pool ON payments (pool_id, status);

-- 받은 웹훅. webhook-id로 중복을 거른다.
CREATE TABLE webhook_events (
    webhook_id  text PRIMARY KEY,
    type        text NOT NULL,
    payment_id  text NOT NULL DEFAULT '',
    outcome     text NOT NULL DEFAULT 'RECEIVED',
    received_at timestamptz NOT NULL
);

CREATE TABLE idempotency_keys (
    scope        text NOT NULL,
    key          text NOT NULL,
    request_hash char(64) NOT NULL,
    status       text NOT NULL CHECK (status IN ('IN_PROGRESS', 'DONE')),
    status_code  integer,
    response     jsonb,
    created_at   timestamptz NOT NULL,
    PRIMARY KEY (scope, key)
);

-- 원장. 추가만 할 수 있다. 고칠 일이 생기면 반대 방향의 줄을 새로 쓴다.
CREATE TABLE ledger_entries (
    id               bigserial PRIMARY KEY,
    ref              text NOT NULL UNIQUE,              -- 같은 일을 2번 적지 않게 하는 이름
    pool_id          uuid NOT NULL REFERENCES pools(id),
    participation_id uuid REFERENCES participations(id),
    payment_id       text,
    entry_type       text NOT NULL CHECK (entry_type IN
                       ('BUYER_CAPTURE', 'BUYER_REFUND', 'SELLER_PAYABLE', 'PLATFORM_FEE', 'PLATFORM_SPREAD', 'SELLER_PAYOUT')),
    amount           bigint NOT NULL CHECK (amount <> 0),
    memo             text NOT NULL DEFAULT '',
    created_at       timestamptz NOT NULL
);
CREATE INDEX ledger_by_pool ON ledger_entries (pool_id, entry_type);
CREATE INDEX ledger_by_participation ON ledger_entries (participation_id);
CREATE TRIGGER ledger_entries_append_only BEFORE UPDATE OR DELETE ON ledger_entries
    FOR EACH ROW EXECUTE FUNCTION moa_forbid_change();
"""

DOWN = "DROP TABLE ledger_entries, idempotency_keys, webhook_events, payments, billing_keys;"


def upgrade() -> None:
    op.execute(UP)


def downgrade() -> None:
    op.execute(DOWN)
