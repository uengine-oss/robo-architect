"""표준항목 검색 · 확정 · 전파 · 되돌리기 API — 가짜 MCP(로컬) + 가짜 그래프 세션.

가짜 그래프는 router · propagation 이 쓰는 쿼리 꼴만 알아듣는다(쿼리 글자를 다 흉내 내지 않는다).
트랜잭션은 시작할 때 사본을 떠 두고 rollback 이면 되돌린다 — 실제 Ontological rollback 은 robo-std 에서 잰다.
"""

from __future__ import annotations

import copy
import json
import re
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.features.standard_items import annotate as annotate_mod
from api.features.standard_items import router as router_mod
from api.features.standard_items.tests.fake_mcp_server import start_in_thread

ALL = router_mod._ALL


@pytest.fixture(scope="module")
def fake_url():
    server, url = start_in_thread()
    yield url
    server.should_exit = True


def _prop(pid, parent_type, parent_id, name, display, **kw):
    return {"id": pid, "parentType": parent_type, "parentId": parent_id, "name": name, "displayName": display,
            "standardMatch": "suggested" if pid == "P1" else None, "standardId": "ORD_DT" if pid == "P1" else None,
            "originalDisplayName": None, "standardPrevJson": None, **kw}


class _Res:
    def __init__(self, rows):
        self.rows = rows

    def single(self):
        return self.rows[0] if self.rows else None

    def __iter__(self):
        return iter(self.rows)


