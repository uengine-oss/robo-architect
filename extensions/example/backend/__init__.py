# -*- coding: utf-8 -*-
"""공개 견본 확장 — 고객 확장이 채울 수 있는 자리를 **가짜 값으로** 모두 보여 준다.

실제 고객 확장은 고객마다 private 저장소(`uengine-oss/robo-ext-<고객>`)에 둔다. 빌드가
그 저장소의 `extensions/<고객>` 을 이 자리에 복사하고 `CUSTOMER=<고객>` 으로 굽는다.
이 견본은 코어 시험(`api/tests/test_extensions.py`)과 CI 행렬(customer-matrix)이 쓴다.
"""

from __future__ import annotations


def register(app, registry) -> None:  # noqa: ARG001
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
        "SWP_SSO_REDIRECT_URL": "https://sso.example.com/redirect?redir_url=",
        "SWP_SSO_VALID_CHECK_URL": "https://sso.example.com/valid",
        "SWP_SSO_LOGIN_URL": "https://sso.example.com",
        "SWP_EMAIL_FALLBACK_DOMAIN": "example.local",
        "ROBO_FIGMA_ENABLED": "false",
    })
