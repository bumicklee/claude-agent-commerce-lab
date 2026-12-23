# v7 스펙: 후발 참여와 차익, 정기 재주문

상태: 구현됨

## 목표

조건이 확정된 뒤에도 재고가 남으면 48시간 동안 같은 값으로 참여를 받습니다. 물량이 늘어 공급 단가가 내려가면 그 차이는 플랫폼의 차익으로 원장에 남습니다. 정기 구매를 신청한 구매자는 주기마다 사람 손 없이 다음 공동구매에 참여하고, 위임 범위 안이면 빌링키로 결제됩니다.

## 수용 기준

| # | 기준 | 테스트 |
|---|---|---|
| T1 | 확정하면 후발 참여 창이 48시간 열린다. 목록에는 구매 단가와 남은 수량만 보이고 재고 한도 자체는 보이지 않는다 | `test_lock_opens_the_late_join_window` |
| T2 | 늦게 온 참여자도 먼저 온 참여자와 같은 값을 낸다. 참여할 때 차익에 관한 안내 문구를 보여 준다 | `test_late_joiner_pays_the_same_price_*` |
| T3 | 수량이 공급자의 다음 가격 단계에 닿으면 공급 단가만 내려가고, 이미 결제된 참여의 배분도 다시 맞춘다. 닿지 않으면 그대로다 | `test_late_joiner_pays_the_same_price_*`, `test_small_late_join_*` |
| T4 | 공급 단가는 하한가 아래로, 확정 단가 위로 가지 않는다. DB의 CHECK가 공급 단가 ≤ 구매 단가를 지킨다 | `test_supplier_price_never_goes_below_floor_or_above_locked` |
| T5 | 재고 한도를 넘는 후발 참여는 거절한다. 동시에 와도 넘지 않는다 | `test_stock_cap_is_enforced`, `test_concurrent_late_joins_never_exceed_stock_cap` |
| T6 | 후발 참여도 위임 검사를 받는다: 범위 안은 결제 대기, 넘으면 승인 대기(수량은 잡아 둠), 위임장이 없으면 거절. 창이 닫히면 받지 않는다 | `test_late_join_rules` |
| T7 | 주문 전에 환불로 수량이 줄면 공급 단가가 되돌아간다. 주문 뒤에는 단가가 바뀌지 않는다 | `test_refund_before_order_moves_the_price_back`, `test_operator_can_close_the_window_and_order_freezes_the_price` |
| T8 | 차익은 환불과 정산을 거쳐도 원장의 항등식 안에 있다 | `test_spread_survives_refunds_and_settlement` |
| T9 | 에이전트도 HTTP와 MCP로 후발 참여를 할 수 있다. 결제와 승인 도구는 여전히 없다 | `test_api_and_agent_late_join`, `test_mcp_has_late_join_tools_*` |
| U1 | 정기 구매는 사람인 소유자가, 유효한 위임장과 빌링키가 있을 때만 신청한다. 주기는 7~180일 | `test_subscription_needs_owner_mandate_and_billing_key` |
| U2 | 주기가 되면 모집 중인 공동구매에 참여하고, 없으면 직전 조건으로 새로 연다. 조건이 확정되면 빌링키로 결제한다. 2번째 주기까지 사람 손 없이 돈다 | `test_two_cycles_run_without_a_human` |
| U3 | 건너뛰기와 멈춤은 에이전트도 할 수 있고, 다시 시작과 해지는 사람만 한다 | `test_skip_pause_resume_cancel` |
| U4 | 위임장이 철회되면 정기 구매가 멈춘다. 참여 뒤에 철회되면 결제하지 않는다 | `test_revoked_mandate_pauses_the_subscription`, `test_mandate_revoked_after_join_stops_the_charge` |
| U5 | 위임 범위를 넘는 주기는 주인의 승인을 기다린다 | `test_over_mandate_cycle_waits_for_the_owner` |
| U6 | 카드가 거절되면 3번까지 다시 시도하고 멈춘다 | `test_declined_card_is_retried_up_to_three_times` |
| U7 | 실행기가 동시에 여러 개 돌아도 한 주기는 1번만 실행된다 | `test_concurrent_schedulers_run_a_cycle_once` |

## 하지 않는 것

- 후발 참여자에게 더 싼 값을 주기, 먼저 온 참여자에게 차액 돌려주기. 사업 결정에 따라 바꿀 수 있는 부분이라 `docs/adr/0006`에 적어 둡니다.
- 실행기를 스스로 띄우기. `POST /v1/reorder/run`을 운영 환경의 스케줄러가 주기적으로 부릅니다.
- 정기 구매의 수량 자동 조절, 소비량 예측.

## 결정

- **차익은 숨기지 않습니다.** 참여할 때 안내 문구를 보여 주고, 원장에 `PLATFORM_SPREAD`로 따로 적고, 운영자가 공동구매별로 볼 수 있습니다. 약관 고지와 표시 방법은 출시 전에 전문가 확인이 필요합니다(법률 자문이 아닙니다).
- **구매 단가는 확정 뒤 바뀌지 않습니다.** 바뀌는 것은 공급 단가뿐이라, 구매자의 승인과 결제 금액은 그대로 유효합니다.
- **단가를 다시 맞출 때는 새 줄을 추가합니다**(`ledger.align`). 이미 적힌 배분을 고치지 않습니다.
- **주문 시점에 단가를 얼립니다.** 주문 수량으로 마지막으로 맞춘 뒤에는 환불이 있어도 공급 단가가 바뀌지 않습니다. 공급자가 그 수량으로 생산을 시작했기 때문입니다.
- **정기 구매의 결제는 v5의 빌링키 경로를 그대로 씁니다.** 결제 직전에 위임을 다시 검사하므로, 구독을 신청했다는 이유로 한도를 넘는 결제가 나가지 않습니다.
- **실행기는 `FOR UPDATE SKIP LOCKED`로 구독을 1건씩 잡습니다.** 여러 개가 동시에 돌아도 같은 구독을 2번 실행하지 않습니다.

## 열린 질문

- 후발 참여 기간(48시간)과 차익의 귀속은 강사가 정할 사업 결정입니다.
