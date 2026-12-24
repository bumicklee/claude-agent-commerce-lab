# 운영

## 실행

```bash
make install
make db-up          # 127.0.0.1:54329. Docker가 있으면 컨테이너로, 없으면 이 PC의 PostgreSQL 실행 파일로
make seed           # 스키마를 올리고 샘플 데이터를 넣는다
make run            # http://127.0.0.1:8000/ (화면), /admin/login (운영자), /docs (API)
make tick           # 주기 작업 1번
```

화면에서 새로 가입하면 확인 메일이 발송함에 쌓입니다. `make outbox`로 메일의 주소를 보고 브라우저에 붙여 넣습니다. `make seed`가 만든 샘플 계정은 확인된 상태입니다.

운영자 계정은 API로 만들 수 없습니다. `uv run moa create-operator --email operator@example.com`으로 만듭니다(`make seed`는 실습용 운영자를 만들어 둡니다).

## 설정

환경 변수로만 받습니다. `.env.example`을 `.env`로 복사해 씁니다.

| 변수 | 기본값 | 내용 |
|---|---|---|
| `MOA_ENV` | `development` | `production`이면 실습용 가짜 값과 가짜 결제사로는 뜨지 않는다 |
| `MOA_DATABASE_URL` | 로컬 DB | PostgreSQL 주소 |
| `MOA_DATA_KEY` | 실습용 가짜 값 | 빌링키를 암호화하는 열쇠의 재료 |
| `PAYMENT_PROVIDER` | `fake` | `fake` 또는 `portone` |
| `PORTONE_*` | 가짜 값 | `docs/portone-setup.md` |
| `MOA_LLM` | `fake` | `fake` 또는 `claude` |
| `MOA_FEE_BPS` | `350` | 수수료율(만분율). 예시 값 |
| `MOA_BASE_URL` | 없음 | 메일에 넣을 서비스 주소. 없으면 요청이 들어온 주소를 쓴다. 운영 환경에서는 https 주소가 꼭 있어야 한다 |
| `MOA_HOST` | `127.0.0.1` | 서버가 듣는 주소. 컨테이너 안에서만 `0.0.0.0`으로 바꾼다 |

`MOA_ENV=production`이면 서버와 `moa tick`이 시작할 때 설정을 검사합니다(`src/moa/opscheck.py`). 가짜 결제사, 실습용 키, 실습용 DB 주소, https가 아닌 주소가 있으면 틀린 변수의 이름만 알려 주고 시작하지 않습니다.

## 클로드 코드를 구매 에이전트로 연결하기

1. 구매자 계정으로 로그인해 `POST /v1/agent-keys`로 키를 받습니다. 키는 1번만 보입니다.
2. 클로드 코드의 MCP 설정에 서버를 더합니다. 키는 환경 변수로만 넘깁니다.

```json
{
  "mcpServers": {
    "moa": {
      "command": "uv",
      "args": ["run", "python", "-m", "moa.mcp.server"],
      "env": { "MOA_AGENT_KEY": "${MOA_AGENT_KEY}" }
    }
  }
}
```

3. 에이전트에게 「커피 원두 공동구매를 찾아 30kg 참여해 줘」처럼 말합니다. 위임 범위를 넘으면 승인 대기가 되고, 주인이 `POST /v1/approvals/{id}/decide`로 결정합니다.

MCP 설정 파일의 위치와 형식은 클로드 코드의 버전에 따라 다를 수 있으니 공식 문서를 확인하세요.

## 주기 작업

`moa tick`(또는 `make tick`)이 아래 작업을 차례로 1번씩 돌립니다. cron이나 컨테이너의 반복 명령으로 5분마다 부릅니다. 웹 서버 안에는 스케줄러가 없습니다.

```bash
*/5 * * * * cd /srv/moa && uv run moa tick >> /var/log/moa/tick.log 2>&1    # cron 예시
uv run moa tick --loop 300                                                  # 끝내지 않고 300초마다(컨테이너의 작업 프로세스)
```

