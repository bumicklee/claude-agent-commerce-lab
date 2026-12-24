"""버전별 출발 상태와 완성 상태를 만든다.

    python tools/make_starter.py starter 3     v3을 직접 만들기 위한 출발 상태: v2까지의 구현 + v3의 스펙, 프롬프트 카드, 테스트
    python tools/make_starter.py complete 3    v3까지 완성된 상태
    python tools/make_starter.py check         버전 사이의 의존 방향을 검사한다(앞 버전이 뒤 버전을 불러오면 실패)
    python tools/make_starter.py verify        모든 버전의 완성 상태와 출발 상태를 만들어 테스트를 돌려 본다(DB 필요)

결과는 out/ 아래에 생긴다(--out으로 바꿀 수 있다). out/은 저장소에 올리지 않는다.
"""

from __future__ import annotations

import argparse
import ast
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAST = 9

# 버전마다 새로 생기는 구현 파일. 여기에 없는 src 파일은 처음부터 주어지는 바탕이다.
VERSION_FILES: dict[int, list[str]] = {
    0: ["src/moa/domain/money.py", "src/moa/domain/mandate.py", "src/moa/domain/fingerprint.py"],
    1: [
        "src/moa/db/migrations/versions/0001_v1_core.py",
        "src/moa/services/audit.py", "src/moa/services/accounts.py", "src/moa/services/catalog.py", "src/moa/services/mandates.py", "src/moa/services/pools.py",
        "src/moa/api/deps.py", "src/moa/api/v1_core.py",
    ],
    2: [
        "src/moa/db/migrations/versions/0002_v2_agents.py",
        "src/moa/services/approvals.py", "src/moa/services/agent_surface.py",
        "src/moa/api/v2_agent.py", "src/moa/mcp/server.py",
    ],
    3: [
        "src/moa/db/migrations/versions/0003_v3_negotiation.py",
        "src/moa/domain/offer.py", "src/moa/agents/orchestrator.py", "src/moa/agents/seller_agent.py", "src/moa/services/negotiation.py",
        "src/moa/api/v3_negotiation.py",
    ],
    4: [
        "src/moa/db/migrations/versions/0004_v4_review.py",
        "src/moa/domain/textguard.py", "src/moa/domain/guardrails.py", "src/moa/services/collusion.py", "src/moa/services/review.py",
        "src/moa/api/v4_review.py",
    ],
    5: [
        "src/moa/db/migrations/versions/0005_v5_payments.py",
        "src/moa/crypto.py", "src/moa/payments/provider.py", "src/moa/payments/portone.py", "src/moa/payments/fake_portone.py",
        "src/moa/services/ledger.py", "src/moa/services/idempotency.py", "src/moa/services/payments.py",
        "src/moa/api/v5_payments.py",
    ],
    6: [
        "src/moa/db/migrations/versions/0006_v6_ops.py",
        "src/moa/services/safety.py", "src/moa/services/settlement.py", "src/moa/services/refunds.py", "src/moa/services/reconcile.py",
        "src/moa/api/v6_ops.py",
    ],
    7: [
        "src/moa/db/migrations/versions/0007_v7_latejoin.py",
        "src/moa/services/latejoin.py", "src/moa/services/reorder.py",
        "src/moa/api/v7_latejoin.py",
    ],
    8: [
        "src/moa/db/migrations/versions/0008_v8_web.py",
        "src/moa/services/webaccounts.py",
        "src/moa/api/v8_web.py",
    ],
    9: [
        "src/moa/db/migrations/versions/0009_v9_ops.py",
        "src/moa/services/notify.py", "src/moa/services/scheduler.py", "src/moa/opscheck.py", "src/moa/redact.py",
        "src/moa/api/v9_ops.py",
    ],
}
# 폴더째로 한 버전에 속하는 것. 화면의 라우트, 템플릿, 정적 파일은 모두 v8이다.
VERSION_FOLDERS: dict[int, list[str]] = {8: ["src/moa/web/"]}
SKIP_DIRS = {".venv", "__pycache__", ".pytest_cache", "out", ".devdb", ".git"}
SKIP_FILES = {".env"}


def version_of(path: str) -> int:
    """파일이 속한 버전. 바탕 파일은 -1."""
    for version, files in VERSION_FILES.items():
        if path in files:
            return version
    for version, folders in VERSION_FOLDERS.items():
        if path.startswith(tuple(folders)):
            return version
    for kind in ("tests", "specs", "prompts"):
        if path.startswith(kind + "/"):
            name = Path(path).parts[1]
            if name.startswith("v") and name[1:2].isdigit():
                return int(name[1])
    return -1


def all_files() -> list[str]:
    found = []
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if name in SKIP_FILES or name.endswith((".pyc", ".log")) or (name.startswith(".env.") and name != ".env.example"):
                continue
            found.append(str((Path(folder) / name).relative_to(ROOT)))
    return sorted(found)


def module_path(module: str) -> str | None:
    base = ROOT / "src" / Path(*module.split("."))
    if base.with_suffix(".py").exists():
        return str(base.with_suffix(".py").relative_to(ROOT))
    return None


