# moa 컨테이너 이미지.
# 이 파일은 작성만 했습니다. 이 저장소를 만든 환경에서는 Docker가 꺼져 있어 빌드와 실행을 확인하지 못했습니다.
# 쓰기 전에 `docker build -t moa .`와 `/readyz` 응답을 직접 확인하세요(docs/operations.md의 「컨테이너」).
#
# 같은 이미지로 프로세스 2개를 띄웁니다.
#   웹:   moa serve --port 8000        (MOA_HOST=0.0.0.0, 앞에 TLS를 끝내는 프록시를 둔다)
#   작업: moa tick --loop 300          (주기 작업. 1개만 띄운다. 2개가 떠도 잠금 때문에 겹쳐 돌지는 않는다)
# 스키마는 배포할 때 `moa migrate`를 1번 돌려 올립니다. 웹 프로세스가 스스로 올리지 않습니다.

FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

FROM python:3.12-slim
RUN useradd --system --uid 10001 --no-create-home moa
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/src /app/src
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 MOA_HOST=0.0.0.0
USER moa
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --retries=3 CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"]
CMD ["moa", "serve", "--port", "8000"]