class _Graph:
    """A1(주문) ─HAS_COMMAND→ C1 ─EMITS→ E1 · B1 의 P4 가 P1 을 FK 로 가리킨다."""

    def __init__(self):
        self.props = {p["id"]: p for p in (
            _prop("P1", "Aggregate", "A1", "orderDate", "주문일"),
            _prop("P2", "Command", "C1", "orderDate", "주문 일"),
            _prop("P3", "Event", "E1", "orderedOn", "주문일"),        # 영문은 달라도 표시 이름이 같다
            _prop("P4", "Aggregate", "B1", "orderDateRef", "주문 일자 참조"),
            _prop("P5", "Aggregate", "A1", "customerId", "고객 ID"),
        )}
        self.refs = [("P4", "P1")]
        self.cmds = {"C1": "A1"}
        self.evts = {"E1": "C1"}
        self.names = {"A1": "주문", "B1": "배송", "C1": "주문 생성", "E1": "주문 생성됨"}
        self.keys = {"A1": "order", "B1": "delivery", "C1": "create-order", "E1": "order-created"}
        self.props["P4"]["fkTargetHint"] = "Aggregate:order:orderDate"     # name 으로 P1 을 가리킨다
        self.gwt = {"G1": {"parent": "C1", "refs": {"A1"}, "testCases": json.dumps([
            {"givenFieldValues": {"orderDate": "20261130"}, "whenFieldValues": {"orderDate": "20261130"},
             "thenFieldValues": {"other": 1}}], ensure_ascii=False)}}
        self.queries: list[str] = []
        self.fail_on: str | None = None     # 이 id 를 쓰려 하면 예외(트랜잭션 시험)
        self.commits = 0
        self.rollbacks = 0

    def _cols(self, p):
        out = {k: p.get(k) for k in ("id", "name", "displayName", "type", "parentType", "parentId",
                                     "originalDisplayName", "originalName")}
        out.update({k: p.get(k) for k in ALL})
        out["prev"] = p.get("standardPrevJson")
        return out

    def run(self, q, **kw):
        self.queries.append(q)
        P = self.props
        # ── 참조 VO 따라 바꾸기(_sync_refs) — 이 가짜에는 키 속성이 없다 ──
        if "p.parentType = 'Aggregate' AND p.isKey = true RETURN p.parentId AS pid" in q:
            return _Res([])
        # ── name 바꾸기(rename_property) ──
        if q.startswith("MATCH (q:Property {parentType: $t, parentId: $pid, name: $n})"):
            return _Res([{"id": i} for i, p in P.items()
                         if (p["parentType"], p["parentId"], p["name"]) == (kw["t"], kw["pid"], kw["n"])])
        if "SET p.originalName = coalesce(p.originalName, p.name), p.name = $n" in q:
            p = P[kw["id"]]
            p["originalName"] = p.get("originalName") or p["name"]
            p["name"] = kw["n"]
            return _Res([])
        if re.match(r"MATCH \(n:\w+ \{id: \$pid\}\) RETURN n.key", q):
            return _Res([{"key": self.keys.get(kw["pid"])}])
        if q.startswith("MATCH (q:Property {fkTargetHint: $h}) RETURN"):
            return _Res([{"id": i} for i, p in P.items() if p.get("fkTargetHint") == kw["h"]])
        if q.startswith("MATCH (q:Property {id: $id}) SET q.fkTargetHint"):
            P[kw["id"]]["fkTargetHint"] = kw["h"]
            return _Res([])
        if "-[:HAS_GWT]->(g:GWT)" in q:
            return _Res([{"id": g, "tc": v["testCases"]} for g, v in self.gwt.items() if v["parent"] == kw["pid"]])
        if "(g:GWT)-[:REFERENCES]->" in q:
            return _Res([{"id": g, "tc": v["testCases"]} for g, v in self.gwt.items() if kw["pid"] in v["refs"]])
        if q.startswith("MATCH (g:GWT {id: $id}) SET g.testCases"):
            self.gwt[kw["id"]]["testCases"] = kw["tc"]
            return _Res([])
        if q.startswith("MATCH (p:Property {id: $id}) SET p.type = $t"):   # 표준 값유형 → 타입(12-03)
            P[kw["id"]]["type"] = kw["t"]
            return _Res([])
        if " SET " in q:
            if kw["id"] == self.fail_on:
                raise RuntimeError("쓰기 실패(시험)")
            p = P[kw["id"]]
            for f in ALL:
                p[f] = kw.get(f)
            if "originalDisplayName = coalesce" in q:
                p["originalDisplayName"] = p.get("originalDisplayName") or p["displayName"]
            p["displayName"] = kw["display"]
            return _Res([])
        if q.startswith("MATCH (p:Property {id: $id}) RETURN"):
            p = P.get(kw["id"])
            return _Res([] if p is None else [self._cols(p)])
        if "standardBatchId: $b" in q:
            return _Res([{"id": i} for i, p in P.items() if p.get("standardBatchId") == kw["b"]])
        cols = lambda p: {**self._cols(p)}  # noqa: E731
        if q.startswith("MATCH (p:Property {id: $id})-[:REFERENCES]->(q:Property)"):
            return _Res([cols(P[t]) for s, t in self.refs if s == kw["id"]])
        if q.startswith("MATCH (q:Property)-[:REFERENCES]->(p:Property {id: $id})"):
            return _Res([cols(P[s]) for s, t in self.refs if t == kw["id"]])
        if q.startswith("MATCH (m:CQRSMapping)"):
            return _Res([])
        if "(c:Command {id: $id})" in q:
            return _Res([{"id": self.cmds[kw["id"]]}] if kw["id"] in self.cmds else [])
        if "(e:Event {id: $id})" in q:
            c = self.evts.get(kw["id"])
            return _Res([{"id": self.cmds[c]}] if c in self.cmds else [])
        if "parentType: 'Aggregate', parentId: $a" in q:
            return _Res([cols(p) for p in P.values() if p["parentType"] == "Aggregate" and p["parentId"] == kw["a"]])
        if "q.parentType = 'Command'" in q:
            cs = {c for c, a in self.cmds.items() if a == kw["a"]}
            return _Res([cols(p) for p in P.values() if p["parentType"] == "Command" and p["parentId"] in cs])
        if "q.parentType = 'Event'" in q:
            cs = {c for c, a in self.cmds.items() if a == kw["a"]}
            es = {e for e, c in self.evts.items() if c in cs}
            return _Res([cols(p) for p in P.values() if p["parentType"] == "Event" and p["parentId"] in es])
        if "WHERE n.id IN $ids" in q:
            return _Res([{"id": i, "name": self.names.get(i)} for i in kw["ids"]])
        raise AssertionError(f"가짜 그래프가 모르는 쿼리: {q}")

    @contextmanager
    def session(self):
        g = self

        class _Tx:
            def __init__(self):
                self.snap = copy.deepcopy((g.props, g.gwt))

            def run(self, q, **kw):
                return g.run(q, **kw)

            def commit(self):
                g.commits += 1

            def rollback(self):
                g.props, g.gwt = self.snap
                g.rollbacks += 1

            def close(self):
                pass

        class _S:
            def run(self, q, **kw):
                return g.run(q, **kw)

            def begin_transaction(self):
                return _Tx()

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
    c = TestClient(app, raise_server_exceptions=False)
    c.graph = g
    return c


def _apply(c, **kw):
    body = {"propertyId": "P1", "standardId": "ORD_DT", "standardName": "주문일자", **kw}
    return c.post("/api/standard-items/apply", json=body)


