"""망마다 켜고 끄는 기능 — 화면이 무엇을 보여 줄지 서버가 알려 준다 (2026-11-24).

첫 항목은 Figma. 고객 판은 Figma 를 끈다(2026-11-23 사용자): 사내 서버에 https 가 없으면
Figma 앱이 플러그인 연결을 막아, PC 마다 우회 없이는 쓸 수 없다.

    ROBO_FIGMA_ENABLED   비우면 켜짐(지금과 같음) · false/0/off/no 면 꺼짐
                         고객 확장(extensions/<고객>/backend)이 기본값을 false 로 둘 수 있다.

꺼지면
- 화면: `GET /api/features` 의 `figma: false` 를 보고 Figma 진입점을 모두 숨긴다(안 정한 기능은 숨김 원칙).
- 서버: Figma 경로를 404 로 막는다(웹소켓은 닫는다). 라우터는 그대로 붙여 두고 **요청마다** 본다 —
  확장의 기본값이 라우터를 붙인 뒤에 적용되기 때문이다(main.py `load_extensions` 가 맨 끝).

둘째 항목은 Claude Code 작업 공간(터미널 · 파일 읽기/쓰기 · 폴더 고르기, `/api/claude-code/*`) — 2026-12-07.

    ROBO_CLAUDE_CODE_ENABLED   true 면 켜짐 · false 면 꺼짐
                               비우면 **로그인 강제(기업 · 서버 배포)일 때 꺼짐**, 로컬 데스크톱이면 켜짐

까닭: 이 기능은 서버 컨테이너 안에서 셸을 띄우고 파일을 읽고 쓴다 — 데스크톱(내 PC 의 서버)에서는
내 파일이지만, 여러 사람이 쓰는 서버에서는 **서버 자체**를 내주는 것이 된다(12-07 SAST 점검 높음 2건).
고객 판은 Code · Proposals 탭을 숨겨 쓰지 않는데도 경로는 열려 있었다. 꺼지면 HTTP 404 · 웹소켓은 닫는다.
"""

from __future__ import annotations

import os

from fastapi import APIRouter
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

_OFF = {"0", "false", "off", "no", "n"}

# Figma 기능이 쓰는 경로 — figma_api · figma_sync · figma_plugin_ws · figma_binding(+plugin_messages) · 플러그인 짝짓기
FIGMA_PATH_PREFIXES = (
    "/api/ingest/figma-api",
    "/api/ingest/figma-sync",
    "/api/figma-plugin",
    "/api/figma-binding",
    "/ws/figma-plugin",
    "/api/auth/figma-",
)


# Claude Code 작업 공간이 쓰는 경로 — router.py 의 prefix 하나(터미널 웹소켓 포함)
CLAUDE_CODE_PATH_PREFIXES = ("/api/claude-code",)

_ON = {"1", "true", "on", "yes", "y"}


def figma_enabled() -> bool:
    return (os.getenv("ROBO_FIGMA_ENABLED") or "").strip().lower() not in _OFF


def standard_items_enabled() -> bool:
    """표준항목(데이터 사전) — 공급원 주소가 있을 때만(사내망). 비면 배지 · 검색 팝업을 숨긴다."""
    return bool((os.getenv("ROBO_STANDARD_MCP_URL") or "").strip())


def claude_code_enabled() -> bool:
    raw = (os.getenv("ROBO_CLAUDE_CODE_ENABLED") or "").strip().lower()
    if raw in _ON:
        return True
    if raw in _OFF:
        return False
    # 비면: 로그인 강제(서버 배포)면 끈다 — 기본이 닫혀 있어야 한다.
    from api.platform.identity.auth_guard import auth_enforced  # noqa: PLC0415 — 순환 import 피함
    return not auth_enforced()


def describe() -> dict:
    return {
        "figma": figma_enabled(),
        "standardItems": standard_items_enabled(),
        "claudeCode": claude_code_enabled(),
    }


router = APIRouter(tags=["features"])


@router.get("/api/features")
def get_features() -> dict:
    """화면이 부팅 때 한 번 읽는다. 인증 없이 — 로그인 화면에서도 무엇을 숨길지 알아야 한다."""
    return describe()


def is_figma_path(path: str) -> bool:
    return any(path.startswith(p) for p in FIGMA_PATH_PREFIXES)


def is_claude_code_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in CLAUDE_CODE_PATH_PREFIXES)


def _blocked(path: str) -> str | None:
    """꺼진 기능의 경로면 화면에 줄 말을, 아니면 None."""
    if is_figma_path(path) and not figma_enabled():
        return "이 서버에서는 Figma 기능을 쓰지 않습니다."
    if is_claude_code_path(path) and not claude_code_enabled():
        return "이 서버에서는 Claude Code 작업 공간을 쓰지 않습니다."
    return None


class FeatureGateMiddleware:
    """꺼진 기능의 경로를 막는다. 순수 ASGI — 웹소켓도 같은 자리에서 막을 수 있게."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            detail = _blocked(scope.get("path", ""))
            if detail:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                await JSONResponse({"detail": detail}, status_code=404)(scope, receive, send)
                return
        await self.app(scope, receive, send)
