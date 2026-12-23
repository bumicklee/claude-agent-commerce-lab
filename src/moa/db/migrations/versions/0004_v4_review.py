"""v4: 검토 대기함"""

from alembic import op

revision = "0004"
down_revision = "0003"

UP = """
CREATE TABLE review_items (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind           text NOT NULL CHECK (kind IN ('OFFER_BLOCKED', 'SUBSTITUTE_OFFER', 'COLLUSION_SIGNAL', 'OUTSIDE_TEXT')),
    subject_key    text NOT NULL UNIQUE,   -- 같은 대상을 2번 올리지 않는다
    pool_id        uuid REFERENCES pools(id),
    offer_id       uuid REFERENCES negotiation_offers(id),
    sku_id         uuid REFERENCES skus(id),
    seller_org_ids uuid[] NOT NULL DEFAULT '{}',
    reason_codes   text[] NOT NULL DEFAULT '{}',
    detail         jsonb NOT NULL DEFAULT '{}',
    status         text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'RELEASED', 'UPHELD', 'DISMISSED', 'CONFIRMED')),
    decided_by     uuid REFERENCES users(id),
    decided_at     timestamptz,
    note           text NOT NULL DEFAULT '',
    created_at     timestamptz NOT NULL,
    CHECK (status = 'OPEN' OR (decided_by IS NOT NULL AND note <> ''))
);
CREATE INDEX review_items_open ON review_items (status, created_at);
"""

DOWN = "DROP TABLE review_items;"


def upgrade() -> None:
    op.execute(UP)


def downgrade() -> None:
    op.execute(DOWN)
