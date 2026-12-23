# 구조

## 한눈에 보기

```text
구매자(사람)        구매 에이전트            공급자            운영자
   │ 세션               │ 에이전트 키           │ 세션            │ 세션
   ▼                    ▼                      ▼                 ▼
┌──────────────────────────── api/ (FastAPI) ────────────────────────────┐
│ /v1/...  사람용     /agent/v1/...  에이전트용     /webhooks/portone      │
└──────────────┬─────────────────────────────────────────────────────────┘
               │                         mcp/server.py (stdio, 에이전트용 도구)
               ▼
┌──────────────────────────── services/ ─────────────────────────────────┐
│ accounts mandates pools approvals negotiation review                   │
│ payments refunds settlement reconcile safety latejoin reorder ledger   │
└───────┬───────────────────┬───────────────────────┬────────────────────┘
        ▼                   ▼                       ▼
   domain/ (순수 규칙)   agents/ (모델 인터페이스)   payments/ (결제 인터페이스)
   금액, 위임 검사,       오케스트레이터,            포트원 어댑터(공식 SDK)
   제안 판정, 가드레일    공급 에이전트, 가짜 모델    가짜 포트원 서버(127.0.0.1)
        │
        ▼
   PostgreSQL: 행 잠금, 제약 조건, 추가만 되는 테이블
```

## 단계별 책임

| 단계 | 하는 일 | 하지 않는 일 |
|---|---|---|
| `domain/` | 금액 계산, 위임 검사, 제안 판정. 순수 함수 | DB, 네트워크, 현재 시각 읽기 |
| `services/` | 트랜잭션, 잠금, 권한 확인, 상태 변경, 감사 기록 | HTTP의 모양(상태 코드, 헤더) |
| `api/`, `mcp/` | 인증, 입력 검증, 서비스 호출 | 규칙(같은 검사를 2곳에 두지 않는다) |
| `agents/` | 모델에게 물을 내용을 만들고, 답을 검증해 제안으로 바꾼다 | 제안을 받아들일지 정하기 |
| `payments/` | 결제사와 주고받기 | 우리 쪽 상태 정하기 |

## 제안과 집행의 분리가 코드에서 보이는 곳

| 제안하는 쪽 | 판정하는 규칙 | 집행을 결정하는 쪽 |
|---|---|---|
| 구매 에이전트의 참여 요청 | `domain/mandate.py`의 위임 검사 | 범위 안이면 위임장, 넘으면 주인의 승인 |
| 오케스트레이터의 역제안(모델) | `agents/orchestrator.py`의 범위 검사 | 통과하지 못하면 규칙이 낸 값 |
| 공급자의 제안 | `domain/guardrails.py` | 막히면 운영자의 검토(강한 차단은 풀 수 없음) |
| 조건 확정 | `domain/offer.py`의 후보 선택 | 운영자가 확정, 참여마다 위임 재검사 |
| 정기 구매의 결제 | 결제 직전의 위임 재검사 | 범위 안이면 빌링키, 넘으면 주인의 승인 |
| 대사의 복구 | 결제사 기록이 주문과 정확히 맞는가 | 맞으면 자동, 아니면 운영자 |

## 버전 사이의 연결

앞 버전의 코드는 뒤 버전의 모듈을 직접 불러오지 않습니다. 뒤 버전이 `moa.hooks`에 함수를 등록하고, 앞 버전은 등록된 것이 있으면 부릅니다. 그래서 뒤 버전의 파일을 지워도 앞 버전이 그대로 돌고, `make starter`가 버전별 출발 상태를 만들 수 있습니다.

| 훅 | 부르는 곳 | 등록하는 곳 | 하는 일 |
|---|---|---|---|
| `auth.token` | `api/deps.py` | v2 `approvals` | 에이전트 키를 행위자로 바꾼다 |
| `approvals.current_terms` | v2 `approvals` | v3 `negotiation` | 확정 단계의 승인이 가리키는 조건이 그대로인지 |
| `offer.gate`, `offer.judged` | v3 `negotiation` | v4 `review` | 제안 판정, 막힌 제안을 검토 대기함에 |
| `text.screen` | v3 `negotiation` | v4 `review` | 모델에 넣기 전에 바깥 글 걸러 내기 |
| `lock.guard`, `negotiation.after_run` | v3 `negotiation` | v4 `review` | 담합 신호가 열려 있으면 확정을 멈춘다 |
| `runtime.provider` | `runtime.py` | v5 `payments` | 설정에 따라 결제사를 만든다 |
| `payments.guard` | v5 `payments` | v6 `safety` | 긴급 정지 중이면 결제를 막는다 |
| `payments.paid`, `payments.cancel_seen` | v5 `payments` | v6 | 정산 항목 만들기, 우리가 모르는 취소 표시 |
| `pool.locked`, `order.placed`, `refunds.succeeded` | v3, v6 | v7 `latejoin` | 후발 참여 창 열기, 공급 단가 다시 맞추기 |
| `mcp.tools` | v2 `mcp/server.py` | v7 `latejoin`, v9 `notify` | 후발 참여 도구, 알림 읽기 도구 더하기 |
| `mail.send`, `web.cleanup` | v9 `notify`, `scheduler` | v8 `webaccounts` | 알림을 발송함에 넣기, 기한이 지난 세션과 메일 토큰 지우기 |

