# moa: 클로드 코드로 만드는 에이전트 커머스 실습 저장소

> 인프런 강의 「클로드 코드 + 하네스 엔지니어링 실전: AI 에이전트가 대신 사 주는 서비스, 아이디어 한 줄에서 결제·정산까지」(준비 중)의 실습 저장소입니다. 강의는 이 코드를 클로드 코드로 버전마다 만들어 가는 과정을 다룹니다. 코드는 MIT 라이선스로 누구나 쓸 수 있습니다.

에이전트가 주인의 위임 범위 안에서 공동구매에 참여하고, 수요가 모이면 단가가 내려가는 공동구매 플랫폼(소상공인과 개인 대상)의 참고 구현입니다.

학습용입니다. 실제 결제, 실제 송금, 실제 메일은 없고 모든 서버는 127.0.0.1에서만 뜹니다. 회사와 사람은 가상이고 키는 `FAKE`로 시작하는 실습용 값입니다.

## 원칙 1개

**제안과 집행의 분리.** 모델과 에이전트는 제안하고, 규칙이 판정하고, 위임장이나 사람이 집행을 결정합니다. 모델의 출력으로 돈이 움직이는 경로는 없습니다.

## 5분 시작

```bash
git clone https://github.com/bumicklee/claude-agent-commerce-lab.git
cd claude-agent-commerce-lab
```

