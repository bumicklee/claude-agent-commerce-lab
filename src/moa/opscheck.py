"""v9: 운영 환경의 설정 검사. 틀린 설정으로는 서버도 주기 작업도 시작하지 않는다.

무엇이 틀렸는지 환경 변수의 이름과 이유만 알려 준다. 값은 어디에도 찍지 않는다.
"""

from __future__ import annotations

from typing import Mapping

from moa import config


def problems(settings: config.Settings, environ: Mapping[str, str]) -> list[str]:
    """운영 환경에서 고쳐야 할 설정. 운영 환경이 아니면 빈 목록이다."""
    if not settings.is_production:
        return []
    found = []
    if settings.payment_provider != "portone":
        found.append("PAYMENT_PROVIDER: 운영 환경에서는 가짜 결제사를 쓸 수 없습니다(portone이어야 합니다).")
    else:
        found += [f"{name}: 비어 있거나 실습용 값입니다." for name in settings.portone_missing()]
        if not settings.portone_api_base.startswith("https://"):
            found.append("PORTONE_API_BASE: https 주소여야 합니다.")
    if settings.data_key.startswith("FAKE") or len(settings.data_key) < 32:
        found.append("MOA_DATA_KEY: 실습용 값이거나 32자보다 짧습니다.")
    if settings.database_url == config.DEFAULT_DATABASE_URL or "@127.0.0.1:54329" in settings.database_url:
        found.append("MOA_DATABASE_URL: 실습용 DB 주소입니다.")
    base = environ.get("MOA_BASE_URL", "")
    if not base.startswith("https://"):
        found.append("MOA_BASE_URL: 서비스의 https 주소를 넣어야 합니다(쿠키와 메일의 주소에 씁니다).")
    if "MOA_FAKE_WEBHOOK_SECRET" in environ:
        found.append("MOA_FAKE_WEBHOOK_SECRET: 가짜 결제사용 설정입니다. 운영 환경에서는 지우세요.")
    return found


def require(settings: config.Settings, environ: Mapping[str, str]) -> None:
    found = problems(settings, environ)
    if found:
        raise RuntimeError("운영 환경의 설정이 맞지 않아 시작하지 않습니다.\n- " + "\n- ".join(found))
