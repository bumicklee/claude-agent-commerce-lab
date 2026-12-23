"""API 공통: 요청에서 실행 환경과 요청자를 꺼낸다."""

from __future__ import annotations

from fastapi import Request

from moa import errors, hooks
from moa.auth import Actor
from moa.runtime import Runtime
from moa.services import accounts


def runtime(request: Request) -> Runtime:
    return request.app.state.rt


def bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise errors.unauthorized()
    return token.strip()


def actor(request: Request) -> Actor:
    """Authorization 헤더로 요청자를 찾는다. 사람의 세션 토큰 또는 에이전트 키."""
    token = bearer(request)
    rt = runtime(request)
    with rt.db.tx() as conn:
        found = accounts.actor_for_session(conn, token) if token.startswith("moa_sess_") else None
        if found is None:
            for resolve in hooks.handlers("auth.token"):  # v2가 에이전트 키 확인을 등록한다
                found = resolve(conn, token)
                if found is not None:
                    break
    if found is None:
        raise errors.unauthorized()
    request.state.actor = found
    return found
