# v6 스펙: 취소, 분쟁, 정산, 대사, 긴급 정지

상태: 구현됨

## 목표

돈이 되돌아가는 경로와 공급자에게 나가는 경로를 만듭니다. 환불은 결제액을 넘을 수 없고, 정산은 받은 물건의 몫만 나갑니다. 대사가 우리 원장과 결제사의 기록을 맞춰 보고, 스스로 고쳐도 되는 것만 고칩니다. 원장의 항등식이 깨지면 돈이 움직이는 일을 모두 멈춥니다.

## 수용 기준

| # | 기준 | 테스트 |
|---|---|---|
| F1 | 환불 3종류: 전액, 수량, 금액. 수량 환불은 배분을 다시 계산하고, 금액 환불은 공급자 몫에서 나온다 | `test_full_refund_before_order`, `test_quantity_refund_*`, `test_amount_refund_*` |
| F2 | 환불 합계는 결제액을 넘을 수 없다. 코드, DB의 CHECK, 결제사의 취소 가능 금액 3곳에서 막는다 | `test_over_refund_is_blocked` |
| F3 | 같은 취소 키로 2번 요청하면 1번만 환불된다. 동시에 와도 같다 | `test_refund_is_idempotent_by_cancel_key`, `test_same_cancel_key_at_the_same_time_*` |
| F4 | 동시에 다른 환불 2건이 와도 합계가 결제액을 넘지 않는다 | `test_concurrent_refunds_cannot_exceed_the_payment` |
| F5 | 결제사가 거절하면 아무것도 바뀌지 않는다. 응답을 못 받으면 조회로 확정한다 | `test_refund_rejected_by_provider_*`, `test_refund_timeout_is_resolved_by_lookup` |
| F6 | 구매자는 주문 전까지 자기 참여를 전액 환불할 수 있다. 그 뒤와 부분 환불은 운영자만 | `test_who_can_refund` |
| F7 | 확정 뒤에 공동구매를 취소하면 모든 결제를 환불한다 | `test_cancel_locked_pool_refunds_everyone` |
| O1 | 주문할 때 결제하지 않은 참여는 제외한다. 결제된 수량이 최소 주문 수량보다 적으면 멈추고 사람이 정한다 | `test_order_excludes_unpaid_and_checks_moq`, `test_order_stops_below_moq_unless_forced` |
| O2 | 결과를 모르거나 금액이 맞지 않는 결제가 있으면 주문하지 않는다 | `test_order_waits_for_unknown_payments` |
| O3 | 출고는 그 공급자만 등록한다. 수령 확인은 구매자 쪽 사람만 한다 | `test_shipping_and_receipt_rules` |
| S1 | 정산은 수령이 확인된 참여의 공급자 몫만 나간다. 출고 뒤 7일이 지나면 자동으로 확인된 것으로 본다 | `test_settlement_pays_only_received_items`, `test_auto_release_after_seven_days` |
| S2 | 분쟁이 열린 참여만 정산이 보류된다. 결과는 기각, 일부 환불, 전액 환불 | `test_dispute_holds_only_that_participation`, `test_dispute_outcomes_*` |
| S3 | 정산이 나간 뒤에는 분쟁과 환불을 이 경로로 받지 않는다 | `test_dispute_after_payout_is_refused_and_refund_too` |
| S4 | 정산을 승인한 뒤 금액이 바뀌었으면 송금 기록을 남길 수 없다 | `test_payout_amount_changed_after_approval_is_stopped` |
| C1 | 대사: 불일치 7가지를 찾고 정해진 처리를 한다(아래 표) | `test_rec01_*` ~ `test_rec07_*`, `test_clean_books_have_no_anomalies` |
| C2 | 금액이 맞지 않는 결제는 운영자가 결제사의 금액을 모두 돌려주고 닫는다. 닫은 건은 다시 잡지 않는다 | `test_mismatch_is_cleared_by_returning_the_money` |
| K1 | 긴급 정지를 켜면 결제, 환불, 정산이 모두 멈춘다. 항등식이 맞을 때만 끌 수 있다 | `test_kill_switch_stops_money` |
| K2 | 정산 승인이나 대사에서 항등식이 깨진 것을 발견하면 스스로 긴급 정지를 켠다 | `test_approval_with_broken_identity_trips_the_kill_switch`, `test_rec06_and_rec07_*` |

### 대사의 불일치와 처리

| 코드 | 불일치 | 처리 |
|---|---|---|
| REC-01 | 결제사는 결제 완료, 우리는 아직 아님(웹훅 유실) | 조회 결과로 복구 |
| REC-02 | 우리는 결과를 모름, 결제사에는 결제 없음 | 다시 결제할 수 있게 되돌림 |
| REC-03 | 금액이 다름 | 고치지 않음. 정산 보류 |
| REC-04 | 우리는 결제 완료, 결제사에는 없음 | 고치지 않음. 정산 보류 |
| REC-05 | 취소 금액이 다름 | 결과를 모르던 환불이면 복구, 아니면 보류 |
| REC-06 | 결제 행과 원장의 합이 다름 | 고치지 않음. 정산 보류 |
| REC-07 | 원장의 항등식이 깨짐 | 긴급 정지 |

## 하지 않는 것

- 실제 송금. 정산은 「운영자가 승인하고, 은행에서 보낸 뒤, 송금 번호를 기록한다」까지입니다. 지급 대행 API 연동은 범위 밖입니다.
- 배송 추적 연동, 반품 물류.
- 세금계산서. `docs/launch-checklist.md`의 사람이 할 일에 있습니다.

## 결정

- **스스로 고치는 것과 사람에게 넘기는 것을 나눴습니다.** 결제사의 기록이 우리 주문과 정확히 맞을 때만 스스로 복구합니다. 금액이 다르거나 한쪽에만 있으면 손대지 않고 그 몫의 정산을 보류합니다.
- **환불의 주인은 결제 1건에 진행 중인 환불 1개**(DB의 부분 유일 인덱스)입니다. 동시에 2건이 오면 1건만 결제사로 갑니다.
- **금액 환불은 공급자 몫에서 먼저 뺍니다.** 품질 문제의 보상이기 때문입니다. 공급자 몫이 모자라면 수수료, 차익 순서로 줄입니다. 계약에 따라 바꿔야 하는 규칙입니다.
- **긴급 정지는 켜기는 쉽고 끄기는 어렵게.** 끄려면 항등식이 맞아야 하고 사람이 이유를 적어야 합니다. 원장의 수동 조정은 긴급 정지 중에만 됩니다.
- **실패를 기록한 채로 실패를 알려야 하는 곳은 예외를 던지지 않고 `{"error": ...}`를 돌려줍니다.** 예외를 던지면 같은 트랜잭션의 기록(긴급 정지 켜기)까지 되돌아가기 때문입니다.

## 열린 질문

- 정산 주기(건별, 주별), 정산 보류 기간(7일)은 공급자와의 계약으로 정해야 합니다.
