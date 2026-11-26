# -*- coding: utf-8 -*-
"""BPM 탐색/ES 승격은 자신을 만든 프로젝트 분석과 일치해야 한다."""

from contextlib import contextmanager
from pathlib import Path

import pytest

from api.features.ingestion.hybrid import analysis_binding


class _Analyzer:
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def run(self, query, **params):
        return self.rows


class _Design:
    def __init__(self, record=None):
        self.record = record
        self.calls = []

    def run(self, query, **params):
        self.calls.append((query, params))
        return _Result(self.record)


class _Result:
    def __init__(self, record):
        self.record = record

    def single(self):
        return self.record


def _analyzer_rows(summary="요약"):
    return [{
        "kind": "node", "item_key": "fn-1", "item_labels": ["FUNCTION"],
        "item_values": ["applyLeave", summary],
    }]


def _wire(monkeypatch, design_record):
    design = _Design(design_record)

    @contextmanager
    def design_session():
        yield design

    monkeypatch.setattr(analysis_binding, "get_session", design_session)
    monkeypatch.setattr(analysis_binding, "design_database", lambda: "prj_a")
    monkeypatch.setattr(analysis_binding, "analyzer_database", lambda: "prj_a_a")
    monkeypatch.setattr(
        analysis_binding, "analyzer_session", lambda: _Analyzer(_analyzer_rows()),
    )
    return design


def test_binding_records_design_analyzer_and_content_fingerprint(monkeypatch):
    design = _wire(monkeypatch, {"id": "s1"})

    out = analysis_binding.bind_session_to_current_analysis("s1")

    assert out["design_graph"] == "prj_a"
    assert out["analyzer_graph"] == "prj_a_a"
    assert len(out["fingerprint"]) == 64
    params = design.calls[0][1]
    assert params["design"] == "prj_a" and params["analyzer"] == "prj_a_a"


def test_guard_rejects_another_projects_analysis(monkeypatch):
    _wire(monkeypatch, {
        "design_graph": "prj_a", "analyzer_graph": "prj_b_a",
        "analysis_fingerprint": "old",
    })

    with pytest.raises(analysis_binding.AnalysisBindingError) as caught:
        analysis_binding.assert_session_analysis_binding("s1")

    assert caught.value.code == "ANALYSIS_PROJECT_MISMATCH"


def test_guard_rejects_reanalysis_before_process_and_es_regeneration(monkeypatch):
    _wire(monkeypatch, {
        "design_graph": "prj_a", "analyzer_graph": "prj_a_a",
        "analysis_fingerprint": "fingerprint-before-reanalysis",
    })

    with pytest.raises(analysis_binding.AnalysisBindingError) as caught:
        analysis_binding.assert_session_analysis_binding("s1")

    assert caught.value.code == "ANALYSIS_CONTENT_CHANGED"


def test_guard_accepts_same_project_same_analysis(monkeypatch):
    _wire(monkeypatch, {"unused": True})
    fingerprint = analysis_binding.current_analysis_fingerprint()
    _wire(monkeypatch, {
        "design_graph": "prj_a", "analyzer_graph": "prj_a_a",
        "analysis_fingerprint": fingerprint,
    })

    out = analysis_binding.assert_session_analysis_binding("s1")

    assert out["fingerprint"] == fingerprint


def _same_key_rows():
    """이름이 같은 메서드 둘 — 같은 (kind, key) 끼리 순서는 DB 가 정하지 않는다."""
    return [
        {"kind": "node", "item_key": "close", "item_labels": ["METHOD"], "item_values": ["close", "A 를 닫는다"]},
        {"kind": "node", "item_key": "close", "item_labels": ["METHOD"], "item_values": ["close", "B 를 닫는다"]},
        {"kind": "relationship", "item_key": "WRITES", "item_labels": [], "item_values": ["close", "T1", "", "", ""]},
        {"kind": "relationship", "item_key": "WRITES", "item_labels": [], "item_values": ["close", "T2", "", "", ""]},
    ]


def test_fingerprint_does_not_depend_on_row_order(monkeypatch):
    """AGE 는 같은 키 행의 순서를 부를 때마다 바꾼다 — 분석이 그대로면 지문도 그대로여야 한다(2026-11-26)."""
    rows = _same_key_rows()
    monkeypatch.setattr(analysis_binding, "analyzer_session", lambda: _Analyzer(rows))
    first = analysis_binding.current_analysis_fingerprint()
    monkeypatch.setattr(analysis_binding, "analyzer_session", lambda: _Analyzer(list(reversed(rows))))
    assert analysis_binding.current_analysis_fingerprint() == first


def test_fingerprint_still_sees_a_real_change(monkeypatch):
    rows = _same_key_rows()
    monkeypatch.setattr(analysis_binding, "analyzer_session", lambda: _Analyzer(rows))
    first = analysis_binding.current_analysis_fingerprint()
    changed = [dict(r) for r in rows]
    changed[3] = {**changed[3], "item_values": ["close", "T3", "", "", ""]}
    monkeypatch.setattr(analysis_binding, "analyzer_session", lambda: _Analyzer(changed))
    assert analysis_binding.current_analysis_fingerprint() != first


def test_guard_accepts_binding_made_with_the_old_ordered_fingerprint(monkeypatch):
    """11-26 전에 결합된 BPM(순서를 탄 지문)도 같은 순서로 읽히면 그대로 받는다."""
    _wire(monkeypatch, {"unused": True})
    old = analysis_binding._digest(analysis_binding._canonical_rows())
    _wire(monkeypatch, {
        "design_graph": "prj_a", "analyzer_graph": "prj_a_a",
        "analysis_fingerprint": old,
    })
    analysis_binding.assert_session_analysis_binding("s1")


def test_promotion_checks_binding_before_deleting_previous_es():
    source = Path("api/features/ingestion/hybrid/router.py").read_text(encoding="utf-8")
    function = source[source.index("async def promote_start"):source.index("async def reset_promotion")]
    assert function.index("assert_session_analysis_binding") < function.index("clear_promoted_nodes")
