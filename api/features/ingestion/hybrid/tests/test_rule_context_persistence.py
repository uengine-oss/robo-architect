# -*- coding: utf-8 -*-
"""탐색 시점의 분석 출처가 다음 프로젝트 분석 뒤에도 남는다."""

from contextlib import contextmanager

from api.features.ingestion.hybrid.contracts import RuleContext, RuleDTO
from api.features.ingestion.hybrid.mapper import rule_context
from api.features.ingestion.hybrid.ontology import neo4j_ops


class _Record(dict):
    pass


class _AnalyzerSession:
    """루틴 찾기 질의에는 `records` 를, 주변 질의(`routine_neighbors`)에는 `neighbors[종류]` 를 준다."""

    _KINDS = (("[:CALLS]->(c)-[:PARENT_OF*0..]->(n)-[:READS]", "reads_tables_via_calls"),
              ("[:CALLS]->(c)-[:PARENT_OF*0..]->(n)-[:WRITES]", "writes_tables_via_calls"),
              ("(f)-[:PARENT_OF*0..]->(n)-[:READS]", "reads_tables"),
              ("(f)-[:PARENT_OF*0..]->(n)-[:WRITES]", "writes_tables"),
              ("(p)-[:PARENT_OF]->(c)-[:PARENT_OF]->(f)", "container_parent"),
              ("(c)-[:PARENT_OF]->(f)", "parent_container"),
              ("(c)-[:CALLS]->(f)", "callers"),
              ("(f)-[:CALLS]->(c)", "callees"))

    def __init__(self, records, neighbors=None):
        self.records = records
        self.neighbors = neighbors or {}
        self.params = None
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def run(self, query, **params):
        self.queries.append(query)
        if "$ids" not in query:
            self.params = params
            return self.records
        for marker, kind in self._KINDS:
            if marker in query:
                return self.neighbors.get(kind, [])
        return []


class _WriteSession:
    def __init__(self):
        self.calls = []

    def run(self, query, **params):
        self.calls.append((query, params))


def test_live_graph_is_joined_by_routine_id_not_same_name(monkeypatch):
    rid = "routine-immutable-id"
    live = _AnalyzerSession(
        [_Record(rule_id="r1", routine_id=rid, summary="요약")],
        neighbors={
            "reads_tables": [{"fid": rid, "name": "EMP"}, {"fid": rid, "name": "EMP"}],
            "writes_tables": [{"fid": rid, "name": "LEAVE"}],
            "parent_container": [{"fid": rid, "name": "z"}, {"fid": rid, "name": "m"}],
            "container_parent": [{"fid": rid, "name": "p"}],
            "callers": [{"fid": rid, "name": "caller"}],
            # 다른 루틴의 것은 붙지 않는다
            "callees": [{"fid": "other", "name": "x"}],
        },
    )
    monkeypatch.setattr(rule_context, "analyzer_session", lambda: live)
    rule = RuleDTO(
        id="r1", given="g", when="w", then="t",
        source_function="applyLeave", source_module="routine-immutable-id",
    )

    out = rule_context.build_rule_contexts([rule])

    assert live.params["sources"] == [{
        "rule_id": "r1", "function_name": "applyLeave",
        "routine_id": "routine-immutable-id",
    }]
    assert out[0].reads_tables == ["EMP"]
    assert out[0].writes_tables == ["LEAVE"]
    assert out[0].parent_container == "m", "여럿이면 가장 작은 이름 — 행 순서에 기대지 않는다"
    assert out[0].container_parent == "p"
    assert out[0].callers == ["caller"] and out[0].callees == []
    # AGE 는 패턴 컴프리헨션을 받지 않는다(2026-11-26)
    assert not any("| " in q and "[(" in q for q in live.queries)
    # 지금 analyzer 계약: 루틴 정체성은 product_id. `_id` 로 찾지 않는다(Ontological).
    assert "f.product_id = source.routine_id" in rule_context._FN_LOOKUP_QUERY
    assert "._id" not in rule_context._FN_LOOKUP_QUERY


def test_missing_live_graph_keeps_rule_snapshot(monkeypatch):
    monkeypatch.setattr(rule_context, "analyzer_session", lambda: _AnalyzerSession([]))
    rule = RuleDTO(
        id="r1", given="g", when="w", then="t", source_function="gone",
        source_module="gone-id", source_summary="saved summary",
        reads_tables=["EMP"], writes_tables=["LEAVE"],
    )

    out = rule_context.build_rule_contexts([rule])[0]

    assert out.function_summary == "saved summary"
    assert out.reads_tables == ["EMP"]
    assert out.writes_tables == ["LEAVE"]


def test_exploration_persists_rule_properties_and_table_edges(monkeypatch):
    writer = _WriteSession()

    @contextmanager
    def session():
        yield writer

    monkeypatch.setattr(neo4j_ops, "get_session", session)
    ctx = RuleContext(
        rule_id="r1", given="g", when="w", then="t",
        function_summary="요약", reads_tables=["EMP"],
        writes_tables=["EMP", "LEAVE"],
    )

    neo4j_ops.save_rule_contexts("s1", [ctx])

    assert writer.calls[0][1]["reads"] == ["EMP"]
    assert writer.calls[0][1]["writes"] == ["EMP", "LEAVE"]
    edge_params = [params for query, params in writer.calls[1:]]
    assert {(p["name"], p["direction"]) for p in edge_params} == {
        ("EMP", "READS"), ("EMP", "WRITES"), ("LEAVE", "WRITES"),
    }
    assert all(p["sid"] == "s1" for p in edge_params)
