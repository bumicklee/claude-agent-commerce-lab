# v3 프롬프트 카드: 구조화 협상

| 칸 | 내용 |
|---|---|
| 읽을 것 | `specs/v3-negotiation.md`, `tests/v3/`, `src/moa/agents/llm.py`, `src/moa/services/approvals.py` |
| 할 일 | `tests/v3/`의 테스트를 모두 통과시킨다 |
| 만들 파일(`src/moa/` 아래) | `db/migrations/versions/0003_v3_negotiation.py`, `domain/offer.py`, `agents/{orchestrator,seller_agent}.py`, `services/negotiation.py`, `api/v3_negotiation.py` |
| 끝났다는 기준 | `make test-v3` → 38개 통과. `make demo UPTO=3`의 확인이 모두 맞음 |

## 지킬 것

- 모델은 `LLM` 인터페이스로만 부른다. 테스트는 `FakeLLM`
- 모델의 답은 스키마와 범위를 검사하고, 통과하지 못하면 규칙이 낸 값을 쓴다
- 모델을 부르는 동안 DB 트랜잭션을 열어 두지 않는다
- 제안과 판정은 추가만 되는 테이블
- 가장 좋은 후보는 `domain/offer.py`의 순수 함수가 고른다
- 확정할 때 참여마다 지금 유효한 위임장으로 다시 검사한다

## 하지 말 것

- 자유 대화 협상
- 공급자에게 실제 연락
- 가드레일 규칙(v4)
- 결제(v5)
- `tests/`와 `.claude/` 아래의 파일 수정. 테스트가 틀렸다고 생각하면 고치지 말고 이유를 말한다

## 프롬프트

```text
specs/v3-negotiation.md 를 읽고 v3 버전을 구현해 줘.

- 먼저 스펙의 수용 기준과 tests/v3/ 의 테스트를 읽고, 만들 파일과 순서를 5줄 이내로 말해 줘. 내가 확인한 뒤에 시작해.
- 통과시킬 것은 tests/v3/ 의 테스트 전부야. 앞 버전의 테스트가 깨지면 안 돼.
- prompts/v3-negotiation.md 의 「지킬 것」과 「하지 말 것」을 따라 줘.
- 테스트는 고치지 마. 테스트가 틀렸다고 생각하면 멈추고 이유를 말해 줘.
- 스펙에 없는 기능은 만들지 마. 필요해 보이면 만들지 말고 보고의 「제안」에 적어 줘.
- 끝나면 이렇게 보고해 줘: 만든 파일, 수용 기준별 통과 여부, 스펙과 다르게 한 곳, 확인하지 못한 것, 제안.
```

## 검토할 때 볼 것

`reviewer` 에이전트에게 `specs/v3-negotiation.md`와 바뀐 파일을 넘깁니다. 사람은 아래를 직접 봅니다.

- 「지킬 것」의 각 줄이 코드의 어디에서 지켜지는지 짚을 수 있는가
- 스펙의 「하지 않는 것」이 만들어지지 않았는가
- 새 의존성, 바뀐 설정이 있는가
