"""v1: 조직, 사용자, 상품, 위임장, 구매 의도, 풀, 참여, 감사 기록"""

from alembic import op

revision = "0001"
down_revision = None

UP = """
CREATE FUNCTION moa_forbid_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '% 테이블은 추가만 할 수 있습니다(% 금지)', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$ LANGUAGE plpgsql;

CREATE TABLE organizations (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind        text NOT NULL CHECK (kind IN ('BUYER', 'SELLER', 'PLATFORM')),
    name        text NOT NULL CHECK (length(btrim(name)) > 0),
    biz_no      text,
    region      text NOT NULL DEFAULT 'KR-11',
    created_at  timestamptz NOT NULL
);

CREATE TABLE users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id        uuid NOT NULL REFERENCES organizations(id),
    email         text NOT NULL UNIQUE CHECK (email = lower(email)),
    password_hash text NOT NULL,
    role          text NOT NULL CHECK (role IN ('OWNER', 'MEMBER')),
    display_name  text NOT NULL DEFAULT '',
    created_at    timestamptz NOT NULL
);

CREATE TABLE sessions (
    token_hash  char(64) PRIMARY KEY,
    user_id     uuid NOT NULL REFERENCES users(id),
    csrf_token  text NOT NULL,
    created_at  timestamptz NOT NULL,
    expires_at  timestamptz NOT NULL
);

CREATE TABLE skus (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    code                 text NOT NULL UNIQUE,
    name                 text NOT NULL,
    kind                 text NOT NULL,
    base_unit            text NOT NULL CHECK (base_unit IN ('ea', 'g')),
    pack_quantity        integer NOT NULL CHECK (pack_quantity > 0),
    reference_unit_price bigint NOT NULL CHECK (reference_unit_price > 0),
    aliases              text[] NOT NULL DEFAULT '{}',
    description          text NOT NULL DEFAULT '',
    created_at           timestamptz NOT NULL
);

CREATE TABLE mandates (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    buyer_org_id       uuid NOT NULL REFERENCES organizations(id),
    sku_id             uuid NOT NULL REFERENCES skus(id),
    max_unit_price     bigint NOT NULL CHECK (max_unit_price > 0),
    max_order_amount   bigint NOT NULL,
    monthly_limit      bigint NOT NULL,
    allow_substitute   boolean NOT NULL DEFAULT false,
    auto_approve       boolean NOT NULL DEFAULT true,
    max_lead_time_days integer NOT NULL DEFAULT 14 CHECK (max_lead_time_days BETWEEN 1 AND 365),
    expires_at         timestamptz,
    status             text NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'REVOKED')),
    terms_hash         char(64) NOT NULL,
    signed_by          uuid NOT NULL REFERENCES users(id),
    signed_at          timestamptz NOT NULL,
    revoked_at         timestamptz,
    CHECK (max_order_amount >= max_unit_price),
    CHECK (monthly_limit >= max_order_amount)
);
-- 조직과 상품마다 살아 있는 위임장은 1개뿐이다.
CREATE UNIQUE INDEX mandates_one_active ON mandates (buyer_org_id, sku_id) WHERE status = 'ACTIVE';

CREATE TABLE intents (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    buyer_org_id   uuid NOT NULL REFERENCES organizations(id),
    sku_id         uuid NOT NULL REFERENCES skus(id),
    quantity       integer NOT NULL CHECK (quantity > 0),
    max_unit_price bigint NOT NULL CHECK (max_unit_price > 0),
    needed_by      date,
    cycle_days     integer CHECK (cycle_days > 0),
    raw_text       text NOT NULL DEFAULT '',
    mapping        jsonb NOT NULL DEFAULT '{}',
    status         text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'MATCHED', 'CLOSED')),
    created_at     timestamptz NOT NULL
);

CREATE TABLE pools (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    sku_id             uuid NOT NULL REFERENCES skus(id),
    region             text NOT NULL,
    status             text NOT NULL DEFAULT 'DRAFT' CHECK (status IN
                         ('DRAFT', 'OPEN', 'NEGOTIATING', 'LOCKED', 'ORDERED', 'FULFILLING', 'SETTLED', 'MERGED', 'CANCELLED')),
    list_unit_price    bigint NOT NULL CHECK (list_unit_price > 0),
    tiers              jsonb NOT NULL DEFAULT '[]',
    target_quantity    integer NOT NULL CHECK (target_quantity > 0),
    max_quantity       integer,
    current_quantity   integer NOT NULL DEFAULT 0 CHECK (current_quantity >= 0),
    deadline_at        timestamptz NOT NULL,
    max_lead_time_days integer NOT NULL DEFAULT 14,
    extended_count     integer NOT NULL DEFAULT 0,
    merged_into        uuid REFERENCES pools(id),
    created_at         timestamptz NOT NULL,
    updated_at         timestamptz NOT NULL,
    CHECK (max_quantity IS NULL OR max_quantity >= target_quantity),
    -- 재고 한도를 넘는 참여는 코드가 놓쳐도 DB가 막는다.
    CHECK (max_quantity IS NULL OR current_quantity <= max_quantity)
);
CREATE INDEX pools_by_status ON pools (status, sku_id, region);

CREATE TABLE participations (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pool_id              uuid NOT NULL REFERENCES pools(id),
    buyer_org_id         uuid NOT NULL REFERENCES organizations(id),
    mandate_id           uuid NOT NULL REFERENCES mandates(id),
    quantity             integer NOT NULL CHECK (quantity > 0),
    committed_unit_price bigint NOT NULL CHECK (committed_unit_price > 0),
    status               text NOT NULL CHECK (status IN
                           ('JOINED', 'PENDING_APPROVAL', 'CONFIRMED', 'PAID', 'RECEIVED',
                            'WITHDRAWN', 'EXCLUDED', 'REFUNDED')),
    joined_via           text NOT NULL CHECK (joined_via IN ('USER', 'AGENT', 'REORDER')),
    created_at           timestamptz NOT NULL,
    updated_at           timestamptz NOT NULL,
    UNIQUE (pool_id, buyer_org_id)
);
CREATE INDEX participations_by_mandate ON participations (mandate_id, created_at);

CREATE TABLE audit_log (
    id          bigserial PRIMARY KEY,
    at          timestamptz NOT NULL,
    actor_kind  text NOT NULL,
    actor_id    text NOT NULL,
    org_id      uuid,
    action      text NOT NULL,
    target_kind text NOT NULL,
    target_id   text NOT NULL,
    detail      jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX audit_by_target ON audit_log (target_kind, target_id, id);
CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION moa_forbid_change();
"""

DOWN = """
DROP TABLE audit_log, participations, pools, intents, mandates, skus, sessions, users, organizations CASCADE;
DROP FUNCTION moa_forbid_change();
"""


def upgrade() -> None:
    op.execute(UP)


def downgrade() -> None:
    op.execute(DOWN)
