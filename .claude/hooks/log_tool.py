#!/usr/bin/env python3
"""기록 훅: 지나가는 도구 호출을 한 줄씩 적는다. 아무것도 막지 않는다.

기록은 out/tool-log.jsonl 에 쌓인다. 긴 값은 앞부분만 남긴다. 파일 내용이나 키가
기록 파일로 그대로 옮겨 가지 않게 하기 위해서다. 그래도 명령에 적힌 값은 남으므로
이 기록 파일은 저장소에 올리지 않는다(out/ 은 .gitignore 에 있다).

이 훅은 어떤 경우에도 종료 코드 0 으로 끝난다. 기록이 실패했다고 일을 막지는 않는다.
"""
import json
import os
import sys
import time
from pathlib import Path

MAX_LEN = 200  # 값 하나에서 남기는 글자 수


def shorten(value):
    if isinstance(value, str):
        return value if len(value) <= MAX_LEN else value[:MAX_LEN] + f"...(총 {len(value)}자)"
    if isinstance(value, dict):
        return {k: shorten(v) for k, v in value.items()}
    if isinstance(value, list):
        return [shorten(v) for v in value[:20]]
    return value


def main() -> None:
    event = json.load(sys.stdin)
    project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or ".")
    log = project / "out" / "tool-log.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    line = {"time": time.strftime("%H:%M:%S"), "tool_name": event.get("tool_name"),
            "tool_input": shorten(event.get("tool_input"))}
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # 기록 실패는 알리기만 한다
        print(f"[log_tool] 기록하지 못했습니다({type(exc).__name__}: {exc})", file=sys.stderr)
    sys.exit(0)
