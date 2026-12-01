"""enum · VO 필드 표준(2026-12-01) — 생성 때 자동 확정 · 확정/되돌리기 API(enum 이름이 바뀌면 속성 type 도)."""

from __future__ import annotations

import asyncio
import copy
import json
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.features.standard_items import annotate as annotate_mod
from api.features.standard_items import router as router_mod
from api.features.standard_items.embedded import annotate_embedded, find_embedded, keep_std_keys
from api.features.standard_items.tests.fake_mcp_server import start_in_thread


@pytest.fixture(scope="module")
def fake_url():
    server, url = start_in_thread()
    yield url
    server.should_exit = True


@pytest.fixture
def provider_on(monkeypatch, fake_url):
    monkeypatch.setenv("ROBO_STANDARD_MCP_URL", fake_url)
    monkeypatch.setenv("ROBO_STANDARD_AUTO_CONFIRM", "1")
    monkeypatch.setattr(annotate_mod, "_provider", None)


def test_annotate_embedded_confirms_enum_and_vo_fields(provider_on):
    enums = [{"name": "OrderDateKind", "displayName": "주문일", "items": ["A"]}, {"name": "Color", "displayName": "색상", "items": []}]
    vos = [{"name": "OrderRef", "displayName": "주문 참조", "fields": [
        {"name": "orderNo", "type": "String", "displayName": "주문 번호"},
        {"name": "custName", "type": "String", "displayName": "고객명"},
        {"name": "memo", "type": "String", "displayName": "없는항목"},
    ]}]
    e, v = asyncio.run(annotate_embedded(enums, vos, "bc:Order"))
    assert e[0]["standardMatch"] == "confirmed" and e[0]["standardId"] == "ORD_DT"
    assert e[0]["name"] == "ORD_DT" and e[0]["originalName"] == "OrderDateKind"
    assert e[0]["displayName"] == "주문일자" and e[0]["originalDisplayName"] == "주문일"
    assert e[0]["items"] == ["A"]                              # 원래 칸은 그대로
    assert e[1]["standardMatch"] == "candidates" and e[1]["name"] == "Color"
    f = v[0]["fields"]
    assert f[0]["name"] == "ORD_NO" and f[0]["originalName"] == "orderNo" and f[0]["standardConfirmedBy"] == "auto"
    assert f[1]["standardId"] == "CUST_NM" and f[2]["standardMatch"] == "not_found" and f[2]["name"] == "memo"
    assert v[0]["name"] == "OrderRef"                          # VO 이름은 그대로


def test_annotate_embedded_off_leaves_as_is(monkeypatch):
    monkeypatch.delenv("ROBO_STANDARD_MCP_URL", raising=False)
    monkeypatch.setattr(annotate_mod, "_provider", None)
    e, v = asyncio.run(annotate_embedded([{"name": "X", "displayName": "주문일"}], [], "o"))
    assert "standardMatch" not in e[0]


def test_normalizer_keeps_std_keys():
    from api.features.ingestion.event_storming.neo4j_ops.aggregates import _normalize_aggregate_enums

    out = _normalize_aggregate_enums([{"name": "ORD_DT", "displayName": "주문일자", "items": [], "standardMatch": "confirmed",
                                       "standardId": "ORD_DT", "originalName": "OrderDateKind", "junk": 1}])
    assert out[0]["standardId"] == "ORD_DT" and out[0]["originalName"] == "OrderDateKind" and "junk" not in out[0]
    assert keep_std_keys({"standardScore": 1}, {}) == {"standardScore": 1}


def test_find_embedded_by_original_name():
    enums = [{"name": "ORD_DT", "originalName": "OrderDateKind"}]
    assert find_embedded(enums, [], "enum", "OrderDateKind", None, None)[0] is enums[0]
    vos = [{"name": "V", "fields": [{"name": "a"}]}]
    assert find_embedded([], vos, "voField", None, "V", "a")[0] is vos[0]["fields"][0]
    assert find_embedded([], [{"name": "ORD_REF", "originalName": "V"}], "vo", None, "V", None)[0]["name"] == "ORD_REF"


# ── API ──────────────────────────────────────────────────────────────────

class _Res:
    def __init__(self, rows):
        self.rows = rows

    def single(self):
        return self.rows[0] if self.rows else None

    def __iter__(self):
        return iter(self.rows)


