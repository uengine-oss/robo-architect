"""SSO 콜백이 토큰 없이 · 검증 실패로 오면 포털 메인이 아니라 우리 화면으로 (2026-11-23 현장).

전에는 공급자 로그인 홈(포털 메인)으로 보냈다 — "로그인은 되는데 포털 메인이 뜬다".
화면은 `?sso=` 를 보고 한 번 더 SSO 를 거쳐 온다(auth.store.js `shouldAutoSso`).
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.extensions import registry
from api.features.auth import router as auth_router


class FakeSso:
    """코어 SSO 자리에 꽂는 가짜 공급자 — 고객 SSO 코드는 고객 확장에 있다."""

    name = "test_sso"
    label = "시험 SSO"
    result: tuple = (None, "Unauthenticated")

    def missing_settings(self):
        return []

    def build_redirect_url(self, callback_url):
        return "http://sso.example/login?return=" + callback_url

    async def validate(self, token):
        return FakeSso.result

    def describe(self):
        return {"loginUrl": "http://sso.example/login"}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setitem(registry().auth_providers, "test_sso", FakeSso)
    monkeypatch.setenv("AUTH_PROVIDER", "test_sso")
    app = FastAPI()
    app.include_router(auth_router.router)
    return TestClient(app, follow_redirects=False)


def test_missing_token_comes_back_to_robo_not_ep_main(client):
    for r in (client.get(f"/api/auth/sso/valid"),
              client.post(f"/api/auth/sso/valid", data={"other": "x"})):
        assert r.status_code == 302
        assert r.headers["location"] == "/?sso=missing"


def test_invalid_token_comes_back_to_robo(client, monkeypatch):
    monkeypatch.setattr(FakeSso, "result", (None, "Unauthenticated"))
    r = client.post(f"/api/auth/sso/valid", data={"ssoToken": "dead"})
    assert r.status_code == 302
    assert r.headers["location"] == "/?sso=invalid"


def test_missing_token_logs_names_not_values(client, monkeypatch):
    seen = []
    monkeypatch.setattr(auth_router.SmartLogger, "log", lambda *a, **kw: seen.append(kw.get("params", {})))
    client.cookies.set("SSO-SESSION-ID", "secret-cookie")
    client.post(f"/api/auth/sso/valid?x=1", data={"ssotoken": "secret-value"})
    shape = next(p for p in seen if "form_keys" in p)
    assert shape["method"] == "POST"
    assert shape["form_keys"] == ["ssotoken"] and shape["query_keys"] == ["x"]
    assert "SSO-SESSION-ID" in shape["cookie_names"]
    assert "secret" not in repr(shape)


def test_provider_reports_registered_sso(client, monkeypatch):
    monkeypatch.setattr(auth_router.accounts, "approval_enabled", lambda: True)  # 계정 DB 없이
    body = client.get("/api/auth/provider").json()
    assert body["provider"] == "test_sso" and body["enterprise"] is True
    assert body["sso"] == {"name": "test_sso", "label": "시험 SSO", "loginUrl": "http://sso.example/login"}


def test_init_uses_provider_redirect(client, monkeypatch):
    monkeypatch.setenv("AUTH_CALLBACK_ALLOWLIST", "http://robo.example")
    r = client.get("/api/auth/sso/init", params={"callbackUrl": "http://robo.example/api/auth/sso/valid"})
    assert r.status_code == 200
    assert r.json()["redirectUrl"] == "http://sso.example/login?return=http://robo.example/api/auth/sso/valid"
