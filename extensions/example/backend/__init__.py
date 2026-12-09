# -*- coding: utf-8 -*-
"""공개 견본 확장 — 고객 확장이 채울 수 있는 자리를 **가짜 값으로** 모두 보여 준다.

실제 고객 확장은 고객마다 private 저장소(`uengine-oss/robo-ext-<고객>`)에 둔다. 빌드가
그 저장소의 `extensions/<고객>` 을 이 자리에 복사하고 `CUSTOMER=<고객>` 으로 굽는다.
이 견본은 코어 시험(`api/tests/test_extensions.py`)과 CI 행렬(customer-matrix)이 쓴다.
"""

from __future__ import annotations

import os
from urllib.parse import quote


class ExampleSso:
    """SSO 공급자 견본 — `api.features.auth.sso.SsoProvider` 모양만 보여 준다(실제 검증은 하지 않는다).

    실제 고객 SSO(토큰 검증 · 사용자 정보 해석)는 고객 private 확장에 둔다.
    `AUTH_PROVIDER=example_sso` 로 고르면 코어 `/api/auth/sso/*` 흐름이 이것을 부른다.
    """

    name = "example_sso"
    label = "견본 SSO"

    def __init__(self) -> None:
        self.login_url = os.environ.get("EXAMPLE_SSO_LOGIN_URL", "")

    def missing_settings(self) -> list[str]:
        return [] if self.login_url else ["EXAMPLE_SSO_LOGIN_URL"]

    def build_redirect_url(self, callback_url: str) -> str:
        return f"{self.login_url}?return={quote(callback_url, safe='')}"

    async def validate(self, token: str):
        # (사용자 dict | None, 사람이 읽을 사유). 사용자 dict 칸은 sso.py 문서를 본다.
        return None, "견본 공급자는 토큰을 검증하지 않는다"

    def describe(self) -> dict:
        return {"loginUrl": self.login_url}


class ExampleStandardItems:
    """표준항목 공급원 견본 — `StandardItemProvider` 모양. 아무것도 찾지 않는다."""

    def __init__(self, url: str) -> None:
        self.url = url

    @property
    def source(self) -> str:
        return f"example:{self.url}"

    async def search(self, keyword: str):
        from api.features.standard_items.contracts import StandardLookup, now_iso
        return StandardLookup(keyword, (), self.source, now_iso())


def register(app, registry) -> None:  # noqa: ARG001
    # 사내 SSO · 표준항목 공급원 — 코어는 흐름만 갖고, 고객 코드는 이 자리에 꽂는다
    registry.auth_providers["example_sso"] = ExampleSso
    registry.standard_item_providers["example"] = ExampleStandardItems

    # 생성 모델 기본값
    registry.llm_overrides["default_model"] = "gpt-4.1-mini"

    # 산출물 정책 — 파일 이름 틀 · 허용 형식 · 문서 관리 시스템 등록 여부
    registry.deliverable_policies.update({
        "file_name_template": "산출물_{project}_{kind}_{yyyyMMdd}_{HHmmss}",
        "allowed_formats": ["docx"],
        "ecm_check": False,
    })

    # 코드 템플릿 세트
    registry.template_sets.append({
        "name": "template-example",
        "repo": "https://github.com/example/template-example",
        "java_package_prefix": "com.example",
    })

    # .env 가 비어 있을 때만 채우는 기본값 — 사람이 넣은 값이 늘 이긴다
    registry.env_defaults.update({
        "EXAMPLE_SSO_LOGIN_URL": "https://sso.example.com/login",
        "ROBO_FIGMA_ENABLED": "false",
    })
