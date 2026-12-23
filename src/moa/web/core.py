"""v8: 화면 공통. 세션 쿠키, CSRF, 서버 안에서 API 부르기, 그리기.

규칙
- 화면은 규칙을 다시 검사하지 않는다. `call()`로 같은 앱의 API를 부르고, 거절되면 그 문장을 보여 준다.
- 모든 POST는 `form()`을 지나간다. CSRF 값이 맞지 않으면 403이다.
- 템플릿은 자동 이스케이프다. `|safe`를 쓰지 않는다.
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode

import anyio
import httpx
import jinja2
from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from moa import clock
from moa.runtime import Runtime
from moa.services import webaccounts

HERE = Path(__file__).parent
COOKIES = {"WEB": ("moa_session", "/"), "ADMIN": ("moa_admin", "/admin")}
CSRF_COOKIE = "moa_csrf"
MAX_FORM_BYTES = 64 * 1024
KST = timezone(timedelta(hours=9))

BASE_CSP = {
    "default-src": ["'self'"],
    "img-src": ["'self'", "data:"],
    "style-src": ["'self'"],
    "script-src": ["'self'"],
    "connect-src": ["'self'"],
    "frame-src": ["'none'"],
    "frame-ancestors": ["'none'"],
    "form-action": ["'self'"],
    "base-uri": ["'none'"],
    "object-src": ["'none'"],
}
# 포트원 결제창이 쓰는 주소. 문서를 보고 적은 값이라 테스트 채널에서 확인해야 한다(specs/v8-screens.md의 열린 질문).
PORTONE_CSP = {
    "script-src": ["https://cdn.portone.io"],
    "connect-src": ["https://*.portone.io"],
    "frame-src": ["https://*.portone.io"],
}

LABELS = {
    # 공동구매
    "case:OPEN": "처리 중", "intent:OPEN": "찾는 중", "review:OPEN": "검토 대기",
    "DRAFT": "준비 중", "OPEN": "모집 중", "NEGOTIATING": "협상 중", "LOCKED": "조건 확정", "ORDERED": "발주됨", "FULFILLING": "배송 중", "SETTLED": "정산 완료", "MERGED": "합쳐짐", "CANCELLED": "취소됨",
    # 참여
    "JOINED": "참여함", "PENDING_APPROVAL": "승인 대기", "CONFIRMED": "결제 대기", "PAID": "결제 완료", "RECEIVED": "수령 완료", "WITHDRAWN": "철회함", "EXCLUDED": "제외됨", "REFUNDED": "환불됨",
    # 결제와 환불
    "READY": "결제 전", "REQUESTED": "처리 중", "FAILED": "실패", "UNKNOWN": "확인 중", "MISMATCH": "금액 불일치", "PARTIAL_CANCELLED": "부분 환불", "SUCCEEDED": "완료",
    # 승인, 검토, 분쟁, 정산
    "PENDING": "대기", "APPROVED": "승인", "REJECTED": "거부", "EXPIRED": "기한 지남", "RELEASED": "풀어 줌", "UPHELD": "차단 유지", "DISMISSED": "문제 없음", "CONFIRMED_SIGNAL": "신호 확인",
    "RELEASABLE": "정산 가능", "HELD": "보류", "VOID": "대상 아님", "STOPPED": "지급 멈춤", "RESOLVED": "처리함",
    # 그 밖
    "ACTIVE": "사용 중", "REVOKED": "끊음", "PAUSED": "멈춤", "DELETED": "삭제됨", "ANSWERED": "답변함", "CLOSED": "닫음", "SENT": "보냄", "ACCEPTED": "수락", "DECLINED": "사양",
    "BUYER": "구매자", "SELLER": "공급자", "PLATFORM": "운영자", "OPERATOR": "운영자", "USER": "직접", "AGENT": "에이전트", "REORDER": "정기 구매",
    "CHECKOUT": "결제창", "BILLING_KEY": "등록한 카드", "FULL": "전액", "QUANTITY": "수량", "AMOUNT": "금액",
    "INFO": "알림", "ACTION": "할 일", "URGENT": "긴급", "JOIN": "참여", "LOCK": "조건 확정",
    "OFFER_BLOCKED": "막힌 제안", "SUBSTITUTE_OFFER": "대체품 제안", "COLLUSION_SIGNAL": "담합 신호", "OUTSIDE_TEXT": "바깥 글",
    "RECOVERED": "자동 복구", "KILL_SWITCH": "긴급 정지", "REPORTED": "보고만", "RULE": "규칙", "MODEL": "모델", "MANUAL": "직접 답변",
}
TONES = {
    "OPEN": "ok", "LOCKED": "ok", "PAID": "ok", "RECEIVED": "ok", "SETTLED": "ok", "APPROVED": "ok", "ACTIVE": "ok", "SUCCEEDED": "ok", "RELEASABLE": "ok", "RESOLVED": "ok", "ANSWERED": "ok",
    "PENDING_APPROVAL": "warn", "CONFIRMED": "warn", "PENDING": "warn", "UNKNOWN": "warn", "HELD": "warn", "NEGOTIATING": "warn", "REQUESTED": "warn", "PAUSED": "warn", "ACTION": "warn", "READY": "warn",
    "FAILED": "bad", "MISMATCH": "bad", "CANCELLED": "bad", "REJECTED": "bad", "EXCLUDED": "bad", "STOPPED": "bad", "URGENT": "bad", "KILL_SWITCH": "bad",
}


def _won(value: Any) -> str:
    try:
        return f"{int(value):,}원"
    except (TypeError, ValueError):
        return "-"


def _dt(value: Any, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if not value:
        return "-"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(KST).strftime(fmt)


def _pct(bps: Any) -> str:
    try:
        return f"{int(bps) / 100:.0f}%"
    except (TypeError, ValueError):
        return "-"


def _left(seconds: Any) -> str:
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        return "-"
    if seconds <= 0:
        return "마감"
    days, rest = divmod(seconds, 86400)
    return f"{days}일 {rest // 3600}시간" if days else f"{rest // 3600}시간 {rest % 3600 // 60}분"


env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(HERE / "templates")), autoescape=True, undefined=jinja2.ChainableUndefined, trim_blocks=True, lstrip_blocks=True)
env.filters.update(won=_won, dt=_dt, pct=_pct, left=_left, label=lambda v, kind="": LABELS.get(f"{kind}:{v}", LABELS.get(str(v), str(v))), compact=lambda v: json.dumps(v, ensure_ascii=False, default=str) if isinstance(v, (dict, list)) else str(v), tone=lambda v: TONES.get(str(v), "plain"), short=lambda v: str(v)[:8])
env.globals.update(num=lambda v: f"{int(v):,}" if v is not None else "-")


class WebError(Exception):
    def __init__(self, status: int, title: str, message: str = "") -> None:
        super().__init__(title)
        self.status, self.title, self.message = status, title, message


class Redirect(Exception):
    def __init__(self, url: str) -> None:
        super().__init__(url)
        self.url = url


def not_found() -> WebError:
    return WebError(404, "찾을 수 없는 화면입니다", "주소가 바뀌었거나, 볼 수 없는 자료입니다.")


@dataclass
class Ctx:
    request: Request
    rt: Runtime
    surface: str = "WEB"
    token: str = ""
    me: dict[str, Any] | None = None
    csrf: str = ""
    new_csrf_cookie: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def org_id(self) -> str:
        return str(self.me["org_id"]) if self.me else ""

    @property
    def kind(self) -> str:
        return self.me["org_kind"] if self.me else ""


def runtime(request: Request) -> Runtime:
    return request.app.state.rt


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def base_url(request: Request) -> str:
    """메일에 넣을 서비스 주소. MOA_BASE_URL이 있으면 그것만 쓴다.

    요청의 Host 헤더는 보내는 쪽이 정하는 값이다. 운영 환경에서 그 값을 메일의 주소로 쓰면
    비밀번호 재설정 메일이 엉뚱한 사이트를 가리키게 만들 수 있다. 그래서 v9의 설정 검사가 운영 환경에서 MOA_BASE_URL을 요구한다.
    """
    fixed = os.environ.get("MOA_BASE_URL", "").rstrip("/")
    return fixed or str(request.base_url).rstrip("/")


def context(request: Request, surface: str = "WEB") -> Ctx:
    """요청의 쿠키로 화면의 요청자를 찾는다. 로그인하지 않았으면 me가 None이다."""
    rt = runtime(request)
    name, _ = COOKIES[surface]
    token = request.cookies.get(name, "")
    me = None
    if token:
        with rt.db.tx() as conn:
            me = webaccounts.session(conn, token, surface)
    if me is not None:
        return Ctx(request, rt, surface, token, me, me["csrf_token"])
    csrf = request.cookies.get(CSRF_COOKIE, "")
    fresh = not csrf
    return Ctx(request, rt, surface, "", None, csrf or secrets.token_urlsafe(24), fresh)


def need(request: Request, kind: str | None = None) -> Ctx:
    """로그인한 구매자나 공급자만. 아니면 로그인 화면으로 보낸다."""
    ctx = context(request, "WEB")
    if ctx.me is None:
        raise Redirect("/login?" + urlencode({"next": request.url.path}))
    if kind and ctx.kind != kind:
        label = LABELS[kind]
        raise WebError(403, f"{label} 계정으로만 볼 수 있는 화면입니다", "다른 종류의 계정으로 로그인했습니다.")
    return ctx


def need_admin(request: Request) -> Ctx:
    ctx = context(request, "ADMIN")
    if ctx.me is None:
        raise Redirect("/admin/login")
    return ctx


def form(ctx: Ctx) -> dict[str, str]:
    """POST 본문을 읽고 CSRF 값을 확인한다. 화면의 모든 POST가 지나가는 곳이다."""
    request = ctx.request
    raw = anyio.from_thread.run(request.body)
    if len(raw) > MAX_FORM_BYTES:
        raise WebError(413, "보낸 내용이 너무 큽니다")
    data = {k: v[-1] for k, v in parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True).items()}
    if not webaccounts.same(data.pop("csrf", ""), ctx.csrf if (ctx.me or not ctx.new_csrf_cookie) else ""):
        raise WebError(403, "요청을 확인하지 못했습니다", "화면을 새로 연 뒤 다시 해 주세요. 다른 사이트에서 보낸 요청은 받지 않습니다.")
    return data


def csp_header(extra: dict[str, list[str]] | None = None) -> str:
    merged = {k: list(v) for k, v in BASE_CSP.items()}
    for key, values in (extra or {}).items():
        merged[key] = [v for v in merged.get(key, []) if v != "'none'"] + values
    return "; ".join(f"{k} {' '.join(v)}" for k, v in merged.items())


def render(ctx: Ctx, name: str, *, status: int = 200, csp: dict[str, list[str]] | None = None, **data: Any) -> HTMLResponse:
    request = ctx.request
    html = env.get_template(name).render(
        ctx=ctx, me=ctx.me, csrf=ctx.csrf, path=request.url.path, msg=request.query_params.get("msg", ""), err=request.query_params.get("err", ""),
        now=clock.now(), env_name=ctx.rt.settings.env, **data,
    )
    response = HTMLResponse(html, status_code=status)
    response.headers["Content-Security-Policy"] = csp_header(csp)
    if ctx.me is None and ctx.new_csrf_cookie:
        response.set_cookie(CSRF_COOKIE, ctx.csrf, httponly=True, samesite="lax", secure=ctx.rt.settings.is_production, path="/")
    return response


def set_session(response: Response, ctx: Ctx, surface: str, token: str, hours: int) -> None:
    name, path = COOKIES[surface]
    response.set_cookie(name, token, max_age=hours * 3600, httponly=True, samesite="lax", secure=ctx.rt.settings.is_production, path=path)


def clear_session(response: Response, surface: str) -> None:
    name, path = COOKIES[surface]
    response.delete_cookie(name, path=path)


def go(url: str, *, msg: str = "", err: str = "") -> RedirectResponse:
    """POST 뒤에는 언제나 303으로 돌려보낸다(새로 고침해도 다시 보내지지 않게)."""
    if msg or err:
        url += ("&" if "?" in url else "?") + urlencode({"msg": msg} if msg else {"err": err})
    return RedirectResponse(url, status_code=303)


def safe_next(value: str, default: str) -> str:
    """로그인 뒤에 갈 곳. 우리 사이트 안의 경로만 받는다."""
    return value if value.startswith("/") and not value.startswith("//") and "\\" not in value else default


# ---------- 서버 안에서 API 부르기 ----------


@dataclass
class Result:
    status: int
    data: Any

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def message(self) -> str:
        if isinstance(self.data, dict) and self.data.get("message"):
            return str(self.data["message"])
        if self.status == 422:
            return "입력한 값이 맞지 않습니다. 숫자 칸에는 숫자만 넣어 주세요."
        return f"요청을 처리하지 못했습니다({self.status})."


async def _acall(app: Any, method: str, path: str, token: str, json: Any, params: dict[str, Any] | None, headers: dict[str, str] | None) -> Result:
    send = {"Authorization": f"Bearer {token}", **(headers or {})}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://moa.internal") as client:
        response = await client.request(method, path, json=json, params={k: v for k, v in (params or {}).items() if v not in (None, "")}, headers=send)
    try:
        data = response.json() if response.content else None
    except ValueError:
        data = None
    return Result(response.status_code, data)


def call(ctx: Ctx, method: str, path: str, *, json: Any = None, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> Result:
    """같은 앱의 API를 요청자의 세션으로 부른다. 네트워크로 나가지 않는다."""
    return anyio.from_thread.run(_acall, ctx.request.app, method, path, ctx.token, json, params, headers)


def get(ctx: Ctx, path: str, **params: Any) -> Any:
    """읽기. 404와 403은 「찾을 수 없음」 화면으로 바꾼다."""
    result = call(ctx, "GET", path, params=params)
    if result.status in (403, 404):
        raise not_found()
    if not result.ok:
        raise WebError(result.status, "화면을 그리지 못했습니다", result.message)
    return result.data


def act(ctx: Ctx, method: str, path: str, back: str, done: str, *, json: Any = None, headers: dict[str, str] | None = None) -> RedirectResponse:
    """쓰기. 결과를 한 줄로 알리며 back으로 돌려보낸다."""
    result = call(ctx, method, path, json=json, headers=headers)
    return go(back, msg=done) if result.ok else go(back, err=result.message)


def integer(data: dict[str, str], name: str, label: str, *, required: bool = True) -> int | None:
    raw = data.get(name, "").replace(",", "").replace("원", "").strip()
    if not raw:
        if required:
            raise WebError(422, f"{label} 칸이 비어 있습니다")
        return None
    try:
        return int(raw)
    except ValueError:
        raise WebError(422, f"{label} 칸에는 숫자만 넣어 주세요") from None


def tiers(text: str) -> list[dict[str, int]]:
    """「50:26000, 100:24500」 → 가격 단계."""
    out = []
    for chunk in text.replace("\n", ",").split(","):
        if not chunk.strip():
            continue
        try:
            quantity, price = chunk.split(":")
            out.append({"min_quantity": int(quantity.strip().replace(",", "")), "unit_price": int(price.strip().replace(",", ""))})
        except ValueError:
            raise WebError(422, "가격 단계는 「수량:단가」를 쉼표로 이어 적어 주세요", "예: 50:26000, 100:24500") from None
    return out


def name_skus(ctx: Ctx, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """sku_id만 있는 목록에 상품 이름을 붙인다(화면에 보여 주기 위해서만)."""
    if rows and any("sku_name" not in r for r in rows):
        names = {str(s["id"]): s["name"] for s in get(ctx, "/v1/skus")}
        for row in rows:
            row.setdefault("sku_name", names.get(str(row.get("sku_id")), ""))
    return rows
