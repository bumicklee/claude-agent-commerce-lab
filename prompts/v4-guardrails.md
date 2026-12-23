# v4 프롬프트 카드: 가드레일 규칙 엔진과 검토 대기함

| 칸 | 내용 |
|---|---|
| 읽을 것 | `specs/v4-guardrails.md`, `tests/v4/`, `src/moa/domain/offer.py`, `src/moa/services/negotiation.py`의 훅 호출부 |
| 할 일 | `tests/v4/`의 테스트를 모두 통과시킨다 |
| 만들 파일(`src/moa/` 아래) | `db/migrations/versions/0004_v4_review.py`, `domain/{textguard,guardrails}.py`, `services/{collusion,review}.py`, `api/v4_review.py` |
| 끝났다는 기준 | `make test-v4` → 47개 통과. 앞 버전의 테스트도 그대로 통과 |

## 지킬 것

- 판정은 순수 함수. 같은 입력에 같은 판정
- v3의 코드는 고치지 않고 `offer.gate`, `offer.judged`, `text.screen`, `lock.guard`, `negotiation.after_run` 훅에 등록한다
- 강한 차단은 운영자도 풀 수 없다
- 푸는 결정에는 이유가 있어야 하고 기록이 남는다
- 테스트의 지시 문장은 해가 없는 표시 문장만 쓴다

## 하지 말 것

- 모델에게 안전 여부를 묻기
- 담합의 자동 확정(신호만 만든다)
- v3 파일 수정
- `tests/`와 `.claude/` 아래의 파일 수정. 테스트가 틀렸다고 생각하면 고치지 말고 이유를 말한다

## 프롬프트

```text
specs/v4-guardrails.md 를 읽고 v4 버전을 구현해 줘.

- 먼저 스펙의 수용 기준과 tests/v4/ 의 테스트를 읽고, 만들 파일과 순서를 5줄 이내로 말해 줘. 내가 확인한 뒤에 시작해.
- 통과시킬 것은 tests/v4/ 의 테스트 전부야. 앞 버전의 테스트가 깨지면 안 돼.
- prompts/v4-guardrails.md 의 「지킬 것」과 「하지 말 것」을 따라 줘.
- 테스트는 고치지 마. 테스트가 틀렸다고 생각하면 멈추고 이유를 말해 줘.
- 스펙에 없는 기능은 만들지 마. 필요해 보이면 만들지 말고 보고의 「제안」에 적어 줘.
- 끝나면 이렇게 보고해 줘: 만든 파일, 수용 기준별 통과 여부, 스펙과 다르게 한 곳, 확인하지 못한 것, 제안.
```

## 검토할 때 볼 것

`reviewer` 에이전트에게 `specs/v4-guardrails.md`와 바뀐 파일을 넘깁니다. 사람은 아래를 직접 봅니다.

- 「지킬 것」의 각 줄이 코드의 어디에서 지켜지는지 짚을 수 있는가
- 스펙의 「하지 않는 것」이 만들어지지 않았는가
- 새 의존성, 바뀐 설정이 있는가
