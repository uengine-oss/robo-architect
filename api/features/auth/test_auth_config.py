"""인증 공급자 고르기 · 콜백 허용 목록 — 코어에 남은 것. (고객 SSO 응답 해석은 고객 확장으로 옮김, 2026-12-09)"""

from __future__ import annotations

import pytest

from api.extensions import registry
from api.features.auth.config import (
    AuthProvider,
    auth_provider,
    auth_provider_name,
    is_allowed_callback,
)


def test_default_provider_is_none(monkeypatch):
    monkeypatch.delenv("AUTH_PROVIDER", raising=False)
    assert auth_provider() is AuthProvider.NONE


@pytest.mark.parametrize("value", ["", "none", "OFF", "disabled"])
def test_off_values(monkeypatch, value):
    monkeypatch.setenv("AUTH_PROVIDER", value)
    assert auth_provider() is AuthProvider.NONE


def test_registered_sso_name_selects_sso(monkeypatch):
    monkeypatch.setitem(registry().auth_providers, "corp_sso", object)
    for value in ("corp_sso", "CORP-SSO"):
        monkeypatch.setenv("AUTH_PROVIDER", value)
        assert auth_provider() is AuthProvider.SSO
        assert auth_provider_name() == "corp_sso"


def test_unregistered_provider_raises(monkeypatch):
    # 고객 SSO 코드는 코어에 없다 — 확장이 등록하지 않은 이름은 기동 · 요청에서 거절한다
    monkeypatch.setenv("AUTH_PROVIDER", "not_registered_sso")
    with pytest.raises(RuntimeError, match="AUTH_PROVIDER"):
        auth_provider()


def test_callback_allowlist_defaults_to_loopback_only(monkeypatch):
    monkeypatch.delenv("AUTH_CALLBACK_ALLOWLIST", raising=False)

    assert is_allowed_callback("http://localhost:5173/cb") is True
    assert is_allowed_callback("http://127.0.0.1:8000/cb") is True
    assert is_allowed_callback("https://evil.example.com/cb") is False


def test_callback_allowlist_matches_origin(monkeypatch):
    monkeypatch.setenv("AUTH_CALLBACK_ALLOWLIST", "https://robo.example.com, https://robo2.example.com/")

    assert is_allowed_callback("https://robo.example.com/auth/callback") is True
    assert is_allowed_callback("https://robo2.example.com/auth/callback") is True
    # 호스트가 부분 일치하는 공격 도메인을 걸러낸다.
    assert is_allowed_callback("https://robo.example.com.evil.com/cb") is False
    assert is_allowed_callback("http://robo.example.com/cb") is False  # scheme 다름
    assert is_allowed_callback("http://localhost:5173/cb") is False  # 목록이 있으면 loopback 자동허용 없음


@pytest.mark.parametrize("url", ["", "javascript:alert(1)", "ftp://x/y", "not a url"])
def test_malformed_callbacks_rejected(monkeypatch, url):
    monkeypatch.delenv("AUTH_CALLBACK_ALLOWLIST", raising=False)
    assert is_allowed_callback(url) is False


# 2026-12-14 동적 점검: 포트 자리에 글자를 붙이거나 계정 칸을 넣은 주소가 앞부분만 맞아 통과했다.
@pytest.mark.parametrize("url", [
    "http://10.0.0.5:8080.evil.com/cb",      # 포트 뒤에 도메인
    "http://10.0.0.5:8080@evil.com/cb",      # 계정 칸 — 실제 호스트는 evil.com
    "http://user@10.0.0.5:8080/cb",          # 계정 칸이 붙은 허용 주소
    "http://10.0.0.5:8080\\@evil.com/cb",    # 역슬래시 섞기
])
def test_callback_lookalikes_rejected(monkeypatch, url):
    monkeypatch.setenv("AUTH_CALLBACK_ALLOWLIST", "http://10.0.0.5:8080")
    assert is_allowed_callback(url) is False


def test_callback_lookalike_rejected_without_allowlist(monkeypatch):
    """목록이 비어 loopback 만 받을 때도 같은 꼴은 막는다."""
    monkeypatch.delenv("AUTH_CALLBACK_ALLOWLIST", raising=False)
    assert is_allowed_callback("http://127.0.0.1:18096.evil.com/") is False
    assert is_allowed_callback("http://127.0.0.1:18096/api/auth/sso/valid") is True


def test_callback_default_port_matches(monkeypatch):
    """기본 포트는 적든 안 적든 같은 주소다."""
    monkeypatch.setenv("AUTH_CALLBACK_ALLOWLIST", "https://robo.example.com")
    assert is_allowed_callback("https://robo.example.com:443/cb") is True
    assert is_allowed_callback("https://robo.example.com:8443/cb") is False
