# v5 스펙: 결제(포트원 V2)

상태: 구현됨. 실제 포트원 서버로는 확인하지 않음(아래 「확인하지 못한 것」)

## 목표

조건이 확정된 참여자가 결제창에서 결제하고, 서버가 결제사에 조회해 금액과 상태를 확인한 뒤에만 결제 완료로 칩니다. 정기 구매는 등록한 빌링키로 서버가 결제합니다. 웹훅이 중복되거나 순서가 뒤바뀌거나 사라져도, 응답을 못 받아도, 돈은 1번만 움직이고 원장은 맞습니다.

## 결제 경로 2개

| 경로 | 언제 | 흐름 |
|---|---|---|
| 결제창(`CHECKOUT`) | 1회 공동구매. 기본 경로 | 서버가 결제 번호와 금액을 정함 → 브라우저에서 `PortOne.requestPayment` → 서버가 `get_payment`로 조회해 대조 |
| 빌링키(`BILLING_KEY`) | 정기 구매(v7)만 | 구매자가 결제창에서 빌링키 발급 → 서버가 위임 검사 뒤 `pay_with_billing_key` → 조회해 대조 |

가결제(금액을 잡아 두었다가 나중에 확정)는 쓰지 않습니다. 조건이 확정된 뒤에 결제합니다.

## 수용 기준

| # | 기준 | 테스트 |
|---|---|---|
| Y1 | 결제 번호는 참여와 확정 조건의 버전으로 정해진다(`moa-{참여}-v{버전}`). 같은 참여를 다시 준비해도 같은 번호다 | `test_payment_id_is_deterministic` |
| Y2 | 결제창 결제: 준비 → 결제 → 서버 조회 → 결제 완료. 원장에 받은 돈과 배분(공급자 몫, 수수료, 차익)이 적힌다 | `test_checkout_happy_path_and_ledger` |
| Y3 | 브라우저가 금액을 바꿔 결제해도 결제 완료로 치지 않는다(`MISMATCH`) | `test_checkout_amount_tampering_is_not_accepted` |
| Y4 | 결제에 실패하면 같은 번호로 다시 할 수 있다 | `test_checkout_failure_then_retry` |
| Y5 | 결제 준비는 그 조직의 사람만. 에이전트는 결제를 시작할 수 없다 | `test_who_can_checkout_and_confirm`, `test_agent_cannot_charge` |
| Y6 | 제외된 참여에 결제가 들어오면 받아들이지 않고 표시해 사람에게 넘긴다 | `test_payment_after_exclusion_is_flagged_not_accepted` |
| Y7 | 웹훅은 서명과 시각(5분)을 검증하고, 본문을 믿지 않고 조회로 확인한다. 같은 웹훅은 1번만 처리한다 | `test_webhook_confirms_by_lookup_and_ignores_duplicates`, `test_webhook_with_bad_signature_*` |
| Y8 | 웹훅의 순서가 뒤바뀌어도 결제 완료가 되돌아가지 않는다 | `test_webhooks_out_of_order_do_not_undo_a_payment` |
| Y9 | 모르는 결제의 웹훅은 기록만 한다. 조회에 실패하면 웹훅을 다시 받도록 503을 돌려준다 | `test_webhook_for_unknown_payment_is_recorded`, `test_webhook_is_retried_when_lookup_fails` |
| Y10 | 빌링키는 결제사에 조회해 내 상점, 내 고객의 것인지 확인한 뒤 암호화해 저장한다. 화면과 로그에는 끝 4자리만 | `test_billing_key_registration`, `test_seal_roundtrip_and_wrong_key` |
| Y11 | 빌링키 결제는 정기 구매로 생긴 참여에만 쓴다 | `test_billing_key_is_only_for_recurring_purchases` |
| Y12 | 빌링키 결제 직전에 위임을 다시 검사한다. 범위를 넘으면 주인의 승인이 있어야 한다 | `test_charge_requires_billing_key_and_live_mandate`, `test_charge_over_mandate_needs_owner_approval` |
| Y13 | 응답을 못 받았을 때: 결제사가 처리했으면 조회로 결제 완료, 처리하지 않았으면 다시 할 수 있는 상태. 결과를 모르는 동안에는 2번째 결제를 막는다 | `test_timeout_after_processing_*`, `test_timeout_before_processing_*`, `test_unknown_outcome_blocks_*` |
| Y14 | 동시에 같은 결제 요청이 여러 번 와도 1번만 결제되고, 원장에는 1번만 적힌다 | `test_concurrent_charges_pay_exactly_once`, `test_concurrent_confirms_write_the_ledger_once` |
| Y15 | 멱등 키: 같은 키와 같은 요청이면 저장된 응답을 돌려주고, 같은 키에 다른 요청이면 409. 5xx는 저장하지 않는다 | `test_idempotency_rules`, `test_idempotency_same_key_at_the_same_time`, `test_api_checkout_and_charge_with_idempotency_key` |
| Y16 | 원장은 추가만 된다. 배분의 합은 언제나 구매자가 낸 돈과 같다 | `test_ledger_is_append_only`, `test_allocation_always_sums_*`, `test_reduce_takes_from_seller_first_*` |
| Y17 | `PAYMENT_PROVIDER=fake`면 127.0.0.1에 가짜 포트원 서버가 뜨고 모의 결제창을 보여 준다. 운영 환경에서는 가짜 결제사를 쓸 수 없다 | `test_make_provider_modes`, `test_fake_checkout_page_*` |
| Y18 | `make portone-check`는 키가 없으면 아무것도 보내지 않고 안내하며, 있으면 조회 1번으로 연결을 확인한다 | `test_portone_check_tool` |

