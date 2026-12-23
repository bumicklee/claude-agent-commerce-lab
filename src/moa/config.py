"""설정. 환경 변수에서만 읽는다. 값은 로그에 남기지 않는다."""

from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_DATABASE_URL = "postgresql://moa@127.0.0.1:54329/moa"
DEV_DATA_KEY = "FAKE-data-key-for-local-practice-only"
DEV_WEBHOOK_SECRET = "whsec_RkFLRS13ZWJob29rLXNlY3JldC1mb3ItbGFi"


@dataclass(frozen=True)
class Settings:
    env: str
    database_url: str
    data_key: str
    payment_provider: str
    fake_webhook_secret: str
    llm: str
    llm_model: str
    fee_bps: int
    portone_api_secret: str = ""
    portone_store_id: str = ""
    portone_channel_key: str = ""
    portone_webhook_secret: str = ""
    portone_api_base: str = "https://api.portone.io"

    def portone_missing(self) -> list[str]:
        """포트원 연결에 필요한데 비어 있거나 실습용 가짜 값인 환경 변수의 이름."""
        values = {
            "PORTONE_API_SECRET": self.portone_api_secret,
            "PORTONE_STORE_ID": self.portone_store_id,
            "PORTONE_CHANNEL_KEY": self.portone_channel_key,
            "PORTONE_WEBHOOK_SECRET": self.portone_webhook_secret,
        }
        return [name for name, value in values.items() if not value or value.startswith("FAKE")]

    @property
    def is_production(self) -> bool:
        return self.env == "production"


def load() -> Settings:
    env = os.environ.get("MOA_ENV", "development")
    data_key = os.environ.get("MOA_DATA_KEY", "")
    if not data_key:
        if env == "production":
            raise RuntimeError("운영 환경에서는 MOA_DATA_KEY가 있어야 합니다.")
        data_key = DEV_DATA_KEY
    if env == "production" and data_key.startswith("FAKE"):
        raise RuntimeError("운영 환경에서 실습용 MOA_DATA_KEY를 쓸 수 없습니다.")
    fee_bps = int(os.environ.get("MOA_FEE_BPS", "350"))
    if not 0 <= fee_bps <= 3000:
        raise RuntimeError("MOA_FEE_BPS는 0 이상 3000 이하여야 합니다.")
    return Settings(
        env=env,
        database_url=os.environ.get("MOA_DATABASE_URL", DEFAULT_DATABASE_URL),
        data_key=data_key,
        payment_provider=os.environ.get("PAYMENT_PROVIDER", "fake"),
        fake_webhook_secret=os.environ.get("MOA_FAKE_WEBHOOK_SECRET", DEV_WEBHOOK_SECRET),
        llm=os.environ.get("MOA_LLM", "fake"),
        llm_model=os.environ.get("MOA_LLM_MODEL", "claude-opus-5-5"),
        fee_bps=fee_bps,
        portone_api_secret=os.environ.get("PORTONE_API_SECRET", ""),
        portone_store_id=os.environ.get("PORTONE_STORE_ID", ""),
        portone_channel_key=os.environ.get("PORTONE_CHANNEL_KEY", ""),
        portone_webhook_secret=os.environ.get("PORTONE_WEBHOOK_SECRET", ""),
        portone_api_base=os.environ.get("PORTONE_API_BASE", "https://api.portone.io"),
    )
