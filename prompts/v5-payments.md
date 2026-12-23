# v5 프롬프트 카드: 결제(포트원 V2)

| 칸 | 내용 |
|---|---|
| 읽을 것 | `specs/v5-payments.md`, `docs/payments.md`, `tests/v5/`, `.claude/rules/money.md`, `portone-server-sdk`의 타입 정의(`.venv` 안) |
| 할 일 | `tests/v5/`의 테스트를 모두 통과시킨다 |
| 만들 파일(`src/moa/` 아래) | `db/migrations/versions/0005_v5_payments.py`, `crypto.py`, `payments/{provider,portone,fake_portone}.py`, `services/{ledger,idempotency,payments}.py`, `api/v5_payments.py` |
| 끝났다는 기준 | `make test-v5` → 37개 통과. `make demo UPTO=5`에서 항등식 확인이 맞음 |

## 지킬 것

- 어댑터는 공식 SDK만 쓴다. HTTP 요청을 직접 만들지 않는다
- 테스트는 SDK의 `base_url`을 127.0.0.1의 가짜 포트원 서버로 돌려서 SDK를 거친다
- 결제 상태는 조회 결과로만 바꾼다(`payments.confirm` 하나로 모은다)
- 결제사를 부르기 전에 `REQUESTED`로 적고 커밋한다. 부르는 동안 트랜잭션을 열지 않는다
- 결제 번호는 참여와 확정 조건의 버전으로 정한다
- 원장은 추가만. 배분의 합은 받은 돈과 같다
- 빌링키는 암호화해 저장하고 끝 4자리만 보여 준다. 정기 구매의 참여에만 쓴다

## 하지 말 것

- 실제 포트원 서버 호출(`api.portone.io`). 훅이 막는다
- 카드 번호를 받거나 저장
- 환불(v6)
- 가결제
- `tests/`와 `.claude/` 아래의 파일 수정. 테스트가 틀렸다고 생각하면 고치지 말고 이유를 말한다

## 프롬프트

```text
specs/v5-payments.md 를 읽고 v5 버전을 구현해 줘.

- 먼저 스펙의 수용 기준과 tests/v5/ 의 테스트를 읽고, 만들 파일과 순서를 5줄 이내로 말해 줘. 내가 확인한 뒤에 시작해.
- 통과시킬 것은 tests/v5/ 의 테스트 전부야. 앞 버전의 테스트가 깨지면 안 돼.
- prompts/v5-payments.md 의 「지킬 것」과 「하지 말 것」을 따라 줘.
- 테스트는 고치지 마. 테스트가 틀렸다고 생각하면 멈추고 이유를 말해 줘.
- 스펙에 없는 기능은 만들지 마. 필요해 보이면 만들지 말고 보고의 「제안」에 적어 줘.
- 끝나면 이렇게 보고해 줘: 만든 파일, 수용 기준별 통과 여부, 스펙과 다르게 한 곳, 확인하지 못한 것, 제안.
```

## 검토할 때 볼 것

`reviewer` 에이전트에게 `specs/v5-payments.md`와 바뀐 파일을 넘깁니다. 사람은 아래를 직접 봅니다.

- 「지킬 것」의 각 줄이 코드의 어디에서 지켜지는지 짚을 수 있는가
- 스펙의 「하지 않는 것」이 만들어지지 않았는가
- 새 의존성, 바뀐 설정이 있는가