| 작업 | 하는 일 | 2번 돌리면 |
|---|---|---|
| `approvals.expire` | 기한이 지난 승인 요청을 닫고 참여를 제외한다 | 이미 닫힌 것은 건너뛴다 |
| `pools.deadline` | 마감이 지난 공동구매 가운데 참여가 없는 것은 취소하고, 있는 것은 운영자에게 알린다 | 같은 마감에 대한 알림은 1번만 |
| `payments.deadline` | 조건이 확정되고 48시간이 지나도록 결제하지 않은 참여를 제외하고 수량을 뺀다. 결과를 모르는 결제가 걸린 참여는 건드리지 않는다 | 이미 제외된 것은 건너뛴다 |
| `settlement.release` | 출고 뒤 7일이 지난 참여를 수령으로 보고 정산 가능으로 바꾼다 | 이미 바뀐 것은 건너뛴다 |
| `reorder` | 주기가 된 정기 구매를 참여시키고, 확정된 것을 빌링키로 결제한다 | 같은 주기는 1번만 |
| `reconcile` | 결제와 환불을 결제사 기록과 맞춘다. 마지막 대사가 20시간 안에 있으면 건너뛴다 | 건너뛴다 |
| `notify` | 감사 기록을 읽어 알림함과 발송함에 넣는다 | 같은 알림은 1번만 |
| `cleanup` | 기한이 지난 세션과 메일 토큰, 30일 넘은 작업 기록을 지운다 | 지울 것이 없다 |

- tick이 겹쳐 불려도 1번만 돕니다(DB의 권고 잠금). 작업 1개가 실패해도 다음 작업은 돌고, 실패는 `job_runs`에 남고 운영자 알림이 됩니다.
- 결과는 운영자 화면의 「주기 작업과 알림」과 `GET /v1/ops/jobs`에서 봅니다. `moa tick`은 작업이 하나라도 실패하면 1로 끝납니다.
- 대사를 더 자주 돌리고 싶으면 `POST /v1/recon/run`을 따로 부릅니다. 담합 검사(`POST /v1/review/collusion-scan`)는 협상이 끝날 때 스스로 돌고, 주기 작업에는 넣지 않았습니다.

## 기록과 지표

요청마다 번호(`X-Request-Id`)가 붙고 `moa.access` 로거에 JSON 1줄로 남습니다. 주소의 쿼리 문자열은 기록하지 않고, 세션 토큰, 에이전트 키, 메일 토큰, 빌링키, 웹훅 시크릿 모양의 글자는 `[가림]`으로 바뀝니다(`src/moa/redact.py`).

```json
{"at": "2026-12-23T12:32:54+0900", "request_id": "576b8fc544a39bd9", "method": "GET", "path": "/v1/ops/metrics", "status": 200, "ms": 6.0, "ip": "198.51.100.7", "actor_kind": "user", "actor_id": "...", "org_id": "..."}
```

| 주소 | 누가 | 내용 |
|---|---|---|
| `/healthz` | 누구나 | 프로세스가 살아 있고 DB에 닿는가 |
| `/readyz` | 누구나 | DB, 스키마 버전, 긴급 정지 상태. 스키마가 코드보다 뒤처졌으면 503 |
| `GET /v1/ops/metrics` | 운영자 | 성사율, 결제 완료율, 결과를 모르는 결제, 열린 분쟁, 대사 불일치, 검토 대기, 긴급 정지, 마지막 작업 시각 |

사람을 깨울 일의 기준(예시입니다. 서비스의 크기에 맞게 정하세요):

| 지표 | 기준 | 뜻 |
|---|---|---|
| `kill_switch` | `true` | 원장의 항등식이 깨졌거나 운영자가 멈췄다. 바로 본다 |
| `ledger.balanced` | `false` | 돈의 기록이 맞지 않는다. 바로 본다 |
| `payments.unknown` | 10분 넘게 1 이상 | 결제사의 답을 받지 못한 결제가 있다. 대사를 돌린다 |
| `recon.open_anomalies` | 1 이상 | 사람이 판단할 불일치가 있다. 그날 안에 본다 |
| `jobs.last_tick_at` | 15분 넘게 그대로 | 주기 작업이 멈췄다 |
| `jobs.failed_recent` | 1 이상 | 작업이 실패했다. 운영자 화면에서 오류를 본다 |
| `disputes.open` | 약속한 처리 기한을 넘긴 것 | 구매자가 기다리고 있다 |