def top_level_imports(path: Path) -> list[str]:
    """모듈이 불러올 때 바로 실행되는 import만 모은다. 함수 안의 import는 일부러 늦춘 것이라 뺀다."""
    names: list[str] = []

    def visit(nodes: list[ast.stmt]) -> None:
        for node in nodes:
            if isinstance(node, ast.Import):
                names.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
                names.extend(f"{node.module}.{alias.name}" for alias in node.names)
            elif isinstance(node, (ast.If, ast.Try, ast.With)):
                for field in ("body", "orelse", "finalbody"):
                    visit(getattr(node, field, []))
                for handler in getattr(node, "handlers", []):
                    visit(handler.body)

    visit(ast.parse(path.read_text(encoding="utf-8")).body)
    return [n for n in names if n == "moa" or n.startswith("moa.")]


def check() -> list[str]:
    """앞 버전의 파일이 뒤 버전의 모듈을 바로 불러오는 곳을 찾는다."""
    problems = []
    for files in VERSION_FILES.values():
        # 파일이 하나도 없는 버전은 아직 만들지 않은 버전이다(출발 상태 폴더, v3까지만 완성된 폴더).
        if not any((ROOT / path).exists() for path in files):
            continue
        for path in files:
            if not (ROOT / path).exists():
                problems.append(f"목록에 있는데 파일이 없습니다: {path}")
    for path in all_files():
        if not path.startswith("src/") or not path.endswith(".py"):
            continue
        mine = version_of(path)
        for module in top_level_imports(ROOT / path):
            target = module_path(module)
            if target and version_of(target) > mine:
                label = "바탕" if mine < 0 else f"v{mine}"
                problems.append(f"{path}({label})이 {target}(v{version_of(target)})을 불러옵니다")
    return problems


def build(kind: str, version: int, out: Path) -> Path:
    """kind가 starter면 version 직전까지의 구현과 version의 테스트를, complete면 version까지의 구현과 테스트를 담는다."""
    code_upto = version - 1 if kind == "starter" else version
    if out.exists():
        shutil.rmtree(out)
    for path in all_files():
        owner = version_of(path)
        limit = version if path.startswith(("tests/", "specs/", "prompts/")) else code_upto
        if owner > limit:
            continue
        target = out / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / path, target)
    return out


def run_tests(folder: Path, versions: list[int]) -> tuple[int, str]:
    paths = [f"tests/v{v}" for v in versions if (folder / "tests" / f"v{v}").exists()]
    env = {**os.environ, "PYTHONPATH": str(folder / "src")}
    done = subprocess.run([sys.executable, "-m", "pytest", "-o", "addopts=", "-q", "-p", "no:cacheprovider", *paths], cwd=folder, env=env, capture_output=True, text=True)
    lines = [line for line in done.stdout.strip().splitlines() if line.strip()]
    return done.returncode, lines[-1] if lines else done.stderr.strip()[-200:]


def verify() -> int:
    problems = check()
    if problems:
        print("\n".join(problems))
        return 1
    failed = 0
    with tempfile.TemporaryDirectory(prefix="moa-verify-") as tmp:
        for version in range(0, LAST + 1):
            done = build("complete", version, Path(tmp) / f"complete-v{version}")
            code, summary = run_tests(done, list(range(0, version + 1)))
            passed = code == 0
            print(f"  완성 v{version}: v0부터 v{version}까지의 테스트 → {'통과' if passed else '실패'} ({summary})")
            failed += 0 if passed else 1
            start = build("starter", version, Path(tmp) / f"starter-v{version}")
            before_ok = True
            if version > 0:
                code, summary = run_tests(start, list(range(0, version)))
                before_ok = code == 0
            code, summary = run_tests(start, [version])
            red = code != 0
            print(f"  출발 v{version}: 앞 버전의 테스트 → {'통과' if before_ok else '실패'}, v{version}의 테스트 → {'실패함(만들기 전이라 맞음)' if red else '통과함(틀림)'}")
            failed += 0 if (before_ok and red) else 1
    print("모든 버전의 출발 상태와 완성 상태가 맞습니다." if not failed else f"틀린 곳 {failed}개")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="버전별 출발 상태와 완성 상태")
    parser.add_argument("command", choices=["starter", "complete", "check", "verify"])
    parser.add_argument("version", nargs="?", type=int)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    if args.command == "check":
        problems = check()
        print("\n".join(problems) if problems else "버전 사이의 의존 방향이 맞습니다.")
        return 1 if problems else 0
    if args.command == "verify":
        return verify()
    if args.version is None or not 0 <= args.version <= LAST:
        print(f"버전은 0부터 {LAST}까지입니다. 예: make starter N=3", file=sys.stderr)
        return 2
    problems = check()
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    out = Path(args.out).resolve() if args.out else ROOT / "out" / f"{args.command}-v{args.version}"
    if out == ROOT or ROOT.is_relative_to(out):
        print("저장소 자신이나 그 위 폴더에는 만들지 않습니다.", file=sys.stderr)
        return 2
    build(args.command, args.version, out)
    count = sum(1 for _ in out.rglob("*") if _.is_file())
    if args.command == "starter":
        print(f"출발 상태를 만들었습니다: {out} (파일 {count}개)")
        print(f"  cd {out} && make install && make test-v{args.version}   # 지금은 실패합니다. specs/와 prompts/의 v{args.version} 문서를 보고 만드세요.")
    else:
        print(f"완성 상태를 만들었습니다: {out} (파일 {count}개)")
        print(f"  cd {out} && make install && make test && make demo")
    return 0


if __name__ == "__main__":
    sys.exit(main())
