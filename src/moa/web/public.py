"""v8: 공개 사이트와 가입, 로그인. 로그인하지 않아도 열리는 화면."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import Response

from moa import errors
from moa.services import accounts, latejoin, pools, webaccounts
from moa.web import core
from moa.web.core import Ctx, WebError, go, render
from moa.web.queries import is_uuid

router = APIRouter(include_in_schema=False)
LEGAL = {
    "terms": ("이용약관", "legal_terms.html"),
    "privacy": ("개인정보 처리방침", "legal_privacy.html"),
    "refund-policy": ("환불 규정", "legal_refund.html"),
}


def _open_pools(ctx: Ctx) -> tuple[list, list]:
    with ctx.rt.db.tx() as conn:
        return pools.list_(conn, status="OPEN"), latejoin.list_open(conn)


@router.get("/")
def home(request: Request) -> Response:
    ctx = core.context(request)
    open_pools, late = _open_pools(ctx)
    return render(ctx, "home.html", pools=open_pools[:3], late=late[:3])


@router.get("/pools")
def pool_list(request: Request) -> Response:
    ctx = core.context(request)
    open_pools, late = _open_pools(ctx)
    return render(ctx, "pools.html", pools=open_pools, late=late)


@router.get("/pools/{pool_id}")
def pool_detail(pool_id: str, request: Request) -> Response:
    ctx = core.context(request)
    if not is_uuid(pool_id):
        raise core.not_found()
    with ctx.rt.db.tx() as conn:
        try:
            pool = pools.get(conn, pool_id)
        except errors.MoaError:
            raise core.not_found() from None
        if pool["status"] == "DRAFT":
            raise core.not_found()
        sku = conn.execute("SELECT code, name, kind, description FROM skus WHERE id = %s", (pool["sku_id"],)).fetchone()
        late = next((r for r in latejoin.list_open(conn) if str(r["id"]) == pool_id), None)
    return render(ctx, "pool.html", pool=pools.view(pool), sku=sku, late=late)


@router.get("/agents")
def agents(request: Request) -> Response:
    return render(core.context(request), "agents.html")


@router.get("/terms")
@router.get("/privacy")
@router.get("/refund-policy")
def legal(request: Request) -> Response:
    title, template = LEGAL[request.url.path.strip("/")]
    return render(core.context(request), template, title=title)


@router.get("/contact")
def contact(request: Request) -> Response:
    return render(core.context(request), "contact.html", topics=webaccounts.TOPICS, sent=request.query_params.get("sent", ""))


@router.post("/contact")
def contact_post(request: Request) -> Response:
    ctx = core.context(request)
    data = core.form(ctx)
    try:
        with ctx.rt.db.tx() as conn:
            number = webaccounts.create_inquiry(conn, email=data.get("email", ""), name=data.get("name", ""), topic=data.get("topic", ""), message=data.get("message", ""))
    except errors.MoaError as exc:
        return render(ctx, "contact.html", status=exc.status, topics=webaccounts.TOPICS, sent="", error=exc.message, old=data)
    return go(f"/contact?sent={number}")


# ---------- 가입과 로그인 ----------


@router.get("/signup")
def signup(request: Request) -> Response:
    ctx = core.context(request)
    if ctx.me:
        return go("/app")
    return render(ctx, "signup.html", kind=request.query_params.get("kind", "BUYER"))


@router.post("/signup")
def signup_post(request: Request) -> Response:
    ctx = core.context(request)
    data = core.form(ctx)
    if data.get("agree") != "yes":
        return render(ctx, "signup.html", status=422, kind=data.get("kind", "BUYER"), error="이용약관과 개인정보 처리방침에 동의해야 가입할 수 있습니다.", old=data)
    try:
        with ctx.rt.db.tx() as conn:
            webaccounts.signup(
                conn, kind=data.get("kind", ""), org_name=data.get("org_name", ""), email=data.get("email", ""), password=data.get("password", ""),
                display_name=data.get("display_name", ""), biz_no=data.get("biz_no", ""), base_url=core.base_url(request),
            )
    except errors.MoaError as exc:
        return render(ctx, "signup.html", status=exc.status, kind=data.get("kind", "BUYER"), error=exc.message, old=data)
    # 이미 가입한 주소여도 같은 화면으로 간다(가입 여부를 알려 주지 않는다).
    return go("/signup/sent")


@router.get("/signup/sent")
def signup_sent(request: Request) -> Response:
    return render(core.context(request), "signup_sent.html")


@router.post("/signup/resend")
def signup_resend(request: Request) -> Response:
    ctx = core.context(request)
    data = core.form(ctx)
    with ctx.rt.db.tx() as conn:
        webaccounts.resend_verification(conn, data.get("email", ""), core.base_url(request))
    return go("/signup/sent")


@router.get("/verify")
def verify(request: Request) -> Response:
    ctx = core.context(request)
    with ctx.rt.db.tx() as conn:
        ok = webaccounts.verify(conn, request.query_params.get("token", ""))
    if ok:
        return go("/login", msg="이메일 확인이 끝났습니다. 로그인해 주세요.")
    return render(ctx, "message.html", status=400, title="확인하지 못했습니다", body="주소가 이미 쓰였거나 기한이 지났습니다. 로그인 화면에서 확인 메일을 다시 받을 수 있습니다.", link=("/login", "로그인 화면으로"))


def _login(request: Request, surface: str, template: str, home: str) -> Response:
    ctx = core.context(request, surface)
    data = core.form(ctx)
    with ctx.rt.db.tx() as conn:
        out = webaccounts.login(conn, email=data.get("email", ""), password=data.get("password", ""), surface=surface, ip=core.client_ip(request))
    if "error" in out:
        status = 429 if out["error"] == "login_locked" else 401
        return render(ctx, template, status=status, error=out["message"], email=data.get("email", ""), unverified=out["error"] == "email_not_verified", next=data.get("next", ""))
    response = go(core.safe_next(data.get("next", ""), home))
    core.set_session(response, ctx, surface, out["token"], accounts.SESSION_HOURS)
    response.delete_cookie(core.CSRF_COOKIE, path="/")
    return response


@router.get("/login")
def login(request: Request) -> Response:
    ctx = core.context(request)
    if ctx.me:
        return go("/app")
    return render(ctx, "login.html", next=request.query_params.get("next", ""))


@router.post("/login")
def login_post(request: Request) -> Response:
    return _login(request, "WEB", "login.html", "/app")


def _logout(request: Request, surface: str, back: str) -> Response:
    ctx = core.context(request, surface)
    core.form(ctx)
    if ctx.me is None:
        return go(back)
    with ctx.rt.db.tx() as conn:
        accounts.logout(conn, ctx.token)
    response = go(back, msg="로그아웃했습니다.")
    core.clear_session(response, surface)
    return response


@router.post("/logout")
def logout(request: Request) -> Response:
    return _logout(request, "WEB", "/")


@router.get("/reset")
def reset(request: Request) -> Response:
    return render(core.context(request), "reset_request.html", sent=request.query_params.get("sent", ""))


@router.post("/reset")
def reset_post(request: Request) -> Response:
    ctx = core.context(request)
    data = core.form(ctx)
    with ctx.rt.db.tx() as conn:
        webaccounts.request_reset(conn, data.get("email", ""), core.base_url(request))
    return go("/reset?sent=1")


def _reset_form(request: Request, token: str, surface: str, login_url: str) -> Response:
    ctx = core.context(request, surface)
    data = core.form(ctx) if request.method == "POST" else {}
    with ctx.rt.db.tx() as conn:
        alive = webaccounts.reset_token_alive(conn, token)
    if not alive:
        return render(ctx, "message.html", status=400, title="쓸 수 없는 주소입니다", body="이미 쓰였거나 30분이 지났습니다. 재설정을 다시 요청해 주세요.", link=("/reset", "다시 요청하기"))
    if request.method == "GET":
        return render(ctx, "reset_form.html", action=request.url.path)
    if data.get("password", "") != data.get("password2", ""):
        return render(ctx, "reset_form.html", status=422, action=request.url.path, error="두 칸의 비밀번호가 다릅니다.")
    try:
        with ctx.rt.db.tx() as conn:
            done = webaccounts.reset_password(conn, token, data.get("password", ""))
    except errors.MoaError as exc:
        return render(ctx, "reset_form.html", status=exc.status, action=request.url.path, error=exc.message)
    if not done:
        raise WebError(400, "쓸 수 없는 주소입니다")
    return go(login_url, msg="비밀번호를 바꿨습니다. 새 비밀번호로 로그인해 주세요.")


@router.get("/reset/{token}")
@router.post("/reset/{token}")
def reset_form(token: str, request: Request) -> Response:
    return _reset_form(request, token, "WEB", "/login")
