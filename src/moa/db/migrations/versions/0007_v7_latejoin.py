"""v7: 후발 참여(확정 뒤 참여)와 정기 재주문"""

from alembic import op

revision = "0007"
down_revision = "0006"

UP = """
ALTER TABLE pools
    ADD COLUMN locked_quantity integer,              -- 확정한 때의 수량
    ADD COLUMN locked_seller_unit_price bigint,      -- 확정한 때의 공급 단가. 공급 단가는 이 값보다 오르지 않는다
    ADD COLUMN late_join_until timestamptz,          -- 이 시각까지 후발 참여를 받는다
    ADD COLUMN reprice_seq integer NOT NULL DEFAULT 0;

CREATE TABLE subscriptions (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    buyer_org_id  uuid NOT NULL REFERENCES organizations(id),
    sku_id        uuid NOT NULL REFERENCES skus(id),
    region        text NOT NULL DEFAULT 'KR-11',
    quantity      integer NOT NULL CHECK (quantity > 0),
    interval_days integer NOT NULL CHECK (interval_days BETWEEN 7 AND 180),
    next_run_at   timestamptz NOT NULL,
    cycle_no      integer NOT NULL DEFAULT 0,
    skip_next     boolean NOT NULL DEFAULT false,
    status        text NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'PAUSED', 'CANCELLED')),
    pause_reason  text NOT NULL DEFAULT '',
    created_by    uuid NOT NULL REFERENCES users(id),
    created_at    timestamptz NOT NULL,
    updated_at    timestamptz NOT NULL
);
CREATE UNIQUE INDEX subscriptions_one_live ON subscriptions (buyer_org_id, sku_id) WHERE status <> 'CANCELLED';

CREATE TABLE subscription_runs (
    id               bigserial PRIMARY KEY,
    subscription_id  uuid NOT NULL REFERENCES subscriptions(id),
    cycle_no         integer NOT NULL,
    pool_id          uuid REFERENCES pools(id),
    participation_id uuid REFERENCES participations(id),
    outcome          text NOT NULL,
    created_at       timestamptz NOT NULL,
    UNIQUE (subscription_id, cycle_no)               -- 같은 주기를 2번 돌리지 않는다
);
"""

DOWN = """
DROP TABLE subscription_runs, subscriptions;
ALTER TABLE pools DROP COLUMN locked_quantity, DROP COLUMN locked_seller_unit_price, DROP COLUMN late_join_until, DROP COLUMN reprice_seq;
"""


def upgrade() -> None:
    op.execute(UP)


def downgrade() -> None:
    op.execute(DOWN)