## 하지 않는 것

- 실제 결제. 테스트와 시연은 가짜 포트원 서버만 씁니다. 실제 서버는 사람이 `make portone-check`와 테스트 채널로 확인합니다.
- 카드 번호 다루기. 카드 정보는 결제창이 받고 이 서비스는 보지 않습니다.
- 가상계좌, 간편결제별 분기, 에스크로, 현금영수증. `docs/limitations.md`에 적어 둡니다.
- 환불(v6).

## 결정

- **공식 SDK(`portone-server-sdk`)만 씁니다.** 어댑터(`payments/portone.py`)는 HTTP를 직접 만들지 않습니다. 요청과 응답의 모양이 바뀌면 SDK를 올리면 됩니다.
- **테스트도 SDK를 거칩니다.** SDK의 `base_url`을 127.0.0.1의 가짜 포트원 서버로 돌립니다. 가짜 결제사 클래스를 따로 두면 「어댑터는 한 번도 실행되지 않은 코드」가 되기 때문입니다.
- **결제창이 기본, 빌링키는 정기 구매에만.** 포트원 문서가 빌링키를 정기 결제용으로 안내하기 때문입니다. 1회 공동구매를 빌링키로 결제하면 결제사 심사와 약관에서 문제가 될 수 있습니다(계약 확인 필요. 이 문서는 법률 자문이 아닙니다).
- **상태는 조회 결과로만 정합니다.** 브라우저의 응답, 웹훅의 본문은 「조회하라는 신호」로만 씁니다. 결제 직후, 웹훅, 대사, 시간 초과 뒤가 모두 같은 함수(`payments.confirm`)를 탑니다.
- **멱등은 2가지로 지킵니다.** 결제 번호를 정해 두면 결제사가 같은 번호의 2번째 결제를 거절합니다. 우리 쪽에는 멱등 키 테이블이 있어 같은 요청의 응답을 다시 돌려줍니다.
- **결제사를 부르는 동안 트랜잭션을 열지 않습니다.** 부르기 전에 `REQUESTED`로 적고 커밋한 뒤 부릅니다. 그래야 응답을 못 받아도 「보냈다는 사실」이 남습니다.
- **원장의 항등식:** 받은 돈 − 돌려준 돈 = 공급자 몫 + 수수료 + 차익. 수수료는 공급자 몫에서 뗍니다.
- 빌링키 발급 웹훅(`BillingKey.Issued`)은 쓰지 않고, 등록할 때 조회로 확인합니다.

## 확인하지 못한 것

- 실제 포트원 서버와의 통신. 요청과 응답의 모양은 SDK의 타입과 포트원 문서로 맞췄고, 가짜 서버는 그 모양을 흉내 냅니다. 테스트 채널에서의 실제 결제 1건은 강사가 자기 키로 확인해야 합니다(`docs/portone-setup.md`).
- SDK에 시간 제한을 주는 공개 옵션을 찾지 못해 내부 속성으로 설정했습니다. SDK를 올릴 때 다시 확인해야 합니다.
