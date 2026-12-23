"""저장할 때 암호화하는 값(빌링키)에 쓰는 도구. Fernet(AES-128-CBC + HMAC)을 쓴다."""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken


def _fernet(data_key: str) -> Fernet:
    # 설정의 MOA_DATA_KEY에서 32바이트 열쇠를 만든다. 운영에서는 KMS 같은 열쇠 관리 서비스로 바꾼다(docs/limitations.md).
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(data_key.encode()).digest()))


def seal(data_key: str, plain: str) -> str:
    return _fernet(data_key).encrypt(plain.encode()).decode()


def unseal(data_key: str, cipher: str) -> str:
    try:
        return _fernet(data_key).decrypt(cipher.encode()).decode()
    except InvalidToken:
        raise ValueError("암호문을 풀 수 없습니다. MOA_DATA_KEY가 바뀌었는지 확인하세요.") from None