경보 시스템에 연결하는 일은 이 저장소에 없습니다. 지표 주소를 주기적으로 읽어 기준을 넘으면 알리는 작업을 붙입니다.

## 백업과 복구

이 절은 절차를 적은 것이고, 이 저장소에서 자동으로 돌지 않습니다. 운영 DB로 복구를 해 본 적도 없습니다. 출시 전에 연습 환경에서 아래를 끝까지 1번 해 보세요.

무엇을 지켜야 하는가: PostgreSQL의 데이터 전부와 `MOA_DATA_KEY`입니다. 빌링키는 `MOA_DATA_KEY`로 암호화돼 있어서, 이 값을 잃으면 DB를 복구해도 정기 결제를 할 수 없습니다. 이 값은 DB 백업과 다른 곳(시크릿 관리 도구)에 따로 보관합니다.

```bash
# 백업(매일 1번, 그리고 마이그레이션 직전에)
pg_dump --format=custom --no-owner --file=moa-$(date +%Y%m%d-%H%M).dump "$MOA_DATABASE_URL"

# 복구 연습: 새 DB에 올리고 검사한다. 운영 DB에 덮어쓰지 않는다
createdb moa_restore
pg_restore --no-owner --dbname=moa_restore moa-20261223-0300.dump
MOA_DATABASE_URL=postgresql://.../moa_restore uv run moa migrate      # 스키마가 코드와 맞는지
MOA_DATABASE_URL=postgresql://.../moa_restore uv run moa serve        # /readyz가 200인지, 운영자 화면의 원장 항등식이 「맞음」인지
```

- 백업 파일에는 개인정보(이메일, 조직 이름)와 암호화된 빌링키가 들어 있습니다. 접근 권한을 운영 DB와 같게 두고, 보관 기간을 정해 지웁니다.
- 하루 1번 백업으로는 마지막 백업 뒤의 결제 기록을 잃습니다. 결제가 오가는 서비스라면 시점 복구(WAL 보관)를 쓰는 관리형 PostgreSQL을 권합니다.
- 복구한 뒤에는 대사를 먼저 돌립니다(`POST /v1/recon/run`). 백업 시점 뒤에 결제사에서 일어난 결제와 취소가 불일치로 드러납니다. 그 전까지는 긴급 정지를 켜 둡니다.
- 마이그레이션은 버전마다 파일 1개이고 `moa migrate`가 순서대로 올립니다. 올리기 전에 백업하고, 웹 프로세스를 새 코드로 바꾸기 전에 올립니다. `/readyz`가 503이면 스키마가 코드보다 뒤처진 것입니다.

## 컨테이너

`Dockerfile`은 작성만 했습니다. 이 저장소를 만든 환경에서는 Docker가 꺼져 있어 빌드와 실행을 확인하지 못했습니다.

```bash
docker build -t moa .
docker run --rm --env-file .env moa moa migrate                 # 배포할 때 1번
docker run -d --env-file .env -p 127.0.0.1:8000:8000 moa        # 웹. 앞에 TLS를 끝내는 프록시를 둔다
docker run -d --env-file .env moa moa tick --loop 300           # 주기 작업
```

실습이 끝나면 만든 이미지와 컨테이너를 지웁니다(`docker rm -f`, `docker rmi moa`).

## 공동구매 1건의 운영 순서

1. 공동구매 열기 → 참여가 모임
2. 목표의 80%가 모이면 견적 요청(`negotiation/open`) → 협상 실행(`negotiation/run`)
3. 검토 대기함 확인. 열린 담합 신호가 있으면 확정이 막힌다
4. 조건 확정(`lock`). 참여자에게 결제를 안내(알림함, 발송함, 에이전트 알림 `my_notifications`로 나갑니다)
5. 결제 기한이 되면 대사를 1번 돌리고 주문(`order`). 결제하지 않은 참여는 빠진다
6. 공급자가 출고 등록 → 구매자가 수령 확인(또는 7일 뒤 자동)
7. 정산 승인 → 은행에서 송금 → 송금 번호 기록

