# moa: 에이전트 공동구매 플랫폼(학습용 참고 구현)
# 실제 결제, 실제 송금, 실제 메일은 없습니다. 모든 서버는 127.0.0.1에서만 뜹니다.

UV ?= uv
PY := $(UV) run python
N ?= 1
UPTO ?= 99
PORT ?= 8000

# .env가 있으면 읽습니다. 저장소에는 .env.example만 둡니다.
ifneq (,$(wildcard .env))
include .env
export
endif

.PHONY: help doctor install db-up db-down migrate seed run test demo starter complete drill portone-check tick outbox screens eval pnl clean

help:
	@echo "make doctor         환경 점검"
	@echo "make install        의존성 설치(uv sync)"
	@echo "make db-up          로컬 PostgreSQL 띄우기(127.0.0.1:54329)"
	@echo "make db-down        로컬 PostgreSQL 내리고 데이터 지우기"
	@echo "make test           모든 테스트"
	@echo "make test-v3        v3 테스트만(v0부터 v9까지)"
	@echo "make demo           처음부터 끝까지 시연(UPTO=3이면 v3까지)"
	@echo "make seed           실습용 DB에 샘플 데이터 넣기"
	@echo "make run            HTTP API와 화면 띄우기(127.0.0.1:$(PORT))"
	@echo "make tick           주기 작업 1번 돌리기(v9). 운영에서는 5분마다"
	@echo "make outbox         발송함 보기(v8). 실제 메일은 나가지 않습니다"
	@echo "make screens        주요 화면을 docs/screens/에 찍기(헤드리스 크롬, 127.0.0.1만)"
	@echo "make starter N=3    v3을 직접 만들기 위한 출발 상태(out/starter-v3)"
	@echo "make complete N=3   v3까지 완성된 상태(out/complete-v3)"
	@echo "make mission-3      3부 미션 채점(3, 4, 5)"
	@echo "make drill S=lost-webhook   장애 훈련(S 없이 실행하면 목록)"
	@echo "make eval           협상 평가 시나리오 9개 돌리기(EVAL_ARGS=--show로 기록까지)"
	@echo "make pnl            손익 계산기(예시 숫자. PNL_ARGS=\"--pools 40\"로 바꿔서)"
	@echo "make portone-check  포트원 테스트 채널 연결 점검(돈이 움직이지 않는 조회 1번)"

doctor:
	@$(PY) tools/doctor.py

install:
	$(UV) sync

db-up:
	@$(PY) tools/devdb.py up

db-down:
	@$(PY) tools/devdb.py down

migrate:
	$(UV) run moa migrate

seed: migrate
	@$(PY) tools/seed.py

run: migrate
	$(UV) run moa serve --port $(PORT)

test:
	@$(PY) tools/devdb.py status >/dev/null || (echo "PostgreSQL이 꺼져 있습니다. make db-up을 먼저 실행하세요. DB 없이 도는 것은 make test-v0뿐입니다." && exit 1)
	$(UV) run pytest -o addopts="" -q

test-v0:
	$(UV) run pytest -o addopts="" -q tests/v0

test-v%:
	@$(PY) tools/devdb.py status >/dev/null || (echo "PostgreSQL이 꺼져 있습니다. make db-up을 먼저 실행하세요." && exit 1)
	$(UV) run pytest -o addopts="" -q tests/v$*

demo:
	@$(PY) tools/demo.py --upto $(UPTO)

starter:
	@$(PY) tools/make_starter.py starter $(N) $(if $(OUT),--out $(OUT),)

complete:
	@$(PY) tools/make_starter.py complete $(N) $(if $(OUT),--out $(OUT),)

mission-%:
	@$(PY) tools/mission.py $*

drill:
	@$(PY) tools/drill.py $(S)

portone-check:
	@$(PY) tools/portone_check.py

tick: migrate
	$(UV) run moa tick

outbox:
	@$(PY) tools/outbox.py $(if $(TO),--to $(TO),)

screens:
	@$(PY) tools/screens.py

eval:
	@$(PY) tools/eval_negotiation.py $(EVAL_ARGS)

pnl:
	@$(PY) tools/unit_economics.py $(PNL_ARGS)

clean:
	rm -rf out .pytest_cache
	find . -name __pycache__ -not -path "./.venv/*" -prune -exec rm -rf {} +
