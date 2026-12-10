# -*- coding: utf-8 -*-
"""고객 확장 등록부 — **기본은 빈 자리, 고른 고객 하나만, 없는 고객은 멈춘다**."""

from __future__ import annotations

import pytest

from api import extensions


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch):
    extensions._reset_for_tests()
    monkeypatch.delenv("ROBO_CUSTOMER", raising=False)
    yield
    extensions._reset_for_tests()


class _App:
    def __init__(self):
        self.routers = []

    def include_router(self, r):
        self.routers.append(r)


def test_고객을_안_주면_default_이고_자리가_비어_있다():
    reg = extensions.load_extensions(_App())
    assert extensions.customer() == "default"
    assert reg == extensions.Registry()


def test_견본_고객을_고르면_견본_값이_들어온다(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ROBO_CUSTOMER", "example")
    reg = extensions.load_extensions(_App())
    assert reg.llm_overrides["default_model"] == "gpt-4.1-mini"
    assert reg.deliverable_policies["allowed_formats"] == ["docx"]
    assert [t["name"] for t in reg.template_sets] == ["template-example"]


def test_없는_고객은_기동을_멈춘다(monkeypatch: pytest.MonkeyPatch):
    """조용히 기본 판으로 뜨면 고객 기능이 빠진 판이 현장에 나간다."""
    monkeypatch.setenv("ROBO_CUSTOMER", "hanwha")
    with pytest.raises(extensions.ExtensionError):
        extensions.load_extensions(_App())


def test_모양이_틀린_고객_이름은_막는다(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ROBO_CUSTOMER", "../example")
    with pytest.raises(extensions.ExtensionError):
        extensions.load_extensions(_App())


def test_한_기동에_두_고객을_읽지_않는다(monkeypatch: pytest.MonkeyPatch):
    extensions.load_extensions(_App())
    monkeypatch.setenv("ROBO_CUSTOMER", "example")
    with pytest.raises(extensions.ExtensionError):
        extensions.load_extensions(_App())


def test_확장_라우터는_app_에_붙는다(monkeypatch: pytest.MonkeyPatch):
    import types, sys

    fake = types.ModuleType("extensions.zz_test.backend")
    fake.register = lambda app, reg: reg.routers.append("R")
    monkeypatch.setitem(sys.modules, "extensions.zz_test.backend", fake)
    monkeypatch.setattr(extensions, "_module_for", lambda name: "extensions.zz_test.backend")
    monkeypatch.setenv("ROBO_CUSTOMER", "zz_test")
    app = _App()
    extensions.load_extensions(app)
    assert app.routers == ["R"]


def test_프로필_기본값은_빈_환경변수만_채운다(monkeypatch: pytest.MonkeyPatch):
    """사람이 .env 에 넣은 값이 늘 이긴다. 현장 compose 는 SSO 주소를 빈 문자열로 넘긴다."""
    monkeypatch.setenv("ROBO_CUSTOMER", "example")
    monkeypatch.setenv("EXAMPLE_SSO_LOGIN_URL", "")                   # 비어 있음 → 채운다
    monkeypatch.setenv("ROBO_FIGMA_ENABLED", "true")                  # 사람이 넣음 → 그대로
    extensions.load_extensions(_App())
    import os
    assert os.environ["EXAMPLE_SSO_LOGIN_URL"] == "https://sso.example.com/login"
    assert os.environ["ROBO_FIGMA_ENABLED"] == "true"


def test_기본_고객은_SSO_주소를_채우지_않는다(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("EXAMPLE_SSO_LOGIN_URL", raising=False)
    extensions.load_extensions(_App())
    import os
    assert "EXAMPLE_SSO_LOGIN_URL" not in os.environ


def test_견본_확장은_SSO_와_표준항목_자리를_채운다(monkeypatch: pytest.MonkeyPatch):
    import asyncio
    from api.features.auth.config import AuthProvider, auth_provider
    from api.features.auth.sso import get_sso_provider

    monkeypatch.setenv("ROBO_CUSTOMER", "example")
    monkeypatch.setenv("EXAMPLE_SSO_LOGIN_URL", "https://sso.example.com/login")
    extensions.load_extensions(_App())
    monkeypatch.setenv("AUTH_PROVIDER", "example_sso")
    assert auth_provider() is AuthProvider.SSO
    p = get_sso_provider("example_sso")
    assert p.missing_settings() == [] and p.build_redirect_url("http://x/cb").endswith("http%3A%2F%2Fx%2Fcb")
    assert asyncio.run(p.validate("t"))[0] is None
    assert "example" in extensions.registry().standard_item_providers


# ── 실행 중 불러오기 — ROBO_EXT_DIR(확장 묶음 폴더) · 2026-12-09 ──────────────────────

def _bundle(tmp_path, name="acme", revision="abc1234"):
    """확장 묶음 폴더 하나: <dir>/<고객>/backend/__init__.py + manifest.json."""
    import json
    back = tmp_path / name / "backend"
    back.mkdir(parents=True)
    (tmp_path / name / "__init__.py").write_text("", encoding="utf-8")  # 묶음은 고객 폴더도 패키지로 낸다
    (back / "__init__.py").write_text(
        "from .sub import VALUE\n"
        "def register(app, registry):\n"
        "    registry.env_defaults['ACME_FROM_BUNDLE'] = VALUE\n", encoding="utf-8")
    (back / "sub.py").write_text("VALUE = 'yes'\n", encoding="utf-8")  # 묶음 안 상대 import 도 된다
    (tmp_path / "manifest.json").write_text(json.dumps({"customer": name, "revision": revision}), encoding="utf-8")
    return tmp_path


def test_묶음_폴더의_확장을_띄울_때_읽는다(monkeypatch: pytest.MonkeyPatch, tmp_path):
    import os
    monkeypatch.setenv("ROBO_EXT_DIR", str(_bundle(tmp_path)))
    monkeypatch.setenv("ROBO_CUSTOMER", "acme")
    monkeypatch.delenv("ACME_FROM_BUNDLE", raising=False)
    extensions.load_extensions(_App())
    assert os.environ["ACME_FROM_BUNDLE"] == "yes"
    info = extensions.extension_info()
    assert info["source"] == "dir" and info["customer"] == "acme" and info["revision"] == "abc1234"


def test_묶음을_가리켰는데_고객_폴더가_없으면_멈춘다(monkeypatch: pytest.MonkeyPatch, tmp_path):
    # 이미지 안에 example 이 있어도 묶음 쪽을 가리켰으면 조용히 이미지 것으로 바꾸지 않는다
    monkeypatch.setenv("ROBO_EXT_DIR", str(tmp_path))
    monkeypatch.setenv("ROBO_CUSTOMER", "example")
    with pytest.raises(extensions.ExtensionError, match="ROBO_EXT_DIR"):
        extensions.load_extensions(_App())


def test_묶음_폴더가_이미지_안_같은_고객보다_이긴다(monkeypatch: pytest.MonkeyPatch, tmp_path):
    import os
    _bundle(tmp_path, name="example", revision="bundle1")
    monkeypatch.setenv("ROBO_EXT_DIR", str(tmp_path))
    monkeypatch.setenv("ROBO_CUSTOMER", "example")
    monkeypatch.delenv("ACME_FROM_BUNDLE", raising=False)
    extensions.load_extensions(_App())
    assert os.environ.get("ACME_FROM_BUNDLE") == "yes"
    assert extensions.extension_info()["revision"] == "bundle1"


def test_기본_고객은_묶음_폴더가_있어도_아무것도_읽지_않는다(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.setenv("ROBO_EXT_DIR", str(tmp_path))
    monkeypatch.delenv("ROBO_CUSTOMER", raising=False)
    extensions.load_extensions(_App())
    assert extensions.extension_info()["source"] in ("image", "none")


def test_이미지_안_확장은_source_image(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ROBO_EXT_DIR", raising=False)
    monkeypatch.setenv("ROBO_CUSTOMER", "example")
    extensions.load_extensions(_App())
    assert extensions.extension_info() == {"customer": "example", "source": "image"}


def test_헬스_응답에_읽은_확장이_실린다(monkeypatch: pytest.MonkeyPatch):
    # /api/health 가 extension_info 를 싣는다 — import 가 빠지면 NameError 로 헬스가 500 이 된다(2026-12-09 예행)
    import asyncio
    from contextlib import contextmanager
    from types import SimpleNamespace

    from api.features.health import router as health

    class _S:
        def run(self, *_a, **_k):
            return None

    @contextmanager
    def _session():
        yield _S()

    monkeypatch.setattr(health, "get_session", _session)
    monkeypatch.setattr(health, "http_context", lambda _r: {})
    monkeypatch.setenv("ROBO_CUSTOMER", "example")
    extensions.load_extensions(_App())
    out = asyncio.run(health.health_check(SimpleNamespace()))
    assert out["status"] == "healthy"
    assert out["extension"] == {"customer": "example", "source": "image"}
