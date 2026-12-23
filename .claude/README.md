# 이 프로젝트의 하네스

클로드 코드가 이 저장소에서 일할 때 적용되는 장치입니다. 2부 수업에서 하나씩 만든 것을 moa에 맞게 옮겼습니다.

| 파일 | 하는 일 | 실패하면 |
|---|---|---|
| `settings.json`의 `permissions` | 테스트와 시연은 묻지 않고 실행, 커밋과 push는 물어봄, `.env` 읽기와 실제 결제사 점검은 금지 | 해당 호출이 거절됨 |
| `hooks/log_tool.py` | 모든 도구 호출을 `out/tool-log.jsonl`에 1줄씩 기록 | 기록만 빠지고 일은 계속됨 |
| `hooks/secret_guard.py` | 도구 입력에 키 모양이 있으면 막음 | 막음(모르면 막는다) |
| `hooks/block_danger.py` + `hooks/rules/danger.toml` | 저장소 밖 삭제, 강제 push, 실제 결제사 연결, DB 삭제, 추가만 되는 기록의 수정, `tests/`와 `.claude/` 수정을 막음 | 막음(모르면 막는다) |
| `hooks/verify.py` | 파일을 고친 뒤 빠른 테스트(v0)를 돌리고, 끝내기 전에 전체 테스트를 돌림 | 실패 내용이 에이전트에게 전달됨 |
| `rules/tests.md`, `rules/money.md` | 테스트 파일, 돈을 다루는 파일을 열 때만 읽히는 규칙 | |
| `skills/spec`, `skills/test-first`, `skills/ship-check` | 스펙 쓰기, 테스트 먼저, 커밋 전 점검 | |
| `agents/reviewer.md`, `agents/researcher.md` | 읽기 전용 검토자와 조사자 | |

## 기본 설정에 넣지 않은 예시 2개

| 파일 | 내용 |
|---|---|
| `settings.sandbox.example.jsonc` | 샌드박스 설정 예시. 로컬 DB와 가짜 결제사 접속이 샌드박스 안에서 되는지는 확인하지 못했다고 주석에 적어 두었습니다 |
| `mcp-readonly-db.example.json` | DB를 읽기 전용으로 보는 MCP 설정 예시. 읽기 전용은 `tools/readonly_role.sql`이 만드는 DB 역할이 보장합니다 |

둘 다 작성만 했고 클로드 코드에 연결해 확인하지 않았습니다. 쓰기 전에 자기 환경에서 확인하세요.

## 테스트 폴더를 잠그고 푸는 법

구현 단계에서는 에이전트가 `tests/`를 고치지 못합니다. 테스트를 먼저 쓰는 단계에서는 사람이 `hooks/rules/danger.toml`의 `protected_paths`에서 `"tests/"`를 잠시 빼고, 테스트를 다 쓴 뒤 다시 넣습니다. 에이전트는 `.claude/` 아래를 고치지 못하므로 스스로 잠금을 풀 수 없습니다.

## 막지 못하는 것

- 훅은 명령의 글자를 봅니다. 스크립트 파일에 적어 실행하거나 다른 언어로 같은 일을 하면 지나갑니다. Bash로 `tests/`의 파일을 덮어쓰는 것도 Write/Edit 검사로는 잡지 못합니다. 그래서 커밋 전 점검(`ship-check`의 5번)과 사람의 검토를 함께 둡니다.
- 샌드박스는 기본 설정에 넣지 않았습니다. 테스트가 127.0.0.1의 PostgreSQL과 가짜 결제사 서버에 접속해야 하는데, 샌드박스의 네트워크 제한이 이 접속을 어떻게 다루는지는 이 저장소에서 확인하지 못했습니다. 켜려면 자기 환경에서 `make test`가 도는지 먼저 확인하세요.
- 훅과 권한 규칙은 클로드 코드의 버전에 따라 동작이 바뀔 수 있습니다. 녹화나 실습 직전에 `out/tool-log.jsonl`과 실제 차단 문구로 확인하세요.
