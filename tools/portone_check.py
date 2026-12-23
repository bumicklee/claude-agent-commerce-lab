"""포트원 테스트 채널에 연결되는지 점검한다. 돈이 움직이지 않는 조회 1번만 한다.

    make portone-check

- 키는 .env에서 읽는다. 값은 화면에 찍지 않는다.
- 없는 결제 번호를 조회한다. 「결제 없음」이 돌아오면 인증과 상점 설정이 맞는 것이다.
- 키가 없으면 무엇을 채워야 하는지 알려 주고 0이 아닌 값으로 끝난다.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

PROBE_PAYMENT_ID = "moa-portone-check-no-such-payment"


def check(provider: object) -> tuple[bool, str]:
    """조회 1번으로 연결을 확인한다. (성공 여부, 설명)을 돌려준다."""
    from moa.payments.provider import ProviderError

    try:
        view = provider.get_payment(PROBE_PAYMENT_ID)  # type: ignore[attr-defined]
    except ProviderError as exc:
        if exc.code == "PAYMENT_NOT_FOUND":
            return True, "연결됨: 인증이 통과했고, 없는 결제 번호에 「결제 없음」이 돌아왔습니다."
        if exc.code in ("UNAUTHORIZED", "FORBIDDEN"):
            return False, f"인증 실패({exc.code}): PORTONE_API_SECRET과 PORTONE_STORE_ID가 같은 상점의 V2 값인지 확인하세요."
        if exc.outcome_unknown:
            return False, "응답을 받지 못했습니다: 네트워크와 PORTONE_API_BASE를 확인하세요."
        return False, f"결제사가 오류를 돌려줬습니다({exc.code})."
    return False, f"뜻밖의 응답입니다: 점검용 결제 번호가 이미 있습니다(상태 {view.status})."


def main() -> int:
    from moa import config
    from moa.payments.portone import PortOneProvider

    settings = config.load()
    missing = settings.portone_missing()
    if missing:
        print("포트원 테스트 채널의 값이 없습니다. 실제 서버에는 아무것도 보내지 않았습니다.")
        print("  비어 있거나 실습용 가짜 값인 항목: " + ", ".join(missing))
        print("  1. 포트원 콘솔에서 테스트 채널을 만들고 V2 API 시크릿, 상점 아이디, 채널 키, 웹훅 시크릿을 받습니다.")
        print("  2. .env.example을 .env로 복사하고 그 값을 넣습니다. .env는 저장소에 올리지 않습니다.")
        print("  3. 다시 make portone-check를 실행합니다. 자세한 순서는 docs/portone-setup.md에 있습니다.")
        return 2
    provider = PortOneProvider(api_secret=settings.portone_api_secret, store_id=settings.portone_store_id, channel_key=settings.portone_channel_key, webhook_secret=settings.portone_webhook_secret, base_url=settings.portone_api_base)
    print(f"포트원에 조회 1번을 보냅니다({settings.portone_api_base}). 결제나 취소는 하지 않습니다.")
    passed, message = check(provider)
    print(("  [확인] " if passed else "  [문제] ") + message)
    if passed:
        print("  웹훅 시크릿은 이 점검으로 확인되지 않습니다. 콘솔의 웹훅 테스트 발송으로 확인하세요(docs/portone-setup.md).")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