class _Graph:
    def __init__(self):
        self.agg = {"e": json.dumps([{"name": "OrderDateKind", "displayName": "주문일", "items": ["A"], "standardMatch": "suggested"}]),
                    "v": json.dumps([{"name": "OrderRef", "fields": [{"name": "orderNo", "type": "String", "displayName": "주문 번호"}]}])}
        self.gwt = json.dumps([{"givenFieldValues": {"OrderDateKind": "A", "ref": {"orderNo": "X1"}},
                                "whenFieldValues": {"orderNo": "top-level 는 속성 이름 — VO 필드 바꿈에 안 바뀐다"},
                                "thenFieldValues": {}}], ensure_ascii=False)
        self.props = {"P1": {"parentId": "A1", "type": "OrderDateKind"}, "P2": {"parentId": "C1", "type": "OrderDateKind"},
                      "P3": {"parentId": "B9", "type": "OrderDateKind"},
                      "P4": {"parentId": "A1", "type": "List<OrderRef>"}, "P5": {"parentId": "C1", "type": "OrderRef"}}

    def run(self, q, **kw):
        if q.startswith("MATCH (a:Aggregate {id: $id}) RETURN a.enumerations"):
            return _Res([{"e": self.agg["e"], "v": self.agg["v"]}] if kw["id"] == "A1" else [])
        if "-[:HAS_COMMAND]->(c:Command) RETURN" in q:
            return _Res([{"id": "C1"}])
        if "-[:EMITS]->(e:Event)" in q:
            return _Res([])
        if "q.type IN $olds RETURN" in q:
            return _Res([{"id": i, "t": p["type"]} for i, p in self.props.items()
                         if p["parentId"] in kw["ids"] and p["type"] in kw["olds"]])
        if "-[:HAS_GWT]->(g:GWT) WHERE par.id IN $ids" in q:
            return _Res([{"id": "G1", "tc": self.gwt}] if "C1" in kw["ids"] else [])
        if "(g:GWT)-[:REFERENCES]->(par:" in q:
            return _Res([])
        if q.startswith("MATCH (g:GWT {id: $id}) SET g.testCases"):
            self.gwt = kw["tc"]
            return _Res([])
        if q.startswith("MATCH (q:Property {id: $id}) SET q.type"):
            self.props[kw["id"]]["type"] = kw["new"]
            return _Res([])
        if "SET a.enumerations = $e" in q:
            self.agg = {"e": kw["e"], "v": kw["v"]}
            return _Res([])
        raise AssertionError(q)

    @contextmanager
    def session(self):
        g = self

        class _Tx:
            snap = copy.deepcopy((g.agg, g.props))

            def run(self, q, **kw):
                return g.run(q, **kw)

            def commit(self):
                pass

            def rollback(self):
                g.agg, g.props = self.snap

            def close(self):
                pass

        class _S:
            def run(self, q, **kw):
                return g.run(q, **kw)

            def begin_transaction(self):
                t = _Tx()
                t.snap = copy.deepcopy((g.agg, g.props))
                return t

        yield _S()


@pytest.fixture
def client(provider_on, monkeypatch):
    g = _Graph()
    monkeypatch.setattr(router_mod, "get_session", g.session)
    monkeypatch.setattr(router_mod, "current_uid", lambda request: "U1")
    app = FastAPI()
    app.include_router(router_mod.router)
    c = TestClient(app, raise_server_exceptions=False)
    c.graph = g
    return c


