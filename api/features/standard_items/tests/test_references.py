"""참조 VO 는 부모 Aggregate 의 키를 따른다(2026-12-01) — references.sync_reference_vos · embedded 막기 · 생성 건너뛰기."""

from __future__ import annotations

import asyncio
import json

from api.features.standard_items import embedded as embedded_mod
from api.features.standard_items.references import FOLLOW, is_reference_vo, sync_reference_vos


class _Res(list):
    def single(self):
        return self[0] if self else None


class _Tx:
    """Order(키 ORD_NO 확정) · Shipment(OrderReference → Order) · GWT 하나."""

    def __init__(self, key_confirmed=True):
        self.aggs = {
            "A-ORD": {"name": "Order", "v": json.dumps([])},
            "A-SHP": {"name": "Shipment", "v": json.dumps([
                {"name": "OrderReference", "referencedAggregateName": "Order", "referencedAggregateField": "id",
                 "fields": [{"name": "orderId", "type": "String", "displayName": "주문 ID"}]},
                {"name": "Address", "fields": [{"name": "street", "type": "String"}]},
            ])},
        }
        self.key = {"pid": "A-ORD", "name": "ORD_NO", "displayName": "주문번호", "originalName": "orderId",
                    "standardMatch": "confirmed" if key_confirmed else "suggested", "standardId": "ORD_NO",
                    "standardName": "주문번호", "standardValueType": "VARCHAR", "standardDataLength": "20"}
        self.gwt = json.dumps([{"givenFieldValues": {"orderRef": {"orderId": "O-1"}}, "whenFieldValues": {}, "thenFieldValues": {}}])

    def run(self, q, **kw):
        if q.startswith("MATCH (a:Aggregate) RETURN a.id AS id, a.name AS name, a.valueObjects AS v"):
            return _Res({"id": i, "name": a["name"], "v": a["v"]} for i, a in self.aggs.items())
        if "p.parentType = 'Aggregate' AND p.parentId IN $ids AND p.isKey = true" in q:
            return _Res([dict(self.key)] if "A-ORD" in kw["ids"] else [])
        if q.startswith("MATCH (a:Aggregate {id: $id}) SET a.valueObjects = $v"):
            self.aggs[kw["id"]]["v"] = kw["v"]
            return _Res()
        if "-[:HAS_COMMAND]->(c:Command) RETURN c.id" in q:
            return _Res([{"id": "C-SHP"}] if kw["id"] == "A-SHP" else [])
        if "-[:EMITS]->(e:Event)" in q:
            return _Res()
        if "-[:HAS_GWT]->(g:GWT) WHERE par.id IN $ids" in q:
            return _Res([{"id": "G1", "tc": self.gwt}] if "C-SHP" in kw["ids"] else [])
        if "(g:GWT)-[:REFERENCES]->(par:" in q:
            return _Res()
        if q.startswith("MATCH (g:GWT {id: $id}) SET g.testCases"):
            self.gwt = kw["tc"]
            return _Res()
        raise AssertionError(q)


def _ref_field(tx):
    return json.loads(tx.aggs["A-SHP"]["v"])[0]["fields"][0]


def test_follows_confirmed_parent_key_then_reverts():
    tx = _Tx()
    assert sync_reference_vos(tx, ["A-ORD"]) == 1
    f = _ref_field(tx)
    assert f["name"] == "ORD_NO" and f["originalName"] == "orderId" and f["displayName"] == "주문번호"
    assert f["standardId"] == "ORD_NO" and f["standardConfirmedBy"] == FOLLOW
    assert json.loads(tx.aggs["A-SHP"]["v"])[1]["fields"][0]["name"] == "street"      # 참조 아닌 VO 는 그대로
    assert json.loads(tx.gwt)[0]["givenFieldValues"]["orderRef"] == {"ORD_NO": "O-1"}  # GWT 중첩 키도
    assert sync_reference_vos(tx, ["A-ORD"]) == 0                                       # 다시 해도 같다

    tx.key["standardMatch"] = "suggested"                                               # 부모 표준을 되돌렸다
    assert sync_reference_vos(tx, ["A-ORD"]) == 1
    f = _ref_field(tx)
    assert f["name"] == "orderId" and f["displayName"] == "주문 ID" and "standardId" not in f
    assert json.loads(tx.gwt)[0]["givenFieldValues"]["orderRef"] == {"orderId": "O-1"}


def test_parent_not_confirmed_leaves_reference_alone_and_other_parent_ignored():
    tx = _Tx(key_confirmed=False)
    assert sync_reference_vos(tx) == 0 and _ref_field(tx)["name"] == "orderId"
    tx2 = _Tx()
    assert sync_reference_vos(tx2, ["A-OTHER"]) == 0


def test_is_reference_vo():
    assert is_reference_vo({"referencedAggregateName": "Cart"}) and not is_reference_vo({"name": "Address"})


def test_generation_skips_reference_vo_fields(monkeypatch):
    seen = []

    async def fake_annotate(rows):
        seen.extend(r["parentId"] for r in rows)
        return [{**r, "standardMatch": "not_found"} for r in rows]

    monkeypatch.setattr(embedded_mod, "annotate_property_rows", fake_annotate)
    vos = [{"name": "CartReference", "referencedAggregateName": "Cart", "fields": [{"name": "cartId", "type": "String"}]},
           {"name": "Address", "fields": [{"name": "street", "type": "String"}]}]
    _, out = asyncio.run(embedded_mod.annotate_embedded([], vos, "Order"))
    assert seen == ["Order::Address"]
    assert "standardMatch" not in out[0]["fields"][0] and out[1]["fields"][0]["standardMatch"] == "not_found"
