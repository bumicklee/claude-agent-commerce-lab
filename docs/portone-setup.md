# 포트원 테스트 채널에 연결하기

기본 설정(`PAYMENT_PROVIDER=fake`)에서는 이 문서가 필요 없습니다. 실제 포트원의 테스트 채널로 결제해 보려는 사람만 따라 합니다. 테스트 채널에서는 실제 돈이 나가지 않지만, 화면과 정책은 포트원이 바꿀 수 있으니 콘솔의 안내를 우선하세요.

이 저장소는 여기 적힌 순서를 실제로 실행해 확인하지 못했습니다. 포트원 문서와 공식 SDK의 타입을 보고 썼습니다.

## 1. 값 4개 받기

포트원 관리자 콘솔에서 받습니다.

| 환경 변수 | 무엇 | 어디에서 |
|---|---|---|
| `PORTONE_STORE_ID` | 상점 아이디 | 결제 연동 화면 |
| `PORTONE_CHANNEL_KEY` | 채널 키. 테스트 채널을 만들면 생긴다 | 결제 연동 > 채널 관리 |
| `PORTONE_API_SECRET` | V2 API 시크릿. 서버만 쓴다 | 결제 연동 > API Keys(V2) |
| `PORTONE_WEBHOOK_SECRET` | 웹훅 시크릿 | 결제 연동 > 웹훅 관리(V2) |

- 테스트 채널은 결제사 1곳을 골라 만듭니다. 빌링키(정기 결제)를 지원하는 결제사인지 확인하세요.
- API 시크릿과 웹훅 시크릿은 서버에만 둡니다. 브라우저에 가는 값은 상점 아이디와 채널 키뿐입니다.

## 2. `.env`에 넣기

```bash
cp .env.example .env
```

`.env`를 열어 4개 값을 넣고 `PAYMENT_PROVIDER=portone`으로 바꿉니다. `.env`는 저장소에 올리지 않습니다(`.gitignore`에 있습니다). 값을 채팅이나 문서에 붙여 넣지 마세요.

## 3. 연결 점검

```bash
make portone-check
```

없는 결제 번호를 1번 조회합니다. 결제나 취소는 하지 않습니다.

| 출력 | 뜻 |
|---|---|
| 「연결됨」 | API 시크릿과 상점 아이디가 맞다 |
| 「인증 실패」 | 시크릿이 V1 것이거나 다른 상점의 것이다 |
| 「값이 없습니다」 | `.env`에 채우지 않은 항목이 있다. 실제 서버에는 아무것도 보내지 않았다 |

클로드 코드는 이 명령을 실행하지 못하게 막아 두었습니다(`.claude/settings.json`, `danger.toml`). 사람이 직접 실행합니다.

## 4. 결제 1건 해 보기

1. `make db-up && make seed && make run`
2. 구매자 계정으로 로그인해 참여하고, 운영자 계정으로 협상과 확정을 합니다(`http://127.0.0.1:8000/docs`).
3. `POST /v1/participations/{id}/checkout`의 응답에 있는 `request`가 브라우저에서 `PortOne.requestPayment(...)`에 넘길 값입니다. 화면(v8)이 아직 없으므로, 아래 내용으로 HTML 파일을 1개 만들어 로컬에서 열고 값을 넣어 호출합니다.

```html
<script src="https://cdn.portone.io/v2/browser-sdk.js"></script>
<script>
  // request에는 checkout 응답의 request 값을 그대로 넣는다
  async function pay(request) {
    const response = await PortOne.requestPayment(request);
    if (response.code !== undefined) { alert(response.message); return; }
    // 성공이면 서버에 확인을 요청한다: POST /v1/payments/{paymentId}/confirm
  }
</script>
```

4. 결제창에서 테스트 결제를 마친 뒤 `POST /v1/payments/{paymentId}/confirm`을 부릅니다. 응답의 `status`가 `PAID`면 서버가 포트원에 조회해 금액과 상태를 확인한 것입니다.
5. 운영자로 `POST /v1/participations/{id}/refunds`를 불러 부분 취소 1건을 해 봅니다.

## 5. 웹훅 받기

포트원이 내 PC의 127.0.0.1로는 웹훅을 보낼 수 없습니다. 2가지 방법이 있습니다.

- 콘솔의 웹훅 테스트 발송 기능으로 서명 검증만 확인합니다. 받을 주소가 바깥에서 보여야 하므로 터널 도구가 필요하고, 터널을 여는 동안 내 서버가 바깥에 노출된다는 점을 알고 써야 합니다.
- 웹훅 없이 진행합니다. 이 서비스는 웹훅이 없어도 대사(`POST /v1/recon/run`)가 조회로 상태를 맞춥니다. `make drill S=lost-webhook`이 그 상황입니다.

웹훅 주소는 `https://(내 주소)/webhooks/portone`, 버전은 V2(Standard Webhooks)로 설정합니다.

## 6. 확인할 것 목록

실제 채널에서 아래를 직접 확인하고 결과를 `docs/limitations.md`의 「확인하지 못한 것」에서 지우세요.

- [ ] `make portone-check`가 「연결됨」
- [ ] 결제창 결제 1건이 `PAID`로 확인됨
- [ ] 금액을 바꿔 결제하면 `MISMATCH`가 됨
- [ ] 부분 취소 1건, 초과 취소가 거절됨
- [ ] 같은 결제 번호로 다시 결제하면 거절됨
- [ ] 빌링키 발급과 등록(`POST /v1/billing-keys`), 빌링키 결제 1건
- [ ] 웹훅의 서명 검증 통과, 틀린 시크릿으로는 거절
- [ ] 응답 시간 제한(기본 10초)이 내 결제사에 맞는지. 포트원은 읽기 제한 시간을 넉넉히 두기를 권합니다

## 7. 운영으로 가기 전에

테스트 채널에서 되는 것과 실제 채널의 계약은 다른 일입니다. 결제사 심사, 정기 결제 계약, 통신판매중개자 고지, 정산 주기는 포트원, 결제사와 직접 확인해야 합니다. 이 문서는 법률 자문이 아닙니다.