def test_off_is_404(monkeypatch):
    monkeypatch.delenv("ROBO_STANDARD_MCP_URL", raising=False)
    monkeypatch.setattr(router_mod, "current_uid", lambda request: "U1")
    app = FastAPI()
    app.include_router(router_mod.router)
    c = TestClient(app)
    assert c.get("/api/standard-items/search", params={"q": "주문일"}).status_code == 404
    assert c.post("/api/standard-items/apply", json={"propertyId": "P1", "standardId": "X", "standardName": "Y"}).status_code == 404
    assert c.post("/api/standard-items/revert", json={"propertyId": "P1"}).status_code == 404
    assert c.post("/api/standard-items/propagation", json={"propertyId": "P1"}).status_code == 404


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
    r = _apply(client)
    assert r.status_code == 200, r.text
    assert r.json()["batchId"] is None and r.json()["propagated"] == []
    p = client.graph.props["P1"]
    assert p["standardMatch"] == "confirmed" and p["standardId"] == "ORD_DT" and p["standardDataLength"] == 8
    assert p["displayName"] == "주문일자" and p["originalDisplayName"] == "주문일"
    assert p["name"] == "ORD_DT" and p["originalName"] == "orderDate"   # 영문 name 은 표준 ID 로(11-30 저녁)
    assert p["standardConfirmedBy"] == "U1"
    assert json.loads(p["standardPrevJson"])["standardMatch"] == "suggested"

    r = client.post("/api/standard-items/revert", json={"propertyId": "P1"})
    assert r.status_code == 200, r.text
    p = client.graph.props["P1"]
    assert p["standardMatch"] == "suggested" and p["displayName"] == "주문일" and p["standardPrevJson"] is None
    assert p["name"] == "orderDate"
    assert client.post("/api/standard-items/revert", json={"propertyId": "P1"}).status_code == 409


def test_apply_retypes_scalar_and_revert_restores(client):
    # 2026-12-03 단순 매핑 — 주문일자(VARCHAR) 로 확정하면 LocalDate 였던 타입이 String, 되돌리면 LocalDate
    client.graph.props["P1"]["type"] = "LocalDate"
    client.graph.props["P5"]["type"] = "CustomerId"          # 값 타입이 아니면(VO 등) 건드리지 않는다
    r = _apply(client)
    assert r.status_code == 200, r.text
    assert client.graph.props["P1"]["type"] == "String"
    assert r.json()["property"]["type"] == "String"
    assert json.loads(client.graph.props["P1"]["standardPrevJson"])["type"] == "LocalDate"
    assert client.post("/api/standard-items/revert", json={"propertyId": "P1"}).status_code == 200
    assert client.graph.props["P1"]["type"] == "LocalDate"


def test_apply_keeps_display_name_when_asked(client):
    assert _apply(client, applyDisplayName=False).status_code == 200
    assert client.graph.props["P1"]["displayName"] == "주문일"


def test_apply_refuses_unknown_standard(client):
    # 화면이 보낸 ID 가 공급원에 없으면 쓰지 않는다 — 지어내지 않는다
    assert _apply(client, standardId="MADE_UP").status_code == 400
    assert client.graph.props["P1"]["standardMatch"] == "suggested"


def test_apply_unknown_property_is_404(client):
    assert _apply(client, propertyId="NOPE").status_code == 404


# ── 전파 ────────────────────────────────────────────────────────────────

def test_preview_finds_fk_command_event_and_skips_unrelated(client):
    r = client.post("/api/standard-items/propagation", json={"propertyId": "P1", "standardId": "ORD_DT"})
    assert r.status_code == 200, r.text
    t = r.json()["targets"]
    assert [x["id"] for x in t] == ["P4", "P2", "P3"]          # FK → Command → Event 순
    assert t[0]["reason"].startswith("이 속성을 FK") and t[0]["parentName"] == "배송"
    assert t[1]["parentName"] == "주문 생성" and t[2]["parentType"] == "Event"
    assert all(x["selected"] for x in t)
    assert "P5" not in {x["id"] for x in t}                    # 같은 Aggregate 라도 이름이 다르면 아님


def test_preview_does_not_preselect_other_human_confirmation(client):
    client.graph.props["P2"].update(standardMatch="confirmed", standardId="OTHER", standardConfirmedBy="U9")
    t = client.post("/api/standard-items/propagation", json={"propertyId": "P1", "standardId": "ORD_DT"}).json()["targets"]
    assert {x["id"]: x["selected"] for x in t} == {"P4": True, "P2": False, "P3": True}


