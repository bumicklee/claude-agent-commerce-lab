"""v3: 공급자 상품, 견적 요청, 제안 기록(추가만 가능), 판정, 확정 조건"""

from alembic import op

revision = "0003"
down_revision = "0002"

UP = """
CREATE TABLE seller_products (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    seller_org_id      uuid NOT NULL REFERENCES organizations(id),
    sku_id             uuid NOT NULL REFERENCES skus(id),
    list_unit_price    bigint NOT NULL CHECK (list_unit_price > 0),
    tiers              jsonb NOT NULL DEFAULT '[]',
    floor_unit_price   bigint NOT NULL CHECK (floor_unit_price > 0),
    stock_cap          integer NOT NULL CHECK (stock_cap > 0),
    min_moq            integer NOT NULL DEFAULT 1 CHECK (min_moq > 0),
    lead_time_days     integer NOT NULL CHECK (lead_time_days >= 0),
    shipping_fee_total bigint NOT NULL DEFAULT 0 CHECK (shipping_fee_total >= 0),
    concession_step    bigint NOT NULL DEFAULT 300 CHECK (concession_step >= 0),
    regions            text[] NOT NULL DEFAULT '{KR-11}',
    default_terms      jsonb NOT NULL DEFAULT '{}',
    reply_mode         text NOT NULL DEFAULT 'RULE' CHECK (reply_mode IN ('RULE', 'MODEL', 'MANUAL')),
    notes              text NOT NULL DEFAULT '',
    status             text NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'PAUSED')),
    created_at         timestamptz NOT NULL,
    UNIQUE (seller_org_id, sku_id),
    CHECK (floor_unit_price <= list_unit_price)
);

CREATE TABLE rfqs (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pool_id            uuid NOT NULL REFERENCES pools(id),
    seller_org_id      uuid NOT NULL REFERENCES organizations(id),
    seller_product_id  uuid NOT NULL REFERENCES seller_products(id),
    requested_quantity integer NOT NULL CHECK (requested_quantity > 0),
    status             text NOT NULL DEFAULT 'SENT' CHECK (status IN ('SENT', 'ANSWERED', 'ACCEPTED', 'DECLINED', 'EXPIRED', 'CLOSED')),
    created_at         timestamptz NOT NULL,
    updated_at         timestamptz NOT NULL,
    UNIQUE (pool_id, seller_org_id)
);

-- 제안 기록. 추가만 할 수 있다. 값에 제약을 걸지 않는다: 잘못된 제안도 증거로 남긴다.
CREATE TABLE negotiation_offers (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    seq                  bigserial UNIQUE,
    pool_id              uuid NOT NULL REFERENCES pools(id),
    rfq_id               uuid NOT NULL REFERENCES rfqs(id),
    seller_org_id        uuid NOT NULL REFERENCES organizations(id),
    round_number         integer NOT NULL,
    sender_type          text NOT NULL CHECK (sender_type IN ('ORCHESTRATOR', 'SELLER_AGENT', 'SELLER_HUMAN')),
    is_substitute        boolean NOT NULL DEFAULT false,
    substitute_sku_id    uuid REFERENCES skus(id),
    quoted_pack_quantity integer NOT NULL,
    min_moq              integer NOT NULL,
    unit_price           bigint NOT NULL,
    shipping_fee_total   bigint NOT NULL DEFAULT 0,
    lead_time_days       integer NOT NULL,
    terms_json           jsonb NOT NULL DEFAULT '{}',
    accepts              boolean NOT NULL DEFAULT false,
    rationale            text NOT NULL DEFAULT '',
    created_at           timestamptz NOT NULL
);
CREATE INDEX offers_by_pool ON negotiation_offers (pool_id, created_at);
CREATE TRIGGER negotiation_offers_append_only BEFORE UPDATE OR DELETE ON negotiation_offers
    FOR EACH ROW EXECUTE FUNCTION moa_forbid_change();

-- 판정 기록. 추가만 할 수 있다. 제안 1건의 유효한 판정은 가장 나중 것이다.
CREATE TABLE offer_verdicts (
    id            bigserial PRIMARY KEY,
    offer_id      uuid NOT NULL REFERENCES negotiation_offers(id),
    status        text NOT NULL CHECK (status IN ('PASSED', 'BLOCKED')),
    reason_codes  text[] NOT NULL DEFAULT '{}',
    require_human boolean NOT NULL DEFAULT false,
    engine        text NOT NULL,
    decided_by    uuid REFERENCES users(id),
    created_at    timestamptz NOT NULL
);
CREATE INDEX verdicts_by_offer ON offer_verdicts (offer_id, id);
CREATE TRIGGER offer_verdicts_append_only BEFORE UPDATE OR DELETE ON offer_verdicts
    FOR EACH ROW EXECUTE FUNCTION moa_forbid_change();

ALTER TABLE pools
    ADD COLUMN locked_offer_id uuid REFERENCES negotiation_offers(id),
    ADD COLUMN seller_org_id uuid REFERENCES organizations(id),
    ADD COLUMN buyer_unit_price bigint CHECK (buyer_unit_price > 0),
    ADD COLUMN seller_unit_price bigint CHECK (seller_unit_price > 0),
    ADD COLUMN offer_version bigint,
    ADD COLUMN locked_terms_fingerprint char(64),
    ADD COLUMN locked_at timestamptz,
    -- 공급자에게 주는 단가가 구매자가 내는 단가보다 클 수 없다(역마진 방지).
    ADD CONSTRAINT pools_no_negative_margin CHECK (seller_unit_price IS NULL OR seller_unit_price <= buyer_unit_price);
"""

DOWN = """
ALTER TABLE pools DROP CONSTRAINT pools_no_negative_margin,
    DROP COLUMN locked_offer_id, DROP COLUMN seller_org_id, DROP COLUMN buyer_unit_price, DROP COLUMN seller_unit_price,
    DROP COLUMN offer_version, DROP COLUMN locked_terms_fingerprint, DROP COLUMN locked_at;
DROP TABLE offer_verdicts, negotiation_offers, rfqs, seller_products CASCADE;
"""


def upgrade() -> None:
    op.execute(UP)


def downgrade() -> None:
    op.execute(DOWN)
