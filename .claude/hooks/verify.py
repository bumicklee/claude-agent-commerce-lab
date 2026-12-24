#!/usr/bin/env python3
"""고친 뒤 자동 검사.

PostToolUse(Edit|Write): src/나 tests/의 파이썬 파일을 고쳤으면 빠른 테스트(v0, DB 없이 1초 안)를 돌린다. 실패하면 결과를
표준 오류에 쓰고 종료 코드 2. 도구는 이미 실행됐으므로 되돌리지는 못하고,
결과가 에이전트에게 전달된다.

Stop(--stop): 테스트가 실패하면 종료 코드 2 로 「끝났다」를 막는다. DB가 꺼져 있으면 v1부터의 테스트는 건너뛴다.
이미 한 번 막아서 이어 가는 중(stop_hook_active)이면 그냥 지나간다. 끝없이 돌지 않게.
끝낼 때마다 오래 기다리지 않도록 일을 세 가지로 줄인다.

- 지난번 검사 뒤로 src/와 tests/가 그대로면 다시 돌리지 않는다. 계획만 말하고 끝낼 때는 기다리지 않는다.
- 뒤 버전의 테스트부터 돌리고 첫 실패에서 멈춘다(-x). 지금 만드는 버전이 먼저 검사된다.
- 제한 시간(기본 300초)을 넘기면 멈춘다. 이것은 실패가 아니므로 막지 않고, 다 돌리지 못했다고만 알린다.

SessionStart(--start): 검사 기록이 없으면 지금의 src/와 tests/를 기준으로 적어 둔다. 테스트는 돌리지 않는다.

입력을 읽지 못하면 아무것도 하지 않고 지나간다(종료 코드 0). 이 훅은 막는 장치가 아니라
알려 주는 장치이기 때문이다. 막는 장치인 block_danger.py 와 반대다.

환경 변수: HARNESS_VERIFY_CMD(돌릴 명령을 바꾼다), HARNESS_STOP_TIMEOUT(끝낼 때의 제한 시간, 초).
"""
import hashlib
import json
import os
import shlex
import signal
import subprocess
import sys
from pathlib import Path

DEFAULT_CMD = "uv run pytest -q -x tests/v0"
STOP_TIMEOUT = 300
STATE_FILE = "out/verify-state.json"  # out/ 은 저장소에 올리지 않는다

PASSED, FAILED, NOT_RUN = "passed", "failed", "not_run"


def run_tests(project: Path, default: str = DEFAULT_CMD, timeout: int = 120) -> tuple[str, str]:
    """테스트를 돌린다. 실패(FAILED)와 돌리지 못한 것(NOT_RUN: 시간 초과, 명령 없음)을 구분해 돌려준다."""
    cmd = shlex.split(os.environ.get("HARNESS_VERIFY_CMD", default))
    try:
        # 새 프로세스 묶음으로 띄운다. 시간 초과 때 uv 아래의 pytest까지 함께 멈추기 위해서다.
        proc = subprocess.Popen(cmd, cwd=project, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                start_new_session=True)
    except OSError as exc:
        return NOT_RUN, f"테스트를 돌리지 못했습니다: {exc}"
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (AttributeError, OSError):
            proc.kill()
        proc.communicate()
        return NOT_RUN, f"테스트가 {timeout}초 안에 끝나지 않아 멈췄습니다."
    tail = "\n".join(output.strip().splitlines()[-25:])
    return (PASSED if proc.returncode == 0 else FAILED), tail


def stop_command(project: Path) -> str:
    """끝낼 때 돌릴 명령. 뒤 버전의 테스트부터 적는다."""
    folders = sorted((p.name for p in (project / "tests").glob("v[0-9]*") if p.is_dir()),
                     key=lambda name: int(name[1:]) if name[1:].isdigit() else -1, reverse=True)
    return "uv run pytest -q -x " + " ".join(f"tests/{name}" for name in folders or ["."])


def fingerprint(project: Path) -> str:
    """src/와 tests/의 파일 이름, 크기, 고친 시각을 묶은 값. 하나라도 바뀌면 달라진다."""
    digest = hashlib.sha256()
    for top in ("src", "tests"):
        for path in sorted((project / top).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                stat = path.stat()
                digest.update(f"{path.relative_to(project).as_posix()}|{stat.st_size}|{stat.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def read_state(project: Path) -> dict:
    try:
        return json.loads((project / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(project: Path, mark: str, result: str) -> None:
    try:
        (project / STATE_FILE).parent.mkdir(parents=True, exist_ok=True)
        (project / STATE_FILE).write_text(json.dumps({"fingerprint": mark, "result": result}), encoding="utf-8")
    except OSError:
        pass  # 적지 못하면 다음에 한 번 더 돌 뿐이다


def on_stop(project: Path) -> None:
    mark = fingerprint(project)
    if read_state(project).get("fingerprint") == mark:
        return
    try:
        timeout = int(os.environ.get("HARNESS_STOP_TIMEOUT", STOP_TIMEOUT))
    except ValueError:
        timeout = STOP_TIMEOUT
    result, tail = run_tests(project, stop_command(project), timeout)
    write_state(project, mark, result)
    if result == FAILED:
        print("[verify] 테스트가 실패했습니다. 고친 뒤에 끝내세요.\n" + tail, file=sys.stderr)
        sys.exit(2)
    if result == NOT_RUN:
        # 실패가 아니다. 막지 않고 사람에게만 알린다.
        note = f"[verify] {tail} 실패한 테스트가 있다는 뜻이 아닙니다. 멈추기 전까지 실패는 없었고, 나머지는 확인하지 못했습니다. `make test`로 직접 확인하세요."
        print(json.dumps({"systemMessage": note}, ensure_ascii=False))


def main() -> None:
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        print("[verify] 입력을 읽지 못해 검사를 건너뜁니다.", file=sys.stderr)
        return
    project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or ".").resolve()

    if "--start" in sys.argv:
        if not read_state(project):
            write_state(project, fingerprint(project), NOT_RUN)
        return

    if "--stop" in sys.argv:
        if event.get("stop_hook_active"):
            return
        on_stop(project)
        return

    file_path = str((event.get("tool_input") or {}).get("file_path") or "")
    if not file_path:
        return
    path = Path(os.path.normpath(project / file_path))
    if path.suffix != ".py" or project not in path.parents:
        return
    if path.relative_to(project).parts[0] not in ("src", "tests"):
        return
    result, tail = run_tests(project)
    if result != PASSED:
        print(f"[verify] `{path.relative_to(project)}` 를 고친 뒤 테스트가 실패했습니다.\n" + tail,
              file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
