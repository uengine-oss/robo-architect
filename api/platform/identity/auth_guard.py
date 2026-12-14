"""인증 강제 미들웨어.

`IdentityMiddleware` 는 설계상 **절대 401 을 내지 않는다**(그 파일의 주석에 명시).
로컬 데스크톱 신뢰 모델에서는 맞는 선택이지만, 사내 배포에서는 헤더만 있으면
누구나 통과한다. 이 미들웨어가 그 위에 얹혀 기업 모드에서만 문을 잠근다.

```
AUTH_ENFORCE 가 꺼져 있으면   아무것도 하지 않는다 (지금까지의 동작)
켜져 있으면                   Bearer 토큰이 있고 승인된 사용자만 통과
```

**기본이 꺼짐인 이유**는 이 스위치가 켜지는 순간 프런트엔드에 로그인 화면이
없으면 화면이 통째로 막히기 때문이다. 배선이 끝난 뒤 환경에서 켠다.

열어 두는 경로는 인증 자체와 상태 확인, 그리고 문서·헬스뿐이다. 목록을 넓히면
그만큼 구멍이 되므로 접두사로 느슨하게 열지 않고 하나씩 적는다.
"""

from __future__ import annotations

import os

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from api.features.accounts.authority_client import AuthorityUnavailable
from api.features.auth.tokens import TokenError, verify_token
from api.platform.observability.smart_logger import SmartLogger

_TRUE = ("1", "true", "yes", "on")

# 인증 없이 닿을 수 있는 자리. 로그인하려면 여기가 열려 있어야 한다.
#
# **헬스는 `/api/health` 다.** 2026-10-19 에 강제를 켜고 처음 돌려 보니 이 프로브가
# 하루에 **596번 전부 401** 이었다 — 목록에 `/health`·`/healthz` 가 적혀 있었지만
# 이 앱에는 **그 두 경로가 없다**: `/healthz` 는 `authority.py`(다른 앱)에 있고,
# `/health` 는 `ai_design`·`robo_spec` 라우터에 접두사가 붙어 `/api/ai-design/health`
# 가 된다. `api.main:app` 에 `mount` 도 없어 둘 다 닿을 수 없는 글자였다.
# 위 docstring 이 "헬스를 열어 둔다" 고 적고 있으니 **의도는 열려 있었고 글자가
# 어긋난 것**이다. 죽은 두 항목은 지웠다 — 목록이 넓어지는 만큼 구멍이 된다.
#
# 왜 이것이 중요한가: 데스크톱 프로브(`backend.ts` · `probes/index.ts`)는 "닿으면
# 통과" 라 401 로도 기동은 안 막힌다. 대신 **본문을 못 읽는다** —
# `{"status":"healthy","neo4j":"connected"}` 가 바로 그날 아침 그래프 주소가 틀린
# 것을 잡아야 했던 값이다(done14 §273). 납품 자세에서는 **그래프가 죽어도 초록**이었다.
_OPEN_EXACT = frozenset({
    # API 문서(/docs · /redoc · /openapi.json)는 열지 않는다 — 기본으로 꺼져 있고(main.py
    # ROBO_API_DOCS), 켰을 때도 로그인 뒤에만 보인다(2026-12-14 동적 점검 A-015).
    "/api/health", "/favicon.ico",
    "/api/auth/provider", "/api/auth/sso/init", "/api/auth/sso/valid",
    "/api/auth/dev-login", "/api/auth/me",
    "/api/auth/figma-exchange",
    # 망마다 끄는 기능 목록(참·거짓만) — 화면이 무엇을 숨길지 정한다(api/platform/features.py)
    "/api/features",
})
# 정적 자산은 접두사로 연다 — 로그인 화면을 그리는 데 필요하다.
_OPEN_PREFIX = ("/assets/", "/static/", "/@vite/", "/node_modules/")


def auth_enforced() -> bool:
    from api.features.accounts.authority_client import authority_url
    return bool(authority_url()) or (os.environ.get("AUTH_ENFORCE") or "").strip().lower() in _TRUE


def _is_open(path: str) -> bool:
    return path in _OPEN_EXACT or path.startswith(_OPEN_PREFIX)