## 사고 대응

| 증상 | 먼저 할 일 | 그다음 |
|---|---|---|
| 긴급 정지가 스스로 켜졌다 | 끄지 않는다. `GET /v1/kill-switch`로 이유 확인 | `GET /v1/ledger/identity`와 대사 결과로 어느 공동구매의 어느 줄이 틀렸는지 찾는다. 긴급 정지 중에만 되는 수동 조정으로 새 줄을 추가하고, 항등식이 맞으면 끈다 |
| REC-03(금액 다름) | 그 결제는 이미 보류됨 | 결제사 콘솔에서 사실을 확인. 주문과 다른 결제면 `POST /v1/payments/{id}/void-mismatch`로 돈을 돌려주고 닫는다 |
| REC-04(우리만 결제 완료) | 그 참여의 정산이 보류됨 | 결제사에 문의. 결제사 기록이 맞다면 긴급 정지를 켜고 원장을 조정한다 |
| REC-05(취소 금액 다름) | 보류됨 | 누가 결제사 콘솔에서 취소했는지 확인. 콘솔에서 직접 취소하지 않는 것이 원칙 |
| 결과를 모르는 결제가 쌓인다 | 결제사 장애인지 확인 | 대사가 조회로 정리한다. 다시 결제를 보내지 않는다 |
| 웹훅이 오지 않는다 | 서비스는 계속 돈다 | 대사 주기를 짧게. 결제사 콘솔에서 웹훅 주소와 시크릿 확인 |
| 검토 대기함이 쌓인다 | 차단율과 이유별 건수 확인(`GET /v1/review/metrics`) | 규칙이 너무 좁은지, 실제 공격인지 판단 |
| 에이전트 키 유출 의심 | 키 폐기(`DELETE /v1/agent-keys/{id}`) | 호출 기록(`GET /v1/agent-calls`)과 그 조직의 참여, 승인 요청 확인 |

훈련은 `make drill S=all`로 합니다. 웹훅 유실, 순서 뒤바뀜, 금액 불일치, 응답 없음을 일부러 만들고 서비스가 어떻게 버티는지 보여 줍니다.

## 설치가 막힐 때

| 증상 | 해결 |
|---|---|
| `make db-up`이 「Docker도 PostgreSQL 실행 파일도 찾지 못했습니다」 | Docker Desktop을 켜거나, PostgreSQL 14 이상을 설치한다(macOS: `brew install postgresql@16`) |
| 54329 포트가 쓰이고 있다 | 다른 프로그램이 쓰는 중이다. 그 프로그램을 끄거나 `MOA_DATABASE_URL`, `MOA_TEST_DATABASE_URL`, `MOA_DEMO_DATABASE_URL`로 다른 주소를 준다 |
| `uv sync`에서 인증서 오류 | 회사 네트워크의 인증서 때문일 수 있다. `UV_NATIVE_TLS=1 make install` |
| 테스트가 모두 건너뛰어진다 | DB가 꺼져 있다. `make db-up` |
| `make test`가 10분 넘게 걸린다 | 예전에 띄운 DB라서 빠른 설정이 빠져 있을 수 있다. `make db-up`은 실습용 DB를 디스크 확인을 기다리지 않는 설정(`fsync=off` 등)으로 띄운다. `make db-down` 뒤 `make db-up`으로 다시 띄운다(실습용 DB의 데이터는 지워진다). PC가 갑자기 꺼져 DB가 뜨지 않을 때도 같은 방법으로 다시 만든다 |
| 테스트를 2개 창에서 동시에 돌렸더니 실패한다 | 같은 테스트 DB를 비우며 쓰기 때문이다. 1번에 1개만 돌린다 |
| `make db-down` 뒤에도 Docker 이미지가 남았다 | `docker image ls postgres`로 확인하고 지운다. `make db-down`은 컨테이너, 볼륨, 이미지를 지우게 되어 있다 |

DB는 3개를 씁니다: `moa`(실습), `moa_test`(테스트. 테스트마다 비움), `moa_demo`(시연과 훈련. 실행마다 비움).