필요한 것: 파이썬 3.12 이상, [uv](https://docs.astral.sh/uv/), Docker 또는 이 PC에 설치된 PostgreSQL.

```bash
make install     # 의존성 설치
make doctor      # 환경 점검
make db-up       # 로컬 PostgreSQL(127.0.0.1:54329). Docker가 없으면 이 PC의 PostgreSQL로 띄웁니다
make migrate     # DB 스키마를 최신으로
make test        # 테스트 409개
make demo        # v0부터 v9까지 처음부터 끝까지 시연
```

`make test-v0`은 DB 없이 돌아갑니다.

### Windows에서는 WSL2 안에서

훅과 `make`가 리눅스 명령을 쓰기 때문에 PowerShell이나 Git Bash에서는 동작하지 않습니다. WSL2의 Ubuntu 안에서 진행합니다.

```bash
# PowerShell(관리자)에서 한 번: wsl --install  → 다시 시작한 뒤 Ubuntu 창에서
sudo apt update && sudo apt install -y git make pipx postgresql
pipx install uv && pipx ensurepath      # 창을 닫았다가 다시 엽니다
uv python install 3.12
cd ~ && git clone https://github.com/bumicklee/claude-agent-commerce-lab.git
```

- 저장소는 WSL의 홈 폴더(`~`) 아래에 받습니다. `/mnt/c` 아래에 두면 테스트가 몇 배 느려집니다.
- 클로드 코드도 Ubuntu 창 안에서 설치합니다.
- 출발 상태 폴더(`out/starter-vN`)에서는 `make install`을 먼저 실행합니다. `.venv`가 없으면 훅이 실행되지 못해 클로드 코드의 명령이 모두 막힙니다.

직접 써 보려면:

```bash
make seed        # 샘플 계정과 상품 3개(커피 원두 1kg, 고양이 사료 2kg, 강아지 껌 20개입)
make run         # http://127.0.0.1:8000/ (화면), /admin/login (운영자), /docs (API)
make tick        # 주기 작업 1번: 승인 만료, 마감, 결제 기한, 정산 보류 해제, 정기 구매, 대사, 알림
make outbox      # 발송함 보기. 가입 확인 메일의 주소를 여기서 복사합니다(실제 메일은 나가지 않습니다)
make db-down     # 끝나면 DB와 데이터를 지웁니다
```

샘플 계정의 비밀번호는 실습용 가짜 값 `FAKE-password-for-lab`입니다. 화면은 `docs/screens/`에 찍어 두었고 `make screens`로 다시 찍습니다.

그 밖의 도구:

```bash
make eval        # 협상 평가 시나리오 9개(evals/negotiation/scenarios.json)
make pnl         # 손익 계산기. 예시 숫자이며 수익을 약속하지 않습니다
```

## 버전

버전마다 스펙(`specs/`), 프롬프트 카드(`prompts/`), 테스트(`tests/vN/`), 시연 장면이 있습니다.

| 버전 | 내용 | 테스트 |
|---|---|---|
| v0 | 돈 계산의 규칙: 정수, 단위 환산, 가격 단계, 위임 검사 | 102 |
| v1 | 코어 거래: 조직, 위임장, 공동구매, 동시 참여, 감사 기록 | 71 |
| v2 | 에이전트 인터페이스(HTTP, MCP)와 승인 대기함 | 24 |
| v3 | 구조화 협상: 견적 요청, 3라운드, 조건 확정 | 38 |
| v4 | 가드레일 규칙 엔진, 검토 대기함, 담합 신호 | 47 |
| v5 | 결제(포트원 V2): 결제창, 빌링키, 웹훅, 멱등, 원장 | 37 |
| v6 | 취소, 분쟁, 정산, 대사, 긴급 정지 | 37 |
| v7 | 후발 참여와 차익, 정기 재주문 | 21 |
| v8 | 화면: 공개 사이트, 가입과 로그인, 구매자, 공급자, 운영자 화면, 결제 화면 | 17 |
| v9 | 운영: 주기 작업, 알림함과 발송함, 요청 기록, 지표, 준비 상태, 설정 검사 | 15 |

직접 만들어 보려면 `make starter N=3`으로 v3의 출발 상태(v2까지의 구현 + v3의 스펙, 프롬프트 카드, 테스트)를 만듭니다. `make complete N=3`은 v3까지 완성된 상태입니다.

## 폴더

```text
CLAUDE.md, .claude/   이 프로젝트용 하네스: 권한 규칙, 훅, 스킬, 검토 에이전트
specs/                버전별 스펙
prompts/              버전별 프롬프트 카드
src/moa/domain/       순수 규칙: 금액, 위임 검사, 제안 판정, 가드레일
src/moa/services/     공동구매, 승인, 협상, 결제, 환불, 정산, 대사
src/moa/agents/       오케스트레이터, 공급 에이전트, 모델 인터페이스와 가짜 모델
src/moa/payments/     결제 인터페이스, 포트원 어댑터(공식 SDK), 가짜 포트원 서버
src/moa/api/          HTTP API(버전마다 파일 1개)
src/moa/web/          화면(v8): 서버가 그리는 HTML, 템플릿, 정적 파일
src/moa/mcp/          구매 에이전트용 MCP 서버
tests/v0 ... v9       버전별 테스트
evals/negotiation/    협상 평가용 시나리오 묶음
tools/                demo, seed, doctor, drill(장애 훈련), mission(미션 채점), make_starter, portone_check,
                      screens(화면 찍기), outbox(발송함), eval_negotiation(협상 평가), unit_economics(손익 계산기)
Dockerfile, .github/  컨테이너 이미지와 CI 워크플로(둘 다 작성만 했고 돌려 보지 않았습니다)
docs/                 구조, 데이터 모델, 위협 모델, 결제, 운영, 한계, 결정 기록, 출시 점검표
```

## 이 저장소가 하지 않는 것

- **실제 돈을 움직이지 않습니다.** 결제는 127.0.0.1의 가짜 포트원 서버로 갑니다. 포트원 어댑터는 공식 SDK로 만들었지만 실제 포트원 서버로는 확인하지 않았습니다(`docs/portone-setup.md`에 확인하는 방법).
- **공급자에게 돈을 보내지 않습니다.** 정산은 운영자가 승인하고 송금 번호를 기록하는 데까지입니다.
- **메일을 보내지 않습니다.** 가입 확인, 비밀번호 재설정, 알림 메일은 발송함(DB의 표)에 쌓일 뿐입니다. 실제 메일 서비스를 붙이는 일이 남아 있습니다.
- **포트원 결제창을 실제로 띄워 보지 않았습니다.** 결제 화면의 스크립트와 CSP는 포트원의 문서를 보고 썼고, 테스트는 127.0.0.1의 모의 결제창으로 했습니다.
- **주기 작업을 스스로 띄우지 않습니다.** `moa tick`을 cron이나 컨테이너의 반복 명령으로 부르는 것은 운영 환경의 몫입니다.
- **운영에 바로 쓸 수 없습니다.** 운영자 2단계 인증, 구성원 초대, 여러 서버 사이의 호출 제한, 경보 시스템 연결, 백업 자동화가 없습니다. 컨테이너 이미지와 CI는 작성만 했습니다. `docs/limitations.md`와 `docs/launch-checklist.md`에 남은 일을 적었습니다.
- **법과 세무를 판단하지 않습니다.** 통신판매중개, 전자금융, 약관, 세금계산서는 전문가의 확인이 필요합니다. 이 저장소의 문서는 법률 자문이 아닙니다.

## 문서

- `docs/design-system.md`: 화면의 디자인 규칙(토큰, 부품, 화면 틀). 견본은 `make run` 뒤 `/static/styleguide.html`
- `examples/part1-planning/`: 1부 클로드 실습에서 아이디어 한 줄로 시작해 만든 기획 문서 4개

| 문서 | 내용 |
|---|---|
| `docs/architecture.md` | 구조, 버전 사이의 연결, 요청 1건이 지나는 길 |
| `docs/data-model.md` | 테이블, 상태, DB가 지키는 규칙 |
| `docs/payments.md` | 결제 경로 2개, 상태, 원장, 가짜 포트원 서버가 흉내 내는 범위 |
| `docs/portone-setup.md` | 포트원 테스트 채널에 연결하는 순서 |
| `docs/threat-model.md` | 위협과 막는 장치, 남는 위험 |
| `docs/operations.md` | 실행, 설정, 주기 작업, 기록과 지표, 백업과 복구, 컨테이너, 사고 대응 |
| `docs/screens/` | 주요 화면 41장(`make screens`) |
| `docs/limitations.md` | 한계와 확인하지 못한 것 |
| `docs/launch-checklist.md` | 출시 전에 코드가 할 일과 사람이 할 일 |
| `docs/missions.md` | 3부, 4부, 5부 미션 |
| `docs/adr/` | 결정 기록 |
