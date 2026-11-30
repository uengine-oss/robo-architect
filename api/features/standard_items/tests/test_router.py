"""표준항목 검색 · 확정 · 되돌리기 API — 가짜 MCP(로컬) + 가짜 그래프 세션.

그래프는 쿼리 글자를 흉내 내지 않고 **넘긴 매개변수**만 본다 — 저장 쿼리 모양은 아래 마지막 시험이 본다.
"""

from __future__ import annotations

import json
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.features.standard_items import annotate as annotate_mod
from api.features.standard_items import router as router_mod
from api.features.standard_items.tests.fake_mcp_server import start_in_thread

STD = router_mod._STD_FIELDS


@pytest.fixture(scope="module")
def fake_url():
    server, url = start_in_thread()
    yield url
    server.should_exit = True


class _Graph:
    def __init__(self):
        self.props = {"P1": {"name": "orderDate", "displayName": "주문일", "standardMatch": "suggested",
                             "standardId": "ORD_DT", "originalDisplayName": None, "prev": None}}
        self.queries: list[str] = []

    @contextmanager
    def session(self):
        g = self

        class _Rec:
            def __init__(self, d):
                self.d = d

            def single(self):
                return self.d

        class _S:
            def run(self, q, **kw):
                g.queries.append(q)
                p = g.props.get(kw.get("id"))
                if " SET " not in q:
                    return _Rec(None if p is None else {k: p.get(k) for k in
                                ("displayName", "name", "originalDisplayName", "prev", *STD)})
                for f in STD:
                    p[f] = kw.get(f)
                if "standardPrevJson = $prev" in q:            # apply
                    p["prev"] = kw["prev"]
                    p["originalDisplayName"] = p.get("originalDisplayName") or p["displayName"]
                    p["confirmedBy"] = kw["uid"]
                else:                                           # revert
                    p["prev"] = None
                    p["confirmedBy"] = None
                p["displayName"] = kw["display"]
                return _Rec(None)

        yield _S()


@pytest.fixture
def client(monkeypatch, fake_url):
    monkeypatch.setenv("ROBO_STANDARD_MCP_URL", fake_url)
    monkeypatch.setattr(annotate_mod, "_provider", None)
    g = _Graph()
    monkeypatch.setattr(router_mod, "get_session", g.session)
    monkeypatch.setattr(router_mod, "current_uid", lambda request: "U1")
    app = FastAPI()
    app.include_router(router_mod.router)
    c = TestClient(app)
    c.graph = g
    return c


def test_off_is_404(monkeypatch):
    monkeypatch.delenv("ROBO_STANDARD_MCP_URL", raising=False)
    monkeypatch.setattr(router_mod, "current_uid", lambda request: "U1")
    app = FastAPI()
    app.include_router(router_mod.router)
    c = TestClient(app)
    assert c.get("/api/standard-items/search", params={"q": "주문일"}).status_code == 404
    assert c.post("/api/standard-items/apply", json={"propertyId": "P1", "standardId": "X", "standardName": "Y"}).status_code == 404
    assert c.post("/api/standard-items/revert", json={"propertyId": "P1"}).status_code == 404


def test_search_ranks_by_query(client):
    r = client.get("/api/standard-items/search", params={"q": "주문일"}).json()
    assert [i["id"] for i in r["items"]] == ["ORD_DT", "ORD_DTTM"]
    assert r["items"][0]["active"] and not r["items"][1]["active"]
    assert r["error"] is None and r["source"].startswith("posco-mcp:")
    assert r["widened"] == []


def test_search_widens_when_nothing_found(client):
    # 화면 팝업에서 `고객 ID` 로 찾으면 0건이었다(2026-11-30 사용자) — 넓혀 묻고 그 말을 알려 준다.
    r = client.get("/api/standard-items/search", params={"q": "고객 ID"}).json()
    assert r["widened"] == ["고객번호", "고객"]          # 둘 다에서 나왔다(가짜는 정확한 이름도 찾는다)
    assert [i["id"] for i in r["items"]][0] == "CUST_NO"  # ID → 번호 로 읽어 맨 위


def test_apply_confirms_and_renames_then_revert(client):
    r = client.post("/api/standard-items/apply",
                    json={"propertyId": "P1", "standardId": "ORD_DT", "standardName": "주문일자"})
    assert r.status_code == 200, r.text
    p = client.graph.props["P1"]
    assert p["standardMatch"] == "confirmed" and p["standardId"] == "ORD_DT" and p["standardDataLength"] == 8
    assert p["displayName"] == "주문일자" and p["originalDisplayName"] == "주문일"
    assert p["name"] == "orderDate"                     # 영문 키는 이번 판에서 안 바꾼다(전파 단계)
    assert json.loads(p["prev"])["standardMatch"] == "suggested"

    r = client.post("/api/standard-items/revert", json={"propertyId": "P1"})
    assert r.status_code == 200, r.text
    assert p["standardMatch"] == "suggested" and p["displayName"] == "주문일" and p["prev"] is None
    assert client.post("/api/standard-items/revert", json={"propertyId": "P1"}).status_code == 409


def test_apply_keeps_display_name_when_asked(client):
    r = client.post("/api/standard-items/apply", json={
        "propertyId": "P1", "standardId": "ORD_DT", "standardName": "주문일자", "applyDisplayName": False})
    assert r.status_code == 200
    assert client.graph.props["P1"]["displayName"] == "주문일"


def test_apply_refuses_unknown_standard(client):
    # 화면이 보낸 ID 가 공급원에 없으면 쓰지 않는다 — 지어내지 않는다
    r = client.post("/api/standard-items/apply",
                    json={"propertyId": "P1", "standardId": "MADE_UP", "standardName": "주문일자"})
    assert r.status_code == 400
    assert client.graph.props["P1"]["standardMatch"] == "suggested"


def test_apply_unknown_property_is_404(client):
    r = client.post("/api/standard-items/apply",
                    json={"propertyId": "NOPE", "standardId": "ORD_DT", "standardName": "주문일자"})
    assert r.status_code == 404


def test_queries_avoid_map_params_and_age_unsupported_forms(client):
    client.post("/api/standard-items/apply", json={"propertyId": "P1", "standardId": "ORD_DT", "standardName": "주문일자"})
    for q in client.graph.queries:
        assert "$v." not in q and "+=" not in q
        for bad in ("OPTIONAL MATCH", "COUNT {", "EXISTS {", "COLLECT {"):
            assert bad not in q