## 화면(v8)과 운영(v9)이 얹히는 방식

- **화면은 API의 손님입니다.** `web/`의 라우트는 폼을 받아 같은 프로세스의 JSON API를 요청자의 세션 토큰으로 부릅니다(`web/core.py`의 `call`). 권한 검사와 규칙은 API와 서비스에 그대로 있고, 화면은 새 규칙을 만들지 않습니다. API에 목록이 없는 화면만 `web/queries.py`의 읽기 전용 SQL을 쓰고, 그 SQL은 모두 조직 ID로 거릅니다.
- **세션은 표면마다 따로입니다.** `sessions.surface`가 `API`, `WEB`, `ADMIN` 가운데 하나이고, 운영자 화면은 쿠키 이름과 경로(`/admin`)도 다릅니다. 일반 화면의 세션을 운영자 쿠키 자리에 넣어도 통하지 않습니다.
- **알림은 감사 기록에서 만듭니다.** 앞 버전의 서비스는 이미 모든 일을 `audit_log`에 적으므로, `notify.pump`가 마지막으로 읽은 번호부터 읽어 알림으로 바꿉니다. 앞 버전의 코드를 고치지 않았고, 알림을 못 만든 채 죽어도 다음 실행이 이어서 만듭니다.
- **주기 작업은 바깥에서 부릅니다.** `moa tick`이 작업 8개를 차례로 돌리고 끝납니다. 웹 서버 안에 스레드를 두지 않습니다.

의존 방향은 `uv run python tools/make_starter.py check`가 검사하고, `verify`가 버전마다 출발 상태와 완성 상태를 만들어 테스트를 돌려 봅니다.

## 요청 1건이 지나는 길: 에이전트의 참여

1. `POST /agent/v1/pools/{id}/join` (에이전트 키)
2. `api/deps.py`: 키의 해시로 행위자를 찾고, 폐기 여부와 호출 수 제한을 확인
3. `services/approvals.join_or_ask`: 위임장 행 잠금 → 공동구매 행 잠금
4. `domain/mandate.check_mandate`: 상한 단가, 1회 한도, 월 한도(다른 공동구매 포함), 납기, 만료
5. `ALLOW`면 참여 확정과 수량 반영. `NEEDS_APPROVAL`이면 승인 대기와 승인 요청(조건의 지문 포함). `DENY`면 거절
6. 감사 기록과 에이전트 호출 기록을 같은 트랜잭션에 남김

## 요청 1건이 지나는 길: 결제창 결제

1. `POST /v1/participations/{id}/checkout` (사람): 결제 번호와 금액을 서버가 정해 `READY`로 저장
2. 브라우저: `PortOne.requestPayment(...)`. 가짜 모드에서는 가짜 포트원 서버의 모의 결제 페이지
3. `POST /v1/payments/{paymentId}/confirm`: 트랜잭션 밖에서 결제사에 조회
4. 트랜잭션: 공동구매 → 참여 → 결제 행 잠금. 금액과 상태가 맞으면 `PAID`, 원장에 받은 돈과 배분을 추가. 금액이 다르면 `MISMATCH`
5. 웹훅이 오면 서명을 검증하고 3번부터 같은 길을 탄다. 대사도 같은 길을 탄다

## 동시성

- 격리 수준은 READ COMMITTED, 필요한 행을 `FOR UPDATE`로 잠급니다.
- 잠금 순서는 한 방향입니다: 구독 → 위임장 → 공동구매 → 참여 → 결제 → 정산 항목, 환불.
- 바깥 서비스(결제사, 모델)를 부르는 동안에는 트랜잭션을 열어 두지 않습니다. 부르기 전에 「보냈다」를 적고 커밋합니다.
- 경쟁 조건 테스트는 스레드 여러 개를 같은 순간에 출발시킵니다(`tests/helpers.py`의 `run_together`).