class AuthGuardMiddleware(BaseHTTPMiddleware):
    """기업 모드에서 인증되지 않은 요청을 401 로 막는다."""

    async def dispatch(self, request: Request, call_next):
        if not auth_enforced() or request.method == "OPTIONS" or _is_open(request.url.path):
            return await call_next(request)

        header = request.headers.get("authorization") or ""
        token = header[7:].strip() if header[:7].lower() == "bearer " else None
        try:
            claims = verify_token(token)
        except AuthorityUnavailable:
            return JSONResponse({"detail": "중앙 권한 서버에 연결할 수 없습니다."}, status_code=503)
        except TokenError as exc:
            SmartLogger.log(
                "INFO", "인증되지 않은 요청을 막았다.",
                category="auth.guard.denied",
                params={"path": request.url.path, "reason": str(exc)},
            )
            return JSONResponse(
                {"detail": "로그인이 필요합니다.", "code": "AUTH_REQUIRED"},
                status_code=401,
            )

        if not claims.get("approved"):
            # 승인 대기·거절. 403 으로 구분해야 화면이 "다시 로그인"이 아니라
            # "승인을 기다리는 중"을 보여줄 수 있다.
            return JSONResponse(
                {"detail": "승인 대기 중인 계정입니다.", "code": "AUTH_NOT_APPROVED"},
                status_code=403,
            )

        if claims.get("scope") == "figma-plugin":
            graph = str(claims.get("project") or "")
            if not (
                request.url.path.startswith("/api/figma-plugin/")
                or request.url.path.startswith("/api/figma-binding/")
                or request.url.path == "/api/figma-binding"
            ) or request.headers.get("x-project-graph") != graph:
                return JSONResponse({"detail": "Figma 연결 토큰의 범위를 벗어났습니다."}, status_code=403)
        elif claims.get("scope"):
            return JSONResponse({"detail": "지원하지 않는 토큰 범위입니다."}, status_code=403)

        request.state.auth_claims = claims
        return await call_next(request)


# ── 웹소켓 ─────────────────────────────────────────────────────────────────────
#
# 위 `AuthGuardMiddleware` 는 `BaseHTTPMiddleware` 라 **HTTP 만 본다** — 웹소켓은 검사 없이
# 지나간다. 2026-12-07 SAST 점검에서 `/api/claude-code/terminal` 이 토큰 없이 열리는 것을
# 예행 스택에서 확인했다(서버 오류 추적이 그대로 나가고, 연결마다 API 프로세스가 fork 됨).
# 그래서 웹소켓은 순수 ASGI 로 따로 막는다.
#
# 토큰은 **`Sec-WebSocket-Protocol` 머리글**로 받는다: `["robo.bearer", "<토큰>"]`.
# 브라우저 WebSocket 은 Authorization 머리글을 못 붙이고, 쿼리에 넣으면 nginx 접근 기록에
# 토큰이 남는다. 서버는 수락할 때 `robo.bearer` 를 골랐다고 답해야 브라우저가 연결을 유지한다 —
# 그 답은 여기서 붙인다(라우트가 `accept()` 만 불러도 된다).

WS_BEARER_PROTOCOL = "robo.bearer"


def _ws_token(scope) -> str | None:
    protos = list(scope.get("subprotocols") or [])
    if WS_BEARER_PROTOCOL in protos:
        i = protos.index(WS_BEARER_PROTOCOL)
        if i + 1 < len(protos) and protos[i + 1]:
            return protos[i + 1]
    return None


class WebSocketAuthGuard:
    """기업 모드에서 토큰 없는 웹소켓을 수락 전에 닫는다(브라우저에는 연결 실패로 보인다)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "websocket" or not auth_enforced() or _is_open(scope.get("path", "")):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        reason = None
        try:
            claims = verify_token(_ws_token(scope))
        except AuthorityUnavailable:
            claims, reason = None, "authority_unavailable"
        except TokenError as exc:
            claims, reason = None, str(exc)
        if claims is not None:
            if not claims.get("approved"):
                reason = "not_approved"
            elif claims.get("scope") and not (
                claims.get("scope") == "figma-plugin" and path.startswith("/ws/figma-plugin")
            ):
                reason = "scope"
        if reason:
            SmartLogger.log(
                "INFO", "인증되지 않은 웹소켓을 막았다.",
                category="auth.guard.ws_denied",
                params={"path": path, "reason": reason},
            )
            await send({"type": "websocket.close", "code": 1008})
            return

        scope.setdefault("state", {})["auth_claims"] = claims
        offered = WS_BEARER_PROTOCOL in (scope.get("subprotocols") or [])

        async def send_with_protocol(message):
            if offered and message.get("type") == "websocket.accept" and not message.get("subprotocol"):
                message = {**message, "subprotocol": WS_BEARER_PROTOCOL}
            await send(message)

        await self.app(scope, receive, send_with_protocol)