def test_apply_propagates_selected_in_one_batch_and_reverts_together(client):
    r = _apply(client, propagateTo=["P2", "P4"])
    assert r.status_code == 200, r.text
    body = r.json()
    g = client.graph.props
    batch = body["batchId"]
    assert batch and {p["id"] for p in body["propagated"]} == {"P2", "P4"}
    for pid in ("P1", "P2", "P4"):
        assert g[pid]["standardMatch"] == "confirmed" and g[pid]["standardId"] == "ORD_DT"
        assert g[pid]["displayName"] == "주문일자" and g[pid]["standardBatchId"] == batch
    assert g["P2"]["standardPropagatedFrom"] == "P1" and g["P1"]["standardPropagatedFrom"] is None
    assert g["P2"]["name"] == "ORD_DT" and g["P4"]["name"] == "ORD_DT"          # 영문 name 도 표준 ID
    assert g["P3"]["name"] == "orderedOn"
    assert g["P3"]["standardMatch"] is None                                     # 고르지 않은 줄은 그대로

    r = client.post("/api/standard-items/revert", json={"propertyId": "P1"})
    assert r.status_code == 200, r.text
    g = client.graph.props
    assert {p["id"] for p in r.json()["propagated"]} == {"P2", "P4"}
    assert g["P1"]["displayName"] == "주문일" and g["P2"]["displayName"] == "주문 일"
    assert g["P4"]["displayName"] == "주문 일자 참조" and g["P4"]["standardMatch"] is None
    assert all(g[p]["standardBatchId"] is None for p in ("P1", "P2", "P4"))
    assert (g["P1"]["name"], g["P2"]["name"], g["P4"]["name"]) == ("orderDate", "orderDate", "orderDateRef")


def test_rename_follows_fk_hint_and_gwt_keys_and_reverts(client):
    assert _apply(client).status_code == 200
    g = client.graph
    assert g.props["P4"]["fkTargetHint"] == "Aggregate:order:ORD_DT"
    tc = json.loads(g.gwt["G1"]["testCases"])[0]
    assert tc["givenFieldValues"] == {"ORD_DT": "20261130"} and tc["whenFieldValues"] == {"ORD_DT": "20261130"}
    assert tc["thenFieldValues"] == {"other": 1}
    assert client.post("/api/standard-items/revert", json={"propertyId": "P1"}).status_code == 200
    assert g.props["P4"]["fkTargetHint"] == "Aggregate:order:orderDate"
    assert json.loads(g.gwt["G1"]["testCases"])[0]["givenFieldValues"] == {"orderDate": "20261130"}


def test_rename_conflict_is_409_and_changes_nothing(client):
    client.graph.props["P5"]["name"] = "ORD_DT"          # 같은 Aggregate 에 이미 그 name
    r = _apply(client)
    assert r.status_code == 409 and "ORD_DT" in r.json()["detail"]
    assert client.graph.props["P1"]["standardMatch"] == "suggested" and client.graph.props["P1"]["name"] == "orderDate"


def test_rename_off_keeps_name(client, monkeypatch):
    monkeypatch.setenv("ROBO_STANDARD_RENAME", "0")
    assert _apply(client).status_code == 200
    assert client.graph.props["P1"]["name"] == "orderDate"


def test_apply_refuses_target_outside_preview(client):
    r = _apply(client, propagateTo=["P5"])
    assert r.status_code == 400
    assert client.graph.props["P1"]["standardMatch"] == "suggested"


def test_apply_rolls_back_everything_when_one_write_fails(client):
    client.graph.fail_on = "P4"
    r = _apply(client, propagateTo=["P2", "P4"])
    assert r.status_code == 500
    g = client.graph.props
    assert client.graph.rollbacks == 1 and client.graph.commits == 0
    assert g["P1"]["standardMatch"] == "suggested" and g["P1"]["displayName"] == "주문일"
    assert g["P2"]["standardMatch"] is None and g["P2"]["displayName"] == "주문 일"


def test_revert_steps_back_one_confirmation_at_a_time(client):
    # 자동 확정 위에 사람이 다른 표준으로 확정 → 되돌리면 자동 확정 상태로(한 겹씩)
    p = client.graph.props["P1"]
    p.update(standardMatch="confirmed", standardId="ORD_DTTM", standardConfirmedBy="auto",
             standardPrevJson=json.dumps({"standardMatch": "suggested", "displayName": "주문일"}),
             displayName="주문일시")
    assert _apply(client).status_code == 200
    assert client.post("/api/standard-items/revert", json={"propertyId": "P1"}).status_code == 200
    p = client.graph.props["P1"]
    assert p["standardMatch"] == "confirmed" and p["standardConfirmedBy"] == "auto" and p["displayName"] == "주문일시"
    assert client.post("/api/standard-items/revert", json={"propertyId": "P1"}).status_code == 200
    assert client.graph.props["P1"]["standardMatch"] == "suggested"


def test_queries_avoid_map_params_and_age_unsupported_forms(client):
    client.post("/api/standard-items/propagation", json={"propertyId": "P1"})
    _apply(client, propagateTo=["P2"])
    client.post("/api/standard-items/revert", json={"propertyId": "P1"})
    for q in client.graph.queries:
        assert "$v." not in q and "+=" not in q
        for bad in ("OPTIONAL MATCH", "COUNT {", "EXISTS {", "COLLECT {"):
            assert bad not in q
        # 패턴 안에서 다른 변수 칸을 쓰지 않는다(`{parentId: c.id}`) — WHERE 로
        assert not re.search(r"\{[^}]*:\s*[a-z]\.\w+", q), q