def test_enum_apply_renames_and_retypes_family_then_revert(client):
    r = client.post("/api/standard-items/embedded/apply", json={
        "aggregateId": "A1", "kind": "enum", "enumName": "OrderDateKind", "standardId": "ORD_DT", "standardName": "주문일자"})
    assert r.status_code == 200, r.text
    body = r.json()
    e = json.loads(client.graph.agg["e"])[0]
    assert e["name"] == "ORD_DT" and e["standardMatch"] == "confirmed" and e["displayName"] == "주문일자" and e["items"] == ["A"]
    assert body["retypedProperties"] == 2
    assert client.graph.props["P1"]["type"] == "ORD_DT" and client.graph.props["P2"]["type"] == "ORD_DT"
    assert client.graph.props["P3"]["type"] == "OrderDateKind"        # 다른 Aggregate 는 그대로
    assert body["gwtUpdated"] == 1
    assert json.loads(client.graph.gwt)[0]["givenFieldValues"]["ORD_DT"] == "A"   # enum 은 맨 위 키

    r = client.post("/api/standard-items/embedded/revert", json={"aggregateId": "A1", "kind": "enum", "enumName": "ORD_DT"})
    assert r.status_code == 200, r.text
    e = json.loads(client.graph.agg["e"])[0]
    assert e["name"] == "OrderDateKind" and e["standardMatch"] == "suggested" and e["displayName"] == "주문일"
    assert client.graph.props["P1"]["type"] == "OrderDateKind"
    assert "OrderDateKind" in json.loads(client.graph.gwt)[0]["givenFieldValues"]


def test_vo_field_apply_and_unknown_is_404(client):
    r = client.post("/api/standard-items/embedded/apply", json={
        "aggregateId": "A1", "kind": "voField", "voName": "OrderRef", "fieldName": "orderNo", "standardId": "ORD_NO", "standardName": "주문번호"})
    assert r.status_code == 200, r.text
    f = json.loads(client.graph.agg["v"])[0]["fields"][0]
    assert f["name"] == "ORD_NO" and f["standardId"] == "ORD_NO" and f["originalName"] == "orderNo"
    tc = json.loads(client.graph.gwt)[0]
    assert tc["givenFieldValues"]["ref"] == {"ORD_NO": "X1"}          # VO 필드는 중첩 키만
    assert "orderNo" in tc["whenFieldValues"]                          # 맨 위 키(속성 이름)는 그대로
    assert client.post("/api/standard-items/embedded/apply", json={
        "aggregateId": "A1", "kind": "voField", "voName": "OrderRef", "fieldName": "nope", "standardId": "ORD_NO",
        "standardName": "주문번호"}).status_code == 404


def test_vo_name_apply_retypes_list_and_plain_then_revert(client):
    """VO 자체(이름)는 인스펙터에서 확정 — 그 VO 를 타입으로 쓰는 속성(X · List<X>)도 같이, GWT 키는 그대로."""
    gwt_before = client.graph.gwt
    r = client.post("/api/standard-items/embedded/apply", json={
        "aggregateId": "A1", "kind": "vo", "voName": "OrderRef", "standardId": "ORD_NO", "standardName": "주문번호"})
    assert r.status_code == 200, r.text
    vo = json.loads(client.graph.agg["v"])[0]
    assert vo["name"] == "ORD_NO" and vo["originalName"] == "OrderRef" and vo["standardMatch"] == "confirmed"
    assert vo["fields"][0]["name"] == "orderNo"                       # 안의 필드는 그대로(데이터 탭 몫)
    assert r.json()["retypedProperties"] == 2
    assert client.graph.props["P4"]["type"] == "List<ORD_NO>" and client.graph.props["P5"]["type"] == "ORD_NO"
    assert client.graph.gwt == gwt_before and r.json()["gwtUpdated"] == 0

    r = client.post("/api/standard-items/embedded/revert", json={"aggregateId": "A1", "kind": "vo", "voName": "ORD_NO"})
    assert r.status_code == 200, r.text
    assert json.loads(client.graph.agg["v"])[0]["name"] == "OrderRef"
    assert client.graph.props["P4"]["type"] == "List<OrderRef>" and client.graph.props["P5"]["type"] == "OrderRef"


def test_reference_vo_is_locked(client):
    """참조 VO(이름 · 필드)는 직접 확정하지 못한다 — 원본 Aggregate 키를 따른다."""
    vos = json.loads(client.graph.agg["v"])
    vos.append({"name": "CartReference", "referencedAggregateName": "Cart", "fields": [{"name": "cartId", "type": "String"}]})
    client.graph.agg["v"] = json.dumps(vos)
    for body in ({"kind": "vo", "voName": "CartReference"},
                 {"kind": "voField", "voName": "CartReference", "fieldName": "cartId"}):
        r = client.post("/api/standard-items/embedded/apply",
                        json={"aggregateId": "A1", "standardId": "ORD_NO", "standardName": "주문번호", **body})
        assert r.status_code == 409 and "참조 VO" in r.json()["detail"]
