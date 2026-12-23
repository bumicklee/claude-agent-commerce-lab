#!/usr/bin/env python3
"""위험 명령 막기 훅(PreToolUse).

표준 입력으로 받은 JSON 에서 tool_name 과 tool_input 을 꺼내 규칙 표와 비교한다.
막을 때는 이유를 표준 오류에 쓰고 종료 코드 2 로 끝낸다.
이유는 에이전트에게 전달되므로, 대신 할 수 있는 일을 함께 적는다.

한계: 명령의 글자를 보는 검사다. 다른 글자로 같은 일을 하면 지나간다
(스크립트 파일에 적어 실행하기, find 의 삭제 옵션, 다른 언어로 지우기 등).
그래서 권한 규칙, 샌드박스와 함께 쓴다. 막지 못하는 것은 .claude/README.md에 적어 둔다.
"""
import json
import os
import re
import shlex
import sys
import tomllib
from pathlib import Path

RULES = Path(os.environ.get("HARNESS_RULES") or Path(__file__).parent / "rules" / "danger.toml")
# 다른 명령을 감싸 실행하는 낱말. 벗겨 내고 그 뒤의 명령을 본다.
WRAPPERS = {"sudo", "command", "env", "nohup", "time", "exec", "xargs", "builtin", "nice"}
SHELLS = {"sh", "bash", "zsh", "dash"}
MAX_DEPTH = 3


def block(reason: str) -> None:
    print(f"[block_danger] 차단: {reason}", file=sys.stderr)
    sys.exit(2)


def inside(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def split_command(command: str) -> list[str]:
    """명령을 이어 붙이는 기호에서 자른다. 따옴표 안의 글자는 자르지 않는다.

    작은따옴표 안은 글자 그대로다. 큰따옴표 안에서도 $( 와 ` 는 명령을 실행하므로 자른다.
    """
    parts, buf, quote, i = [], [], "", 0
    while i < len(command):
        ch = command[i]
        if quote == "'":
            quote = "" if ch == "'" else quote
            buf.append(ch)
        elif ch == "\\" and i + 1 < len(command):
            buf.append(command[i:i + 2])
            i += 1
        elif ch == "`" or command.startswith("$(", i):
            parts.append("".join(buf))
            buf = []
            i += 1 if ch == "$" else 0
        elif quote == '"':
            quote = "" if ch == '"' else quote
            buf.append(ch)
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif ch in ";|&\n(){}":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def check_rm(segment: str, cwd: Path, project: Path, safe_dirs: list[Path], depth: int = 0) -> None:
    try:
        words = shlex.split(segment)
    except ValueError:
        # 따옴표가 조각 사이에 걸친 경우다. 삭제 명령이 없으면 이 훅이 볼 일이 아니다.
        if not re.search(r"(^|[\s/])rm(\s|$)", segment):
            return
        block("명령을 해석할 수 없습니다. 따옴표를 확인하고 더 단순하게 써 주세요.")
    # sudo, env, xargs 같은 낱말과 그 옵션, 환경 변수 대입(A=1)을 벗겨 낸다.
    via_xargs = "xargs" in words[:3]
    while words and (words[0] in WRAPPERS or re.fullmatch(r"\w+=.*", words[0])
                     or words[0].startswith("-") or words[0].isdigit()):
        words = words[1:]
    if not words:
        return
    name = Path(words[0]).name
    if name in SHELLS or name == "eval":
        # sh -c "..." 와 eval "..." 은 안에 든 명령을 다시 본다.
        inner = [w for w in words[1:] if not w.startswith("-")]
        if inner and depth < MAX_DEPTH:
            check_command(" ".join(inner) if name == "eval" else inner[0], cwd, project, safe_dirs, depth + 1)
        elif inner:
            block("명령이 여러 번 감싸져 있어 판단할 수 없습니다. 풀어서 한 줄씩 실행해 주세요.")
        return
    if name != "rm":
        return
    flags = [w for w in words[1:] if w.startswith("-")]
    targets = [w for w in words[1:] if not w.startswith("-")]
    recursive = any(f == "--recursive" or (not f.startswith("--") and re.search("[rR]", f))
                    for f in flags)
    if via_xargs and recursive:
        block("xargs 로 넘기는 폴더 전체 삭제는 무엇이 지워질지 미리 알 수 없습니다. 지울 경로를 직접 적어 주세요.")
    for target in targets:
        if target.startswith("~") or "$" in target:
            block(f"`{target}` 는 저장소 밖일 수 있습니다. 저장소 안의 경로를 정확히 적어 주세요.")
        clean = re.split(r"[*?\[]", target)[0] or "."
        path = Path(os.path.normpath(cwd / clean))
        if not inside(path, project):
            block(f"`{target}` 는 저장소 밖입니다. 삭제는 저장소 안에서만 합니다.")
        if recursive and not any(inside(path, d) for d in safe_dirs):
            names = ", ".join(str(d.relative_to(project)) + "/" for d in safe_dirs)
            block(f"`{target}` 폴더 전체 삭제는 {names} 안에서만 합니다. "
                  "지울 파일을 하나씩 지정하거나 `git rm` 을 쓰세요.")


def check_command(command: str, cwd: Path, project: Path, safe_dirs: list[Path], depth: int = 0) -> None:
    for segment in split_command(command):
        check_rm(segment, cwd, project, safe_dirs, depth)


def main() -> None:
    event = json.load(sys.stdin)
    tool = event.get("tool_name", "")
    tool_input = event.get("tool_input") or {}
    project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or ".").resolve()
    cwd = Path(event.get("cwd") or project).resolve()

    with RULES.open("rb") as f:
        rules = tomllib.load(f)

    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        file_path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        path = Path(os.path.normpath(cwd / file_path))
        for prefix in rules.get("protected_paths", []):
            if inside(path, Path(os.path.normpath(project / prefix))):
                block(f"`{prefix}` 아래는 사람이 고칩니다. 고쳐야 한다고 생각하면 "
                      "고치지 말고 이유를 설명해 주세요.")
        return

    if tool != "Bash":
        return
    command = str(tool_input.get("command") or "")
    for rule in rules.get("pattern", []):
        if re.search(rule["regex"], command):
            block(rule["reason"])
    safe_dirs = [Path(os.path.normpath(project / d)) for d in rules.get("safe_delete_dirs", [])]
    check_command(command, cwd, project, safe_dirs)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # 규칙 파일이 없거나 입력이 깨졌을 때: 모르면 막는다
        print(f"[block_danger] 차단: 훅이 판단하지 못했습니다({type(exc).__name__}: {exc}). "
              "사람에게 알려 주세요.", file=sys.stderr)
        sys.exit(2)
