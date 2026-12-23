# 데이터 모델

테이블은 버전마다 마이그레이션 파일 1개로 생깁니다(`src/moa/db/migrations/versions/`). 금액은 모두 `bigint`(원), 시각은 `timestamptz`입니다.

## 테이블

| 버전 | 테이블 | 내용 |
|---|---|---|
| v1 | `organizations`, `users`, `sessions` | 조직(구매자, 공급자, 플랫폼), 사람, 세션(토큰은 해시) |
| v1 | `skus` | 표준 상품: 기준 단위, 포장 수량, 시세 |
| v1 | `mandates` | 위임장: 상한 단가, 1회 한도, 월 한도, 대체품 허용, 만료, 서명 해시 |
| v1 | `intents` | 구매 의도(자연어를 표준 상품으로 바꾼 결과와 근거) |
| v1 | `pools` | 공동구매: 가격 단계, 목표와 최대 수량, 마감, 상태. v3부터 확정 조건, v7부터 후발 참여 창 |
| v1 | `participations` | 참여: 수량, 상태, 경로(사람, 에이전트, 정기 구매) |
| v1 | `audit_log` | 감사 기록(추가만) |
| v2 | `agent_keys`, `agent_calls` | 에이전트 키(해시), 호출 기록 |
| v2 | `approval_requests` | 승인 요청: 단계(참여, 확정), 이유, 조건과 지문, 기한 |
| v3 | `seller_products` | 공급자의 단가표, 하한가, 재고 한도, 납기 |
| v3 | `rfqs` | 견적 요청 |
| v3 | `negotiation_offers`, `offer_verdicts` | 제안과 판정(추가만) |
| v4 | `review_items` | 검토 대기함: 막힌 제안, 바깥 글, 담합 신호 |
| v5 | `billing_keys` | 빌링키(암호화, 끝 4자리) |
| v5 | `payments` | 결제: 결제 번호, 경로, 금액, 상태, 취소 합계 |
| v5 | `webhook_events` | 받은 웹훅(중복 확인용) |
| v5 | `idempotency_keys` | 멱등 키와 저장된 응답 |
| v5 | `ledger_entries` | 원장(추가만) |
| v6 | `refunds`, `disputes` | 환불, 분쟁 |
| v6 | `shipments`, `settlement_items`, `payouts` | 출고, 참여별 정산 항목, 공급자 정산 |
| v6 | `recon_runs`, `recon_anomalies` | 대사 실행과 불일치 |
| v6 | `system_flags` | 긴급 정지 |
| v7 | `subscriptions`, `subscription_runs` | 정기 구매와 주기별 실행 기록 |

## 상태

```text
공동구매(pools)
  (DRAFT ─▶) OPEN ─▶ NEGOTIATING ─▶ LOCKED ─▶ ORDERED ─▶ FULFILLING ─▶ SETTLED
               └──────────┴────────────┴─▶ CANCELLED       OPEN ─▶ MERGED (다른 공동구매로 합침)

참여(participations)
  JOINED ─────────────▶ CONFIRMED ─▶ PAID ─▶ RECEIVED (수령 확인)
                                       └─▶ REFUNDED (전액 환불)
  PENDING_APPROVAL ─┬─▶ JOINED 또는 CONFIRMED (주인의 승인)
                    └─▶ EXCLUDED (거부, 기한 지남, 결제하지 않음)
  JOINED ─▶ WITHDRAWN (철회)

결제(payments)
  READY ─▶ REQUESTED ─┬─▶ PAID ─▶ PARTIAL_CANCELLED ─▶ CANCELLED
                      ├─▶ FAILED (다시 할 수 있음)
                      ├─▶ UNKNOWN (응답을 못 받음. 조회로 확정)
                      └─▶ MISMATCH (금액이나 상태가 주문과 다름. 사람이 정리)
```

## DB가 지키는 규칙

코드가 지키는 규칙을 DB가 한 번 더 지킵니다. 코드에 실수가 있어도 틀린 데이터가 저장되지 않게 하려는 것입니다.

| 규칙 | 장치 |
|---|---|
| 금액과 수량은 양수, 수수료율은 0~3000bps | CHECK |
| 공동구매의 수량은 최대 수량을 넘지 않는다 | CHECK |
| 상품 1개에 유효한 위임장은 1개 | 부분 유일 인덱스 |
| 조직 1개에 유효한 빌링키는 1개 | 부분 유일 인덱스 |
| 공동구매 1개에 조직의 참여는 1건(철회하고 다시 참여하면 같은 행을 쓴다) | 유일 키 |
| 참여 1건에 열린 분쟁은 1개, 조직과 상품에 살아 있는 정기 구매는 1개 | 부분 유일 인덱스 |
| 정기 구매의 같은 주기는 1번만 실행된다 | 유일 키 |
| 결제 1건에 진행 중인 환불은 1개 | 부분 유일 인덱스 |
| 환불 합계는 결제액을 넘지 않는다 | CHECK(`cancelled_amount BETWEEN 0 AND amount`) |
| 공급 단가는 구매 단가보다 높지 않다 | CHECK |
| 승인과 거부에는 결정한 사람이 있어야 한다 | CHECK |
| 참여 1건에 대기 중인 승인 요청은 1개 | 부분 유일 인덱스 |
| 감사 기록, 제안, 판정, 원장은 고치거나 지울 수 없다 | 트리거(UPDATE, DELETE 거절) |
| 원장의 같은 줄을 2번 적지 않는다 | 유일 키(`ref`) |
| 같은 웹훅을 2번 처리하지 않는다 | 기본 키(`webhook-id`) |

## 원장

`ledger_entries`의 줄은 6가지입니다.

| 종류 | 뜻 |
|---|---|
| `BUYER_CAPTURE` | 구매자에게 받은 돈 |
| `BUYER_REFUND` | 구매자에게 돌려준 돈 |
| `SELLER_PAYABLE` | 공급자에게 줄 돈(환불이나 단가 조정이면 음수 줄이 추가됨) |
| `PLATFORM_FEE` | 수수료 |
| `PLATFORM_SPREAD` | 후발 참여의 차익 |
| `SELLER_PAYOUT` | 공급자에게 보낸 돈의 기록 |

항등식: `BUYER_CAPTURE − BUYER_REFUND = SELLER_PAYABLE + PLATFORM_FEE + PLATFORM_SPREAD`. 공동구매 1개에서도, 서비스 전체에서도 성립해야 합니다. 깨지면 긴급 정지가 켜집니다.

줄마다 `ref`가 있습니다(예: `capture:{결제 번호}`, `refund:{환불 번호}`, `reprice:{공동구매}:{순번}:{참여}`). 같은 일을 2번 적으려 하면 2번째는 무시됩니다. 원장의 멱등은 이것으로 지킵니다.
