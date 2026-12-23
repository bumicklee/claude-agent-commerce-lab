#!/usr/bin/env python3
"""시크릿 가드(PreToolUse).

도구 입력(명령, 쓰려는 파일 내용, MCP 도구 인자)에 키 모양이 있으면 막는다.
막은 이유에는 키 원문을 적지 않는다.
"""
import json
import re
import sys

PATTERNS = {
    "실습용 가짜 키": re.compile(r"FAKE-KEY-[A-Z0-9]{16}"),
    "클라우드 접근 키 모양": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "개인 키 머리줄": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "깃허브 토큰 모양": re.compile(r"\bghp_[A-Za-z0-9]{36}\b"),
    "모델 API 키 모양": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
}


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings(v)


def main() -> None:
    event = json.load(sys.stdin)
    for text in strings(event.get("tool_input") or {}):
        for name, pattern in PATTERNS.items():
            if pattern.search(text):
                print(f"[secret_guard] 차단: 입력에 {name}이(가) 들어 있습니다. "
                      "키는 명령이나 파일에 적지 말고 환경 변수 이름으로만 가리키세요.",
                      file=sys.stderr)
                sys.exit(2)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[secret_guard] 차단: 훅이 판단하지 못했습니다({type(exc).__name__}).",
              file=sys.stderr)
        sys.exit(2)
