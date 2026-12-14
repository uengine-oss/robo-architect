"""외부 SSO 공급자 자리 — 사용자를 공급자 로그인 화면으로 보냈다가, 돌아온 토큰을 공급자에게 다시 확인한다.

코어는 **흐름만** 갖는다 — 콜백 허용 목록 · 리다이렉트 주소 발급 · 토큰 확인 결과로 사용자 upsert ·
승인 판정 · 세션 발급(`router.py`). 어디로 보내고 무엇으로 확인하는지는 고객 확장이 등록한다:

    registry.auth_providers["<이름>"] = <인자 없이 공급자를 만드는 함수>

`.env` 의 `AUTH_PROVIDER=<이름>` 이 그 공급자를 고른다. 코어에는 고객 SSO 코드가 없다 —
등록한 공급자가 없으면 `none` 말고는 기동 · 요청에서 거절된다(`config.auth_provider`).

공급자가 돌려주는 사용자 정보(dict)는 다음 칸을 쓴다: `id`(바뀌지 않는 사내 고유키 — 예: 사번) ·
`username` · `name` · `email` · `department` · `empno` · `source`(감사 기록 — 보통 공급자 이름).
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class SsoProvider(Protocol):
    #: 감사 기록 · `/api/auth/provider` 의 `provider` 값
    name: str
    #: 로그인 버튼 · 안내 문구에 쓰는 이름(예: 「<label> 로 로그인」)
    label: str

    def missing_settings(self) -> list[str]:
        """비어서 로그인을 시작할 수 없는 설정 이름들. 다 있으면 빈 목록."""
        ...

    def build_redirect_url(self, callback_url: str) -> str:
        """사용자를 보낼 공급자 로그인 주소 — 끝나면 `callback_url` 로 돌아오게."""
        ...

    async def validate(self, token: str) -> tuple[dict[str, Any] | None, str]:
        """콜백으로 온 토큰을 공급자에게 다시 확인한다 → (사용자 또는 None, 원문 응답).

        예외를 밖으로 내지 않는다 — 실패는 (None, 원문)이다. 원문은 로그에 길이만 남는다.
        """
        ...

    def describe(self) -> dict[str, Any]:
        """진단용 설정 요약(`/api/auth/provider` 의 `sso`). 비밀 값은 담지 않는다."""
        ...


def get_sso_provider(name: str) -> SsoProvider | None:
    """등록된 공급자를 만든다. 없으면 None."""
    from api.extensions import registry

    factory = registry().auth_providers.get(name)
    return factory() if factory is not None else None


def registered_names() -> list[str]:
    from api.extensions import registry

    return sorted(registry().auth_providers)
