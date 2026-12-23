#!/usr/bin/env python3
"""고친 뒤 자동 검사.

PostToolUse(Edit|Write): src/나 tests/의 파이썬 파일을 고쳤으면 빠른 테스트(v0, DB 없이 1초 안)를 돌린다. 실패하면 결과를
표준 오류에 쓰고 종료 코드 2. 도구는 이미 실행됐으므로 되돌리지는 못하고,
결과가 에이전트에게 전달된다.

Stop(--stop): 전체 테스트가 실패하면 종료 코드 2 로 「끝났다」를 막는다. DB가 꺼져 있으면 v1부터의 테스트는 건너뛴다.
이미 한 번 막아서 이어 가는 중(stop_hook_active)이면 그냥 지나간다. 끝없이 돌지 않게.

입력을 읽지 못하면 아무것도 하지 않고 지나간다(종료 코드 0). 이 훅은 막는 장치가 아니라
알려 주는 장치이기 때문이다. 막는 장치인 block_danger.py 와 반대다.
"""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

DEFAULT_CMD = "uv run pytest -q -x tests/v0"
STOP_CMD = "uv run pytest -q -x tests"


def run_tests(project: Path, default: str = DEFAULT_CMD, timeout: int = 120) -> tuple[bool, str]:
    cmd = shlex.split(os.environ.get("HARNESS_VERIFY_CMD", default))
    try:
        done = subprocess.run(cmd, cwd=project, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"테스트를 돌리지 못했습니다: {exc}"
    tail = "\n".join((done.stdout + done.stderr).strip().splitlines()[-25:])
    return done.returncode == 0, tail


def main() -> None:
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        print("[verify] 입력을 읽지 못해 검사를 건너뜁니다.", file=sys.stderr)
        return
    project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or ".").resolve()

    if "--stop" in sys.argv:
        if event.get("stop_hook_active"):
            return
        ok, tail = run_tests(project, STOP_CMD, 300)
        if not ok:
            print("[verify] 테스트가 실패했습니다. 고친 뒤에 끝내세요.\n" + tail, file=sys.stderr)
            sys.exit(2)
        return

    file_path = str((event.get("tool_input") or {}).get("file_path") or "")
    if not file_path:
        return
    path = Path(os.path.normpath(project / file_path))
    if path.suffix != ".py" or project not in path.parents:
        return
    if path.relative_to(project).parts[0] not in ("src", "tests"):
        return
    ok, tail = run_tests(project)
    if not ok:
        print(f"[verify] `{path.relative_to(project)}` 를 고친 뒤 테스트가 실패했습니다.\n" + tail,
              file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
