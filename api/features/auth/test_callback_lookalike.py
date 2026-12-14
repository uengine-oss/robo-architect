"""SSO callbackUrl 허용 목록 — 닮은꼴 주소를 거부하는가 (2026-12-14 동적 점검).

`netloc` 문자열을 그대로 비교하던 때는 포트 자리에 글자를 붙인 주소
(`http://127.0.0.1:18096.evil.com/`)가 앞부분만 맞아 loopback 으로 통과했다.
"""

from __future__ import annotations

import pytest

from api.features.auth.config import is_allowed_callback


@pytest.mark.parametrize("url", [
    "http://10.0.0.5:8080.evil.com/cb",      # 포트 뒤에 도메인
    "http://10.0.0.5:8080@evil.com/cb",      # 계정 칸 — 실제 호스트는 evil.com
    "http://user@10.0.0.5:8080/cb",          # 계정 칸이 붙은 허용 주소
    "http://10.0.0.5:8080\\@evil.com/cb",    # 역슬래시 섞기
])
def test_callback_lookalikes_rejected(monkeypatch, url):
    monkeypatch.setenv("AUTH_CALLBACK_ALLOWLIST", "http://10.0.0.5:8080")
    assert is_allowed_callback(url) is False


def test_allowed_callback_still_passes(monkeypatch):
    monkeypatch.setenv("AUTH_CALLBACK_ALLOWLIST", "http://10.0.0.5:8080")
    assert is_allowed_callback("http://10.0.0.5:8080/api/auth/sso/valid") is True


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
