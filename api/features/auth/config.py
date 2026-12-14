"""인증 provider 설정 — 전부 환경 변수로 해석한다.

기준 구현(`local-msaez`)은 data-gateway 컨테이너의 docker-compose 환경 블록에
값을 박았다. Robo Architect 는 게이트웨이 컨테이너가 없고 FastAPI 가 직접
요청을 받으므로, 같은 계약을 `.env` 로 옮긴다. 키 이름은 현장 운영자가 두
시스템을 오갈 수 있도록 기준 구현과 동일하게 유지한다.
"""

from __future__ import annotations

from enum import Enum
from urllib.parse import urlparse

from api.platform.env import env_list, env_str


class AuthProvider(str, Enum):
    #                                   기존 동작 — X-User-* 헤더 기반 Actor 전파
    NONE = "none"
    #                                   외부 SSO — 고객 확장이 등록한 공급자(`sso.py`)
    SSO = "sso"


# 운영자가 쓸 법한 "끔" 표기를 모두 받는다. 그 밖의 값은 고객 확장이 등록한 SSO 공급자 이름이다.
_NONE_VALUES = {"", "none", "off", "disabled"}


def auth_provider_name() -> str:
    """`.env` 의 `AUTH_PROVIDER` 를 고른 꼴로(소문자 · `-` → `_`). 끔이면 `none`."""
    raw = (env_str("AUTH_PROVIDER", default="none") or "none").strip().lower().replace("-", "_")
    return "none" if raw in _NONE_VALUES else raw


def auth_provider() -> AuthProvider:
    name = auth_provider_name()
    if name == "none":
        return AuthProvider.NONE
    from api.features.auth.sso import registered_names

    names = registered_names()
    if name in names:
        return AuthProvider.SSO
    raise RuntimeError(
        f"지원하지 않는 AUTH_PROVIDER='{name}'. 사용 가능: none"
        + (" | " + " | ".join(names) if names
           else " (SSO 공급자는 고객 확장이 등록한다 — ROBO_CUSTOMER 를 확인)")
    )


def is_enterprise_auth() -> bool:
    return auth_provider() is not AuthProvider.NONE


def callback_allowlist() -> list[str]:
    """콜백으로 되돌아갈 수 있는 Origin 목록.

    비어 있으면 loopback(개발 환경)만 허용한다. Open Redirect 방지를 위해
    허용 목록 밖의 URL 은 거부한다 (ENT-AUTHZ-002).
    """
    return env_list("AUTH_CALLBACK_ALLOWLIST", default=[])


def _origin_of(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) — 비교할 수 있는 모양으로. 이상한 URL 은 None.

    `netloc` 문자열을 그대로 비교하면 `http://host:8080.evil.com` 처럼 **포트 자리에
    글자를 붙인** 주소가 앞부분만 맞아 통과했다(2026-12-14 동적 점검). 포트를 숫자로
    읽어 보고, 계정 칸(`user@host`)이 붙은 주소도 받지 않는다.
    """
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return parsed.scheme, parsed.hostname.lower(), port


def is_allowed_callback(url: str) -> bool:
    """콜백 URL 이 허용 Origin 에 속하는지 검사한다."""
    if not url:
        return False
    origin = _origin_of(url)
    if origin is None:
        return False

    allow = callback_allowlist()
    if not allow:
        # 설정이 없으면 로컬 개발만 허용한다 — 기본값이 열려 있으면 안 된다.
        return origin[1] in ("localhost", "127.0.0.1", "::1")

    return any(origin == _origin_of(entry.rstrip("/")) for entry in allow)
