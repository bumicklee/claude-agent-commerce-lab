-- 읽기 전용 역할(2부 2-10). 에이전트가 MCP로 DB를 볼 때 이 역할로만 접속하게 한다.
--   psql postgresql://moa@127.0.0.1:54329/moa -f tools/readonly_role.sql
-- 실습용 DB에서만 돌린다. 비밀번호가 없는 역할이므로(로컬 trust 접속) 운영 DB에는 그대로 쓰지 않는다.
--
-- 읽기 전용을 보장하는 장치는 3가지다.
--   1) SELECT 권한만 준다.
--   2) 이 역할의 트랜잭션을 처음부터 읽기 전용으로 연다.
--   3) 민감한 표는 SELECT도 주지 않는다(세션, 메일 토큰, 빌링키, 에이전트 키, 발송함, 로그인 시도).

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'moa_readonly') THEN
        CREATE ROLE moa_readonly LOGIN;
    END IF;
END $$;

ALTER ROLE moa_readonly SET default_transaction_read_only = on;
ALTER ROLE moa_readonly SET statement_timeout = '5s';

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM moa_readonly;
GRANT USAGE ON SCHEMA public TO moa_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO moa_readonly;

-- 버전에 따라 없는 표가 있다. 있는 것만 막는다.
DO $$
DECLARE
    name text;
BEGIN
    FOREACH name IN ARRAY ARRAY['sessions', 'email_tokens', 'billing_keys', 'agent_keys', 'outbox_mail', 'login_attempts', 'idempotency_keys', 'webhook_events']
    LOOP
        IF to_regclass('public.' || name) IS NOT NULL THEN
            EXECUTE format('REVOKE ALL ON TABLE public.%I FROM moa_readonly', name);
        END IF;
    END LOOP;
END $$;

-- 확인: 아래 2줄은 모두 실패해야 한다.
--   psql postgresql://moa_readonly@127.0.0.1:54329/moa -c "UPDATE pools SET status = 'CANCELLED'"
--   psql postgresql://moa_readonly@127.0.0.1:54329/moa -c "SELECT * FROM sessions"
