"""기업 인증 라우트.

```
GET      /api/auth/provider          현재 provider와 설정 상태 (진단)
GET      /api/auth/sso/init          SWP 로그인 URL 발급
GET|POST /api/auth/sso/valid         SWP 콜백 — ssoToken 검증 + 세션 발급
POST     /api/auth/dev-login         사내망 밖 개발용 우회 (기본 꺼짐)
GET      /api/auth/me                내 세션 상태
```

신원 확인 뒤 **사용자 upsert → 승인 판정 → 세션 발급**까지 이어진다. 승인 대기·
거절 사용자에게는 토큰을 주지 않는다 — 토큰이 있으면 통과하는 구조라, 여기서
막지 않으면 뒤에서 다시 막을 자리가 마땅치 않다.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from api.features.accounts import store as accounts
from api.features.auth.config import (
    AuthProvider,
    SwpSettings,
    auth_provider,
    callback_allowlist,
    is_allowed_callback,
)
from api.features.auth.dev_login import DevLoginSettings, is_loopback
from api.features.auth.dev_login import describe as describe_dev_login
from api.features.auth.swp import build_redirect_url, validate_sso_token
from api.features.auth.tokens import (
    TokenError,
    issue_token,
    jwt_secret_configured,
    token_ttl_seconds,
    verify_token,
)
from api.platform.ai_gateway import describe as describe_ai_gateway
from api.platform.embeddings import describe as describe_embeddings
from api.platform.identity.auth_guard import auth_enforced
from api.platform.identity.connection_binding import binding_enabled
from api.platform.observability.request_logging import http_context
from api.platform.observability.smart_logger import SmartLogger

router = APIRouter(prefix="/api/auth", tags=["auth"])


class FigmaExchangeRequest(BaseModel):
    code: str


@router.post("/figma-pair")
async def create_figma_pair(request: Request) -> dict:
    """로그인한 사용자가 현재 프로젝트에 대해 5분짜리 연결 코드를 발급한다."""
    from api.features.auth.figma_pairing import create_code
    from api.features.projects import store as projects

    raw = request.headers.get("authorization") or ""
    try:
        claims = verify_token(raw[7:].strip() if raw[:7].lower() == "bearer " else None)
    except TokenError as exc:
        raise HTTPException(401, "로그인이 필요합니다.") from exc
    if claims.get("scope") or not claims.get("approved"):
        raise HTTPException(403, "일반 사용자 세션이 필요합니다.")
    graph = (request.headers.get("x-project-graph") or "").strip()
    allowed = next((p for p in projects.list_projects(str(claims["sub"])) if p["graph"] == graph), None)
    if not allowed or allowed.get("level") not in ("write", "admin"):
        raise HTTPException(403, "선택한 프로젝트에 쓰기 권한이 없습니다.")
    code, ttl = create_code(claims, graph)
    return {"code": code, "expiresInSeconds": ttl}


@router.post("/figma-exchange")
async def exchange_figma_pair(body: FigmaExchangeRequest) -> dict:
    """Figma 플러그인이 코드를 한 번 교환해 제한된 토큰을 받는다."""
    from api.features.auth.figma_pairing import exchange_code

    result = exchange_code(body.code.strip())
    if not result:
        raise HTTPException(401, "연결 코드가 만료됐거나 이미 사용됐습니다.")
    token, graph = result
    return {"token": token, "projectGraph": graph}


def _require_swp() -> SwpSettings:
    if auth_provider() is not AuthProvider.SWP:
        raise HTTPException(
            status_code=404,
            detail="SWP SSO 가 활성화돼 있지 않습니다. AUTH_PROVIDER=swp 로 설정하세요.",
        )
    settings = SwpSettings.from_env()
    missing = [name for name, value in (
        ("SWP_SSO_REDIRECT_URL", settings.redirect_url),
        ("SWP_SSO_VALID_CHECK_URL", settings.valid_check_url),
        ("SWP_SSO_LOGIN_URL", settings.login_url),
    ) if not value]
    if missing:
        # 주소 기본값은 코어에 없다 — 고객 확장(ROBO_CUSTOMER)의 프로필이나 .env 가 준다.
        raise HTTPException(
            status_code=503,
            detail="SWP SSO 주소가 비었습니다: " + ", ".join(missing)
            + " — ROBO_CUSTOMER 확장 프로필이나 .env 로 지정하세요.",
        )
    return settings


@router.get("/provider")
async def get_provider() -> dict:
    """현재 인증 설정 상태. 비밀값은 담지 않는다.

    LLM 라우팅 상태를 함께 반환한다 — 사내 게이트웨이 전환은 인증과 함께
    설정되므로, 한 번에 확인할 수 있어야 현장에서 오설정을 빨리 잡는다.
    """
    provider = auth_provider()
    enforced = auth_enforced()
    payload: dict = {
        "provider": provider.value,
        "enterprise": provider is not AuthProvider.NONE,
        "callbackAllowlist": callback_allowlist(),
        "embeddings": describe_embeddings(),
        # AI 호출 여섯 갈래가 지금 어디를 보는가. 옮겨지지 않는 갈래를
        # 이름으로 부르는 것이 이 값의 목적이다 — 조용히 초록이면 안 된다.
        "aiGateway": describe_ai_gateway(),
        # 우회로가 열려 있으면 진단에서 바로 보여야 한다. 조용히 열린 채로 두는
        # 것이 이 기능의 유일한 실패 방식이다.
        "devLogin": describe_dev_login(),
        # 인증을 안 쓰는 판(provider none · 강제 안 함 — lite)에는 계정 스키마(app_auth_policy)가
        # 없다. 거기서 읽으면 UndefinedTable 500 이고, 화면은 "인증 설정을 확인하는 중" 에서
        # 영영 못 넘어간다(lite 0.1.5 설치본, 2026-11-19). 승인제도 인증이 있어야 뜻이 있다.
        "approvalRequired": accounts.approval_enabled() if (enforced or provider is not AuthProvider.NONE) else False,
        "jwtSecretConfigured": jwt_secret_configured(),
        "sessionTtlSeconds": token_ttl_seconds(),
        # 화면이 로그인 게이트를 걸지 말지 정하는 값. 서버가 강제하지 않는데
        # 화면만 막으면 쓰던 사람이 갑자기 못 들어온다.
        "enforce": enforced,
        "bindConnection": binding_enabled(),
    }

    if provider is AuthProvider.SWP:
        settings = SwpSettings.from_env()
        payload["swp"] = {
            "redirectUrl": settings.redirect_url,
            "validCheckUrl": settings.valid_check_url,
            "loginUrl": settings.login_url,
            "fieldIndexes": {
                "id": settings.idx_id,
                "empno": settings.idx_empno,
                "displayName": settings.idx_display_name,
                "mail": settings.idx_mail,
                "dept": settings.idx_dept,
            },
            "emailFallbackDomain": settings.email_fallback_domain,
        }
    return payload


@router.get("/sso/init")
async def sso_init(request: Request, callbackUrl: str = Query(..., min_length=1)) -> dict:
    """SWP 로그인 페이지 URL 을 발급한다.

    `callbackUrl` 은 허용 목록으로 검증한다. 검증 없이 그대로 실으면 SWP 를
    경유한 Open Redirect 가 된다.
    """
    settings = _require_swp()

    if not is_allowed_callback(callbackUrl):
        SmartLogger.log(
            "WARN",
            "Rejected SSO callback URL outside the allowlist.",
            category="auth.sso.callback_rejected",
            params={**http_context(request), "callback_url": callbackUrl},
        )
        raise HTTPException(status_code=400, detail="허용되지 않은 callbackUrl 입니다.")

    return {"redirectUrl": build_redirect_url(settings, callbackUrl)}


async def _handle_valid(request: Request, sso_token: str | None) -> RedirectResponse | HTMLResponse:
    settings = _require_swp()

    # 토큰이 없거나 검증에 실패하면 **우리 화면**으로 되돌린다 (2026-11-23).
    # 전에는 기준 구현대로 SWP 로그인 홈(`SWP_SSO_LOGIN_URL` = portal.example.com, EP 메인)으로 보냈다 —
    # 포스코 현장: "로그인은 되는데 SWP 가 EP 메인을 돌려준다"(MSAEZ 는 MSAEZ 화면이 뜬다).
    # 화면은 `?sso=` 를 보고 한 번 더 SSO 를 시도한다 — SWP 세션이 이제 있으므로 대개 바로 돌아온다.
    if not sso_token:
        SmartLogger.log(
            "WARN",
            "SWP SSO callback without ssoToken.",
            category="auth.sso.missing_token",
            # 값은 남기지 않는다 — SWP 가 무엇을 어떤 이름으로 보냈는지만(현장 원인 확인용).
            params={**http_context(request), **await _callback_shape(request)},
        )
        return RedirectResponse("/?sso=missing", status_code=302)

    user, raw = await validate_sso_token(settings, sso_token)

    if user is None:
        SmartLogger.log(
            "WARN",
            "SWP SSO validation failed.",
            category="auth.sso.invalid",
            # 원문은 사용자 정보를 포함하므로 길이만 남긴다. 필드 순서 확인이
            # 필요하면 SWP_SSO_LOG_RAW 로 한시적으로 켠다.
            params={**http_context(request), "raw_length": len(raw or "")},
        )
        return RedirectResponse("/?sso=invalid", status_code=302)

    SmartLogger.log(
        "INFO",
        "SWP SSO validated.",
        category="auth.sso.validated",
        params={**http_context(request), "empno": user.empno, "username": user.username},
    )

    return sso_landing(_sign_in(request, user.to_dict(), source="swp"))


async def _callback_shape(request: Request) -> dict:
    """SWP 콜백에 무엇이 왔는지 — **이름만**(값 없음). 토큰이 다른 이름으로 오는지 현장에서 보려고."""
    form_keys: list[str] = []
    if request.method == "POST":
        try:
            form_keys = sorted((await request.form()).keys())
        except Exception:
            form_keys = ["<form parse failed>"]
    return {
        "method": request.method,
        "query_keys": sorted(request.query_params.keys()),
        "form_keys": form_keys,
        "cookie_names": sorted(request.cookies.keys()),
    }


SSO_STASH_KEY = "robo.auth.sso"


def sso_landing(payload: dict) -> HTMLResponse:
    """SWP 콜백의 응답 — 세션 결과를 화면(SPA)에 넘기고 `/` 로 간다.

    이 주소는 **브라우저가 SWP 에서 이동해 오는 곳**이다(fetch 가 아니다). JSON 을
    그대로 돌려주면 그 JSON 이 화면에 날것으로 뜨고 거기서 멈춘다 — 2026-11-13 현장.

    결과는 같은 탭의 `sessionStorage` 에 한 번 놓고, SPA 가 부팅 때 꺼내 지운다
    (`auth.store.js` `refresh()`). 토큰을 URL 에 싣지 않는다 — 기록·Referer 에 남는다.
    승인 대기·거절이면 토큰 없이 상태만 넘어가 화면이 안내를 띄운다.
    """
    data = json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")
    html = (
        "<!doctype html><meta charset=\"utf-8\"><title>Robo Architect</title>"
        "<script>try{sessionStorage.setItem(" + json.dumps(SSO_STASH_KEY) + ","
        + json.dumps(data) + ")}catch(e){}location.replace('/')</script>"
        "<noscript>JavaScript 가 꺼져 있어 로그인을 마칠 수 없습니다.</noscript>"
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.get("/sso/valid")
async def sso_valid_get(request: Request, ssoToken: str | None = Query(default=None)):
    return await _handle_valid(request, ssoToken)


@router.post("/sso/valid")
async def sso_valid_post(request: Request, ssoToken: str | None = Form(default=None)):
    # SWP EP 는 보통 form POST 로 되돌려보내지만 환경에 따라 GET 으로 오는
    # 사례가 있어 양쪽을 모두 받는다 (기준 구현과 동일).
    return await _handle_valid(request, ssoToken)


# ── 세션 발급 ────────────────────────────────────────────────────────

def _sign_in(request: Request, identity: dict, source: str) -> dict:
    """확인된 신원으로 사용자를 만들고 세션을 준다.

    승인 대기·거절이면 **토큰을 주지 않는다.** 상태만 돌려주어 화면이 안내를
    띄우게 한다. 토큰을 주고 나중에 막는 구조는 막을 자리를 하나 더 만든다.
    """
    try:
        user = accounts.upsert_from_sso(identity)
    except accounts.AuthorityNotInitialized as exc:
        raise HTTPException(status_code=503, detail={"code": "AUTH_NOT_INITIALIZED",
                                                   "message": str(exc)}) from exc
    except Exception as exc:  # 저장소가 없거나 붙지 못하는 경우
        SmartLogger.log(
            "ERROR", "사용자 저장소에 접근하지 못해 로그인을 마치지 못했다.",
            category="auth.signin.store_unavailable",
            params={**http_context(request), "error": str(exc)[:200], "source": source},
        )
        raise HTTPException(status_code=503, detail="사용자 저장소에 접근할 수 없습니다.")

    status = accounts.resolve_status(user)
    approved = accounts.is_approved(user)
    SmartLogger.log(
        "INFO", "로그인 처리됨.",
        category="auth.signin",
        params={
            **http_context(request), "uid": user.get("uid"), "status": status,
            "role": accounts.resolve_role(user), "source": source,
        },
    )
    payload = {
        "authenticated": approved,
        "status": status,
        "user": {
            "uid": user.get("uid"),
            "displayName": user.get("displayName"),
            "department": user.get("department"),
            "role": accounts.resolve_role(user),
            "status": status,
            "source": source,
        },
    }
    if approved:
        payload["accessToken"] = issue_token(user, source=source)
        payload["expiresIn"] = token_ttl_seconds()
    return payload


@router.post("/dev-login")
async def dev_login(
    request: Request,
    loginId: str = Form(...),
    password: str = Form(...),
) -> dict:
    """사내망 밖에서 쓰는 우회 로그인.

    SWP 는 사내망에서만 응답하므로, 밖에서는 이 길이 없으면 아무것도 확인할 수
    없다. 기본은 꺼져 있고 루프백만 허용한다.
    """
    settings = DevLoginSettings.from_env()
    if not settings.enabled:
        raise HTTPException(status_code=404, detail="개발용 로그인이 꺼져 있습니다.")

    client_host = request.client.host if request.client else None
    if not settings.allow_remote and not is_loopback(client_host):
        SmartLogger.log(
            "WARN", "루프백이 아닌 곳에서 개발용 로그인을 시도했다.",
            category="auth.dev_login.remote_rejected",
            params={**http_context(request), "client": client_host},
        )
        raise HTTPException(status_code=403, detail="개발용 로그인은 같은 기계에서만 됩니다.")

    # 계정은 여럿일 수 있다 — 프로젝트 격리와 공유는 사람이 둘 이상이어야 확인된다.
    account = settings.find(loginId, password)
    if account is None:
        SmartLogger.log(
            "WARN", "개발용 로그인 자격이 맞지 않는다.",
            category="auth.dev_login.rejected",
            params={**http_context(request), "login_id_len": len(loginId or "")},
        )
        raise HTTPException(status_code=401, detail="아이디 또는 비밀번호가 다릅니다.")

    SmartLogger.log(
        "WARN", "개발용 우회 로그인이 사용됐다. 사내 배포본에서는 꺼져 있어야 한다.",
        category="auth.dev_login.used",
        params={**http_context(request), "employee_no": account.employee_no},
    )
    return _sign_in(request, account.identity(), source="dev")


@router.get("/me")
async def me(request: Request) -> dict:
    """내 세션 상태. 토큰이 없거나 낡았으면 인증되지 않았다고만 답한다.

    **저장된 상태를 다시 읽는다.** 승인이 취소됐는데 토큰이 아직 살아 있는 창을
    좁히기 위해서다 — 이 경로는 뜨겁지 않아 표를 한 번 더 읽어도 된다.
    """
    header = request.headers.get("authorization") or ""
    token = header[7:].strip() if header[:7].lower() == "bearer " else None
    try:
        claims = verify_token(token)
    except TokenError as exc:
        return {"authenticated": False, "reason": str(exc)}

    try:
        accounts.require_initialized()
        user = accounts.get_user(claims.get("sub", ""))
    except Exception:
        raise HTTPException(status_code=503, detail="중앙 권한 저장소를 확인할 수 없습니다.")

    status = accounts.resolve_status(user)
    approved = accounts.is_approved(user)
    return {
        "authenticated": approved,
        "status": status,
        "user": {
            "uid": claims.get("sub"),
            "displayName": (user or {}).get("displayName") or claims.get("name"),
            "department": (user or {}).get("department") or claims.get("dept"),
            "role": accounts.resolve_role(user),
            "status": status,
            "source": claims.get("src"),
        },
    }
