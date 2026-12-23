"""v8: 화면에 필요한 것. 이메일 확인, 비밀번호 재설정, 로그인 시도, 발송함, 문의"""

from alembic import op

revision = "0008"
down_revision = "0007"

UP = """
ALTER TABLE users ADD COLUMN email_verified_at timestamptz;
ALTER TABLE sessions ADD COLUMN surface text NOT NULL DEFAULT 'API' CHECK (surface IN ('API', 'WEB', 'ADMIN'));

CREATE TABLE email_tokens (
    token_hash char(64) PRIMARY KEY,              -- 원문은 메일에만 있다
    user_id    uuid NOT NULL REFERENCES users(id),
    purpose    text NOT NULL CHECK (purpose IN ('VERIFY', 'RESET')),
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    used_at    timestamptz
);
CREATE INDEX email_tokens_by_user ON email_tokens (user_id, purpose);

CREATE TABLE login_attempts (
    id      bigserial PRIMARY KEY,
    key     char(64) NOT NULL,                    -- 이메일과 접속 주소를 묶은 해시
    at      timestamptz NOT NULL,
    ok      boolean NOT NULL
);
CREATE INDEX login_attempts_by_key ON login_attempts (key, at);

-- 메일은 실제로 보내지 않는다. 여기에 쌓고 운영자 화면에서 본다.
CREATE TABLE outbox_mail (
    id         bigserial PRIMARY KEY,
    to_email   text NOT NULL,
    kind       text NOT NULL,
    subject    text NOT NULL,
    body       text NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE INDEX outbox_mail_by_to ON outbox_mail (to_email, id);

CREATE TABLE inquiries (
    id          bigserial PRIMARY KEY,
    email       text NOT NULL,
    name        text NOT NULL DEFAULT '',
    topic       text NOT NULL,
    message     text NOT NULL CHECK (length(message) BETWEEN 1 AND 4000),
    status      text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'ANSWERED', 'CLOSED')),
    answer      text NOT NULL DEFAULT '',
    answered_by uuid REFERENCES users(id),
    answered_at timestamptz,
    created_at  timestamptz NOT NULL
);
"""

DOWN = """
DROP TABLE inquiries, outbox_mail, login_attempts, email_tokens;
ALTER TABLE sessions DROP COLUMN surface;
ALTER TABLE users DROP COLUMN email_verified_at;
"""


def upgrade() -> None:
    op.execute(UP)


def downgrade() -> None:
    op.execute(DOWN)
