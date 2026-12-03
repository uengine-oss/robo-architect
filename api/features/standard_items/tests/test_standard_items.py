"""표준항목 공급원 · 맞추기 규칙 — 가짜 MCP 서버(로컬)로 잰다.

정확 일치 · 여럿 · 없음 · 상태 비사용 · 시간 초과 · 닿지 않음 · 꺼짐 · 저장 쿼리 · probe 스크립트.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from api.features.standard_items import annotate as annotate_mod
from api.features.standard_items.annotate import annotate_property_rows, get_standard_provider
from api.features.standard_items.matching import is_active_status
from api.features.standard_items.mcp_provider import McpDataDictionaryProvider
from api.features.standard_items.tests.fake_mcp_server import free_port, start_in_thread

REPO = Path(__file__).resolve().parents[4]


@pytest.fixture(scope="module")
def fake_url():
    server, url = start_in_thread()
    yield url
    server.should_exit = True


@pytest.fixture(autouse=True)
def _no_auto_confirm(monkeypatch):
    # 맞추기 규칙 자체를 본다 — 자동 확정(2026-11-30)은 아래 auto_ 시험에서 따로 켠다.
    monkeypatch.setenv("ROBO_STANDARD_AUTO_CONFIRM", "0")


def _row(display: str, name: str = "x") -> dict:
    return {"parentType": "Aggregate", "parentId": "A1", "name": name, "displayName": display, "type": "String"}


def _run(coro):
    return asyncio.run(coro)


def test_exact_single_match_attaches(fake_url):
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    [r] = _run(annotate_property_rows([_row("주문 번호", "orderNo")], p))
    assert r["standardMatch"] == "matched"
    assert r["standardId"] == "ORD_NO"
    assert r["standardName"] == "주문번호"
    assert r["standardValueType"] == "VARCHAR"
    assert r["standardDataLength"] == 12
    assert r["standardDecimalLength"] is None
    assert r["standardCodeItem"] == "N"
    assert r["standardSource"] == f"posco-mcp:{fake_url}"
    assert r["standardCheckedAt"]
    assert r["name"] == "orderNo"  # 원래 칸은 그대로


def test_multiple_exact_suggests_first_and_keeps_both(fake_url):
    # 2026-11-30: 같은 이름 여럿이면 공급원 순서 1위를 추천(suggested) — 둘 다 후보로 남는다.
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    [r] = _run(annotate_property_rows([_row("고객명")], p))
    assert r["standardMatch"] == "suggested"
    assert r["standardId"] == "CUST_NM" and r["standardName"] == "고객명"
    assert r["standardCandidates"] == ["고객명|CUST_NM|사용", "고객명|CUST_NAME|사용"]
    assert "같은 이름이 2건" in r["standardNote"]
    assert r["displayName"] == "고객명" and r["name"] == "x"  # 이름은 안 바꾼다


def test_similar_prefix_is_suggested_and_inactive_skipped(fake_url):
    import json

    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    [r] = _run(annotate_property_rows([_row("주문일", "orderDate")], p))
    assert r["standardMatch"] == "suggested"
    assert r["standardId"] == "ORD_DT"          # 폐기된 주문일시는 고르지 않는다
    assert r["standardDataLength"] == 8
    cands = json.loads(r["standardCandidatesJson"])
    assert [c["id"] for c in cands] == ["ORD_DT", "ORD_DTTM"]  # 사용 중이 아닌 것은 점수가 깎여 아래로
    assert cands[0]["active"] is True and cands[1]["active"] is False
    assert cands[0]["score"] == r["standardScore"] > cands[1]["score"]
    assert r["name"] == "orderDate"


def test_prefix_beats_middle_containment(fake_url):
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    [r] = _run(annotate_property_rows([_row("고객번호")], p))
    assert r["standardMatch"] == "suggested"
    assert r["standardId"] == "CUST_NO_TP"


def test_unrelated_is_not_suggested(fake_url):
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    [r] = _run(annotate_property_rows([_row("색상")], p))
    assert r["standardMatch"] == "candidates"
    assert r["standardId"] is None and r["standardScore"] is None
    assert "추천하지 않음" in r["standardNote"]


def test_id_tail_widens_and_suggests_number(fake_url):
    # 2026-11-30: `고객 ID` 는 사전에 없다 → `고객번호` · `고객` 으로 넓혀 묻고, ID 를 번호로 읽어 추천한다.
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    [r] = _run(annotate_property_rows([_row("고객 ID", "customerId")], p))
    assert r["standardMatch"] == "suggested"
    assert r["standardId"] == "CUST_NO"
    assert r["standardScore"] == 0.9            # 정확 일치(1.0)보다 아래 — '표준' 이 아니라 '추천'
    assert "넓혀 찾음" in r["standardNote"] and "‘고객’" in r["standardNote"]
    assert r["name"] == "customerId" and r["displayName"] == "고객 ID"


def test_longer_name_widens_to_head_words(fake_url):
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    [r] = _run(annotate_property_rows([_row("총 주문 금액", "totalAmount")], p))
    assert r["standardMatch"] == "suggested" and r["standardId"] == "ORD_AMT"
    assert "‘주문금액’" in r["standardNote"]


def test_not_found_stays_when_widening_finds_nothing(fake_url):
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    [r] = _run(annotate_property_rows([_row("없는 항목 ID")], p))
    assert r["standardMatch"] == "not_found"


def test_widen_forms_rules():
    from api.features.standard_items.matching import id_alias, widen_forms

    assert id_alias("고객 ID") == "고객번호" and id_alias("주문Id") == "주문번호" and id_alias("ID") is None
    assert widen_forms("고객 ID") == ["고객번호", "고객"]
    assert widen_forms("총 주문 금액") == ["주문금액", "금액", "총주문"]
    assert widen_forms("주문번호") == []        # 한 낱말 · 꼬리 없음 — 더 묻지 않는다
    assert len(widen_forms("가 나 다 라 마 바 ID")) <= 4


def test_auto_confirm_picks_top_and_renames(fake_url, monkeypatch):
    import json

    monkeypatch.setenv("ROBO_STANDARD_AUTO_CONFIRM", "1")
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    rows = [_row("주문 번호", "orderNo"), _row("주문일", "orderDate"), _row("고객 ID", "customerId"),
            _row("없는항목", "nothing"), _row("색상", "color")]
    out = _run(annotate_property_rows(rows, p))
    by = {r.get("originalName") or r["name"]: r for r in out}
    # 정확 일치 · 추천 · 넓혀 찾은 추천 — 모두 확정, 표시 이름은 표준 이름
    for n, sid, disp in (("orderNo", "ORD_NO", "주문번호"), ("orderDate", "ORD_DT", "주문일자"), ("customerId", "CUST_NO", "고객번호")):
        r = by[n]
        assert r["standardMatch"] == "confirmed" and r["standardId"] == sid and r["displayName"] == disp, r
        assert r["standardConfirmedBy"] == "auto" and r["standardConfirmedAt"]
        assert r["name"] == sid and r["originalName"] == n      # 영문 name 도 표준 ID(11-30 저녁)
        prev = json.loads(r["standardPrevJson"])
        assert prev["standardMatch"] in ("matched", "suggested") and prev["displayName"] == r["originalDisplayName"]
        assert prev["name"] == n
    assert by["orderNo"]["originalDisplayName"] == "주문 번호"
    assert by["orderNo"]["standardNote"].startswith("자동 확정(정확 일치")
    assert by["orderDate"]["standardNote"].startswith("자동 확정(추천")
    assert by["nothing"]["standardMatch"] == "not_found" and by["nothing"]["displayName"] == "없는항목"
    # 후보는 있지만 점수 0(닮은 데 없음) — 고르지 않는다
    assert by["color"]["standardMatch"] == "candidates" and by["color"]["displayName"] == "색상"


def test_auto_confirm_one_standard_per_element(fake_url, monkeypatch):
    monkeypatch.setenv("ROBO_STANDARD_AUTO_CONFIRM", "1")
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    a = {**_row("고객명", "customerName")}
    b = {**_row("고객 명", "custName")}            # 같은 요소 · 같은 표준(CUST_NM)이 될 것
    c = {**_row("고객명", "customerName"), "parentId": "A2"}   # 다른 요소는 따로
    out = _run(annotate_property_rows([a, b, c], p))
    confirmed = [r for r in out if r["standardMatch"] == "confirmed"]
    assert sorted(r["parentId"] for r in confirmed) == ["A1", "A2"]
    left = [r for r in out if r["standardMatch"] != "confirmed"][0]
    assert "자동 확정 안 함" in left["standardNote"] and left["displayName"] in ("고객명", "고객 명")


def test_auto_confirm_only_at_or_above_min_score(monkeypatch):
    # 2026-12-03 사용자: 0.7 이상만 자동 확정 · 그 아래는 후보(12-02 현장 — 낮은 점수 1위가 확정돼 엉뚱한 단어가 박혔다)
    from api.features.standard_items.contracts import StandardItem
    from api.features.standard_items.matching import (
        CANDIDATES, MATCHED, SUGGESTED, MatchResult, auto_min_score, auto_pick, suggest_min_score,
    )

    monkeypatch.setenv("ROBO_STANDARD_AUTO_CONFIRM", "1")
    monkeypatch.delenv("ROBO_STANDARD_AUTO_MIN_SCORE", raising=False)
    assert auto_min_score() == 0.7 and suggest_min_score() == 0.7
    it_a = StandardItem("고객관리번호", "CUST_MGT_NO", status="사용")
    it_b = StandardItem("폐기된것", "OLD", status="폐기")
    # 후보는 점수와 상관없이 고르지 않는다(11-30 의 '후보 1위도 확정' 을 거둬들임)
    assert auto_pick(MatchResult(CANDIDATES, None, (it_b, it_a), "x", (0.4, 0.3), None)) is None
    assert auto_pick(MatchResult(CANDIDATES, None, (it_a,), "x", (0.9,), None)) is None
    # 추천은 기준 이상만
    assert auto_pick(MatchResult(SUGGESTED, it_a, (it_a,), "x", (0.69,), 0.69)) is None
    assert auto_pick(MatchResult(SUGGESTED, it_a, (it_a,), "x", (0.7,), 0.7)) == (it_a, 0.7)
    assert auto_pick(MatchResult(MATCHED, it_a, (), None, (), 1.0)) == (it_a, 1.0)
    # .env 로 조정 · 자동 확정을 끄면 추천 기준은 예전 0.5
    monkeypatch.setenv("ROBO_STANDARD_AUTO_MIN_SCORE", "0.9")
    assert auto_pick(MatchResult(SUGGESTED, it_a, (it_a,), "x", (0.8,), 0.8)) is None
    monkeypatch.setenv("ROBO_STANDARD_AUTO_MIN_SCORE", "abc")
    assert auto_min_score() == 0.7
    monkeypatch.setenv("ROBO_STANDARD_AUTO_CONFIRM", "0")
    assert suggest_min_score() == 0.5


def test_standard_java_type_precision_mapping(monkeypatch):
    # 2026-12-03 사용자: 자리수까지 보는 매핑
    from api.features.standard_items.matching import retyped_for, standard_java_type

    monkeypatch.delenv("ROBO_STANDARD_RETYPE", raising=False)
    assert standard_java_type("VARCHAR") == "String" and standard_java_type("char") == "String"
    assert standard_java_type("NUMBER", 2, 18) == "BigDecimal"
    assert standard_java_type("NUMBER", 0, 9) == "Integer" and standard_java_type("NUMBER", None, 10) == "Long"
    assert standard_java_type("NUMBER", "0", 18) == "Long" and standard_java_type("NUMBER", 0, 22) == "BigDecimal"
    assert standard_java_type("NUMBER") == "Long"                     # 자리수를 모르면 Long
    assert standard_java_type("DATE", name="주문일자") == "LocalDate"
    assert standard_java_type("DATE", name="등록일시") == "LocalDateTime"
    assert standard_java_type("DATE") == "LocalDate"
    assert retyped_for("String", "NUMBER", 0, 5) == "Integer"
    assert standard_java_type("BLOB") is None and standard_java_type(None) is None
    assert retyped_for("Integer", "NUMBER", 2) == "BigDecimal"
    assert retyped_for("String", "NUMBER") == "Long"
    assert retyped_for("String", "VARCHAR") is None                 # 이미 같다
    for keep in ("OrderStatus", "List<Item>", "Money", "UUID", "Boolean", "", None):
        assert retyped_for(keep, "VARCHAR") is None, keep            # enum · VO · List · UUID · Boolean 은 그대로
    monkeypatch.setenv("ROBO_STANDARD_RETYPE", "0")
    assert retyped_for("String", "NUMBER") is None


def test_auto_confirm_retypes_and_keeps_prev_type(fake_url, monkeypatch):
    import json

    monkeypatch.setenv("ROBO_STANDARD_AUTO_CONFIRM", "1")
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    rows = [{**_row("주문금액", "orderAmount"), "type": "Integer"}, {**_row("주문번호", "orderNo"), "type": "Long"},
            {**_row("주문일", "orderDate"), "type": "OrderDate"}]
    out = _run(annotate_property_rows(rows, p))
    by = {r.get("originalName") or r["name"]: r for r in out}
    assert by["orderAmount"]["type"] == "BigDecimal"                 # NUMBER(18,2)
    assert json.loads(by["orderAmount"]["standardPrevJson"])["type"] == "Integer"
    assert by["orderNo"]["type"] == "String"                         # VARCHAR
    assert by["orderDate"]["type"] == "OrderDate"                    # 값 타입이 아니면 그대로


def test_below_min_score_stays_candidate_with_original_name(monkeypatch):
    # 기준 아래 1위는 '추천' 이 아니라 '후보' — 이름 · name 은 그대로(설계가 엉뚱한 단어로 바뀌지 않는다)
    from api.features.standard_items.contracts import StandardItem, StandardLookup
    from api.features.standard_items.matching import CANDIDATES, match_property, name_similarity

    monkeypatch.setenv("ROBO_STANDARD_AUTO_CONFIRM", "1")
    monkeypatch.delenv("ROBO_STANDARD_AUTO_MIN_SCORE", raising=False)
    far = StandardItem("주문취소사유코드", "ORD_CNCL_RSN_CD", status="사용")
    sc = name_similarity("주문 사유", far.standard_korean_name)
    assert 0 < sc < 0.7, sc
    r = match_property("주문 사유", StandardLookup("주문 사유", (far,), "fake", "t"))
    assert r.state == CANDIDATES and r.item is None and r.candidates == (far,)


def test_regeneration_follows_renamed_property():
    # 확정으로 name 이 ORD_DT 가 된 속성 — 다시 생성해 LLM 이 orderDate 로 주어도 그 속성으로 쓴다(중복 없음)
    from api.features.ingestion.event_storming.neo4j_ops.properties import PropertyOps

    calls: list[tuple[str, list]] = []

    class _Res:
        def single(self):
            return {"upserted": 1}

    class _Session:
        def run(self, q, rows=None, **kw):
            if "p.originalName IS NOT NULL" in q:
                assert kw["pids"] == ["A1"]
                return [{"t": "Aggregate", "pid": "A1", "o": "orderDate", "n": "ORD_DT"}]
            calls.append((q, rows))
            return _Res()

    class _Ops(PropertyOps):
        from contextlib import contextmanager

        @contextmanager
        def session(self):
            yield _Session()

    _Ops().upsert_properties_bulk([_row("주문일", "orderDate"), _row("고객명", "customerName")])
    names = [r["name"] for r in calls[0][1]]
    assert names == ["ORD_DT", "customerName"]
    assert calls[0][1][0]["originalName"] == "orderDate"


def test_name_similarity_scale():
    from api.features.standard_items.matching import SUGGEST_MIN_SCORE, name_similarity

    assert name_similarity("주문 번호", "주문번호") == 1.0
    assert 0.7 < name_similarity("주문번호", "주문번호구분") < 0.9
    assert name_similarity("관리번호", "고객관리번호") >= 0.55
    assert name_similarity("색상", "온도") < SUGGEST_MIN_SCORE
    assert name_similarity("", "주문번호") == 0.0


def test_not_found(fake_url):
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    [r] = _run(annotate_property_rows([_row("없는항목")], p))
    assert r["standardMatch"] == "not_found"
    assert r["standardId"] is None and r["standardCandidates"] == []


def test_similar_only_is_candidate_not_match(fake_url):
    # '주문번호' 로 물었을 때 함께 오는 '주문번호구분' 은 붙지 않는다 — 여기서는 '주문' 이라는 이름이 없다.
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    lk = _run(p.search("주문번호"))
    assert [i.standard_korean_name for i in lk.items] == ["주문번호", "주문번호구분"]


def test_inactive_status_is_not_attached(fake_url):
    p = McpDataDictionaryProvider(fake_url, timeout_s=5)
    [r] = _run(annotate_property_rows([_row("폐기항목")], p))
    assert r["standardMatch"] == "candidates"
    assert r["standardId"] is None
    assert "사용 중이 아님" in r["standardNote"]


def test_timeout_is_unverified_and_fast(fake_url):
    p = McpDataDictionaryProvider(fake_url, timeout_s=0.5)
    import time

    t0 = time.monotonic()
    [r] = _run(annotate_property_rows([_row("느림")], p))
    assert time.monotonic() - t0 < 2.5
    assert r["standardMatch"] == "unverified"
    assert r["standardNote"].startswith("표준 미확인")


def test_unreachable_is_unverified_then_backs_off():
    import time

    p = McpDataDictionaryProvider(f"http://127.0.0.1:{free_port()}/mcp", timeout_s=1)
    [r] = _run(annotate_property_rows([_row("주문번호")], p))
    assert r["standardMatch"] == "unverified"
    t0 = time.monotonic()
    [r2] = _run(annotate_property_rows([_row("고객명")], p))
    assert time.monotonic() - t0 < 0.2  # 직전 실패 — 다시 붙지 않는다
    assert "직전 연결 실패" in r2["standardNote"]


def test_disabled_when_env_empty(monkeypatch):
    monkeypatch.delenv("ROBO_STANDARD_MCP_URL", raising=False)
    assert get_standard_provider() is None
    rows = [_row("주문번호")]
    out = _run(annotate_property_rows(rows))
    assert out == rows and "standardMatch" not in out[0]


def test_enabled_from_env(monkeypatch, fake_url):
    monkeypatch.setenv("ROBO_STANDARD_MCP_URL", fake_url)
    monkeypatch.setattr(annotate_mod, "_provider", None)
    [r] = _run(annotate_property_rows([_row("주문번호")]))
    assert r["standardMatch"] == "matched"


def test_active_status_list_overridable(monkeypatch):
    assert is_active_status("사용")
    assert is_active_status(" 사용 중 ")
    assert not is_active_status(None)
    assert not is_active_status("폐기")
    monkeypatch.setenv("ROBO_STANDARD_ACTIVE_STATUSES", "10, 확정")
    assert is_active_status("10") and is_active_status("확정")
    assert not is_active_status("사용")


def test_persistence_writes_standard_only_for_annotated_rows():
    from api.features.ingestion.event_storming.neo4j_ops.properties import PropertyOps

    calls: list[tuple[str, list]] = []

    class _Res:
        def single(self):
            return {"upserted": 2}

    class _Session:
        def run(self, q, rows=None, **kw):
            if "p.originalName IS NOT NULL" in q:      # _follow_renamed — 바뀐 이름 없음
                return []
            calls.append((q, rows))
            return _Res()

    class _Ops(PropertyOps):
        from contextlib import contextmanager

        @contextmanager
        def session(self):
            yield _Session()

    plain = _row("고객명", "customerName")
    annotated = {**_row("주문번호", "orderNo"), "standardMatch": "matched", "standardId": "ORD_NO"}
    _Ops().upsert_properties_bulk([plain, annotated])
    std = [rows for q, rows in calls if "p.standardId =" in q]
    assert len(std) == 1 and [r["name"] for r in std[0]] == ["orderNo"]
    assert "p.standardMatch =" not in calls[0][0].replace("p.standardMatch = 'confirmed'", "")  # 기본 upsert 는 표준 칸을 쓰지 않는다
    std_q = [q for q, _ in calls if "p.standardId =" in q][0]
    assert "<> 'confirmed'" in std_q              # 사람이 확정한 것은 다시 생성해도 덮지 않는다
    assert "p.standardCandidatesJson" in std_q and "p.standardScore" in std_q
    # 기본 upsert 도 확정된 속성의 표시 이름(사람이 표준 이름으로 바꾼 것)은 덮지 않는다
    assert "WHEN p.standardMatch = 'confirmed' THEN p.displayName" in calls[0][0]
    # 자동 확정 칸도 같이 쓰고, 칸이 없는 행은 null 로 채워 넘긴다
    assert "p.standardConfirmedBy = row.standardConfirmedBy" in std_q and "p.standardPrevJson" in std_q
    assert std[0][0]["standardConfirmedBy"] is None and "originalDisplayName" in std[0][0]


@pytest.mark.parametrize("json_mode", [False, True])
def test_probe_script_against_fake(json_mode):
    server, url = start_in_thread(json_response=json_mode)
    try:
        proc = subprocess.run(
            [sys.executable, str(REPO / "deploy/posco-web/probe-standard-mcp.py"), "주문번호", url],
            capture_output=True, timeout=30,
        )
    finally:
        server.should_exit = True
    out = proc.stdout.decode("utf-8", "replace")
    assert proc.returncode == 0, out + proc.stderr.decode("utf-8", "replace")
    assert "searchDataDictionary" in out
    assert "2 건" in out
    assert "정확히 같은 것: 1 건" in out
    assert "standardItemStatus 값: 사용" in out
    assert "✗ 없음" not in out
