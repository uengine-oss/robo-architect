from __future__ import annotations

from api.features.deliverables import architecture_document as ad


def _tree():
    """BC 하나짜리 full-tree 축소본 — `build_context_full_tree` 반환 형태."""
    return {
        "id": "bc-1",
        "name": "OrderManagement",
        "displayName": "주문 관리",
        "aggregates": [
            {
                "id": "agg-1",
                "name": "Order",
                "displayName": "주문",
                "commands": [
                    {
                        "id": "cmd-1",
                        "name": "PlaceOrder",
                        "displayName": "주문 생성",
                        "events": [{"id": "evt-1", "name": "OrderPlaced", "displayName": "주문 생성됨"}],
                    }
                ],
                # Command 아래에서 이미 잡힌 Event 가 Aggregate 아래에도 나타나는 경우
                "events": [{"id": "evt-1", "name": "OrderPlaced", "displayName": "주문 생성됨"}],
            }
        ],
        "policies": [{"id": "pol-1", "name": "NotifyOnPlaced", "displayName": "생성 시 알림"}],
        "readmodels": [{"id": "rm-1", "name": "OrderDetail", "displayName": "주문 상세"}],
    }


def test_collect_elements_dedupes_events_seen_twice():
    els = ad._collect_elements([_tree()])
    ids = [e["id"] for e in els]

    assert ids.count("evt-1") == 1
    assert {e["type"] for e in els} == {"service", "aggregate", "command", "event", "policy", "readModel"}


def test_traceability_direct_and_inferred(monkeypatch):
    """직접 IMPLEMENTS 가 있으면 direct, 없으면 상위 Aggregate 매핑을 상속한다."""
    monkeypatch.setattr(ad, "_fetch_all_user_stories", lambda sid: [
        {"id": "US-001", "role": "고객", "action": "주문한다"},
    ])
    monkeypatch.setattr(
        ad,
        "_fetch_direct_links",
        lambda sid: {
            "bc-1": [{"id": "US-001", "role": "고객", "action": "주문한다"}],
            "agg-1": [{"id": "US-001", "role": "고객", "action": "주문한다"}],
            # cmd-1 / evt-1 은 직접 연결 없음 → agg-1 상속
            # pol-1 / rm-1 은 Aggregate 부모가 없으므로 미매핑
        },
    )
    monkeypatch.setattr(ad, "_fetch_flow_links", lambda: {"emittedBy": {}, "triggeredBy": {}, "invokes": {}})
    m = ad._build_traceability_matrix("sid", [_tree()])

    assert [g["us"]["id"] for g in m["groups"]] == ["US-001"]
    assert {r["type"] for r in m["groups"][0]["rows"]} == {"service", "aggregate"}
    assert all(r["provenance"] == "direct" for r in m["groups"][0]["rows"])

    assert {r["type"] for r in m["inferred"]} == {"command", "event"}
    assert m["inferred"][0]["inferredUs"] == "US-001"

    # 근거 없는 요소를 BC 의 US 전체에 붙이지 않고 정직하게 미매핑으로 남긴다.
    assert {r["type"] for r in m["unmapped"]} == {"policy", "readModel"}

    assert m["summary"] == {
        "elements": 6,
        "directElements": 2,
        "viaElements": 0,
        "inferredElements": 2,
        "unmappedElements": 2,
        "mappedUserStories": 1,
        "userStories": 1,
        "storiesWithoutElements": 0,
        "directRatio": round(2 / 6, 4),
        "tracedRatio": round(2 / 6, 4),
    }


def test_traceability_event_and_policy_follow_the_flow(monkeypatch):
    """Event 는 일으키는 Command 의, Policy 는 트리거하는 Event(의 Command) 의 스토리를 따른다 (2026-11-24).

    전에는 이벤트가 전부 '추론 매핑'(상위 Aggregate 의 스토리 전부)으로 몰렸다.
    """
    us1 = {"id": "US-001", "role": "고객", "action": "주문한다"}
    us2 = {"id": "US-002", "role": "고객", "action": "조회한다"}
    monkeypatch.setattr(ad, "_fetch_all_user_stories", lambda sid: [us1, us2])
    monkeypatch.setattr(ad, "_fetch_direct_links", lambda sid: {
        "agg-1": [us1, us2],          # Aggregate 는 스토리 둘
        "cmd-1": [us1],               # Command 는 하나
    })
    monkeypatch.setattr(ad, "_fetch_flow_links", lambda: {
        "emittedBy": {"evt-1": ["cmd-1"]},
        "triggeredBy": {"pol-1": ["evt-1"]},
        "invokes": {},
    })
    m = ad._build_traceability_matrix("sid", [_tree()])

    rows = {r["id"]: r for g in m["groups"] for r in g["rows"] if g["us"]["id"] == "US-001"}
    assert rows["evt-1"]["provenance"] == "via" and "주문 생성" in rows["evt-1"]["via"]
    assert rows["pol-1"]["provenance"] == "via" and rows["pol-1"]["via"].startswith("Event 경유")
    # 이벤트는 Aggregate 의 스토리 전부(US-002)로 퍼지지 않는다
    us2_ids = {r["id"] for g in m["groups"] if g["us"]["id"] == "US-002" for r in g["rows"]}
    assert "evt-1" not in us2_ids
    assert m["inferred"] == []
    assert m["summary"]["viaElements"] == 2 and m["summary"]["tracedRatio"] > m["summary"]["directRatio"]


def test_traceability_all_unmapped_when_no_links(monkeypatch):
    monkeypatch.setattr(ad, "_fetch_all_user_stories", lambda sid: [])
    monkeypatch.setattr(ad, "_fetch_direct_links", lambda sid: {})
    monkeypatch.setattr(ad, "_fetch_flow_links", lambda: {"emittedBy": {}, "triggeredBy": {}, "invokes": {}})
    m = ad._build_traceability_matrix("sid", [_tree()])

    assert m["groups"] == []
    assert m["inferred"] == []
    assert len(m["unmapped"]) == 6
    assert m["summary"]["directRatio"] == 0.0


def test_설계_요소가_없는_스토리도_매트릭스에_남는다(monkeypatch):
    """**요소 기준으로만 그룹을 만들면 이런 스토리는 통째로 사라진다.**

    비기능 요구(암호화·성능)는 설계 요소로 안 떨어지는 것이 정상인데, 그렇다고
    추적성 문서에서 없어지면 **요구가 누락된 것과 구별되지 않는다.**
    """
    monkeypatch.setattr(ad, "_fetch_all_user_stories", lambda sid: [
        {"id": "US-FR-001", "displayName": "주문한다", "epicId": "EP-001",
         "epicName": "주문", "taskIds": ["US-FR-001-TASK-001"],
         "taskNames": ["주문 등록"]},
        {"id": "US-NFR-001", "displayName": "개인정보 보호", "epicId": "EP-007",
         "epicName": "보안", "taskIds": [], "taskNames": []},
    ])
    monkeypatch.setattr(ad, "_fetch_direct_links", lambda sid: {
        "bc-1": [{"id": "US-FR-001", "displayName": "주문한다"}],
    })
    m = ad._build_traceability_matrix("sid", [_tree()])

    assert [g["us"]["id"] for g in m["groups"]] == ["US-FR-001", "US-NFR-001"]
    assert m["storiesWithoutElements"] == ["US-NFR-001"]
    assert m["summary"]["userStories"] == 2
    assert m["summary"]["mappedUserStories"] == 1


def test_에픽과_태스크가_매트릭스에_실린다(monkeypatch):
    """구조화된 US 문서는 에픽으로 묶고 스토리를 태스크로 다시 쪼갠다. 두 축이 없으면
    고객이 자기 문서의 구조를 이 매트릭스에서 못 찾는다."""
    monkeypatch.setattr(ad, "_fetch_all_user_stories", lambda sid: [])
    monkeypatch.setattr(ad, "_fetch_direct_links", lambda sid: {
        "bc-1": [{
            "id": "US-FR-001", "role": "인사업무담당자", "action": "수립한다",
            "displayName": "시뮬레이션 기반 인력계획 수립",
            "epicId": "EP-001", "epicName": "인사 의사결정",
            "taskIds": ["US-FR-001-TASK-001", "US-FR-001-TASK-002"],
            "taskNames": ["시나리오 등록", "시뮬레이션 실행"],
        }],
    })
    us = ad._build_traceability_matrix("sid", [_tree()])["groups"][0]["us"]

    # 문서가 준 이름이 이긴다 — 우리가 조립한 "역할: 행위" 로 바꾸면 고객이
    # 자기 문서에서 못 찾는다.
    assert us["name"] == "시뮬레이션 기반 인력계획 수립"
    assert (us["epicId"], us["epicName"]) == ("EP-001", "인사 의사결정")
    assert us["tasks"] == [
        {"id": "US-FR-001-TASK-001", "name": "시나리오 등록"},
        {"id": "US-FR-001-TASK-002", "name": "시뮬레이션 실행"},
    ]


def test_태스크_배열_길이가_어긋나도_안_깨진다(monkeypatch):
    """id 와 name 을 **따로** 저장한다(Ontological 이 dict 배열을 못 담는다).
    한쪽이 짧게 저장된 옛 데이터가 있어도 문서 생성이 멈추면 안 된다."""
    monkeypatch.setattr(ad, "_fetch_all_user_stories", lambda sid: [])
    monkeypatch.setattr(ad, "_fetch_direct_links", lambda sid: {
        "bc-1": [{"id": "US-FR-001", "displayName": "이름",
                  "taskIds": ["T-1", "T-2"], "taskNames": ["하나"]}],
    })
    us = ad._build_traceability_matrix("sid", [_tree()])["groups"][0]["us"]
    assert us["tasks"] == [{"id": "T-1", "name": "하나"}]


def _snapshot():
    return {
        "processes": [{"id": "proc-1", "name": "주문 처리", "description": "설명"}],
        "actors": [
            {"id": "actor-1", "label": "고객", "description": "주문자"},
            {"id": "actor-2", "label": "상담사", "description": "지원"},
        ],
        "tasks": [
            {"id": "task-2", "process_id": "proc-1", "name": "검증", "sequence_index": 1, "actor_ids": ["actor-2"]},
            {"id": "task-1", "process_id": "proc-1", "name": "접수", "sequence_index": 0, "actor_ids": ["actor-1"], "source_section": "1단계"},
            # sequence_index 가 없는 Task 는 뒤로 밀린다.
            {"id": "task-3", "process_id": "proc-1", "name": "종료", "sequence_index": None, "actor_ids": []},
        ],
        "glossary": [{"term": "자동납부"}],
        "bpmn_xml": "<xml/>",
    }


def test_value_stream_orders_tasks_and_resolves_actors():
    vs = ad._build_value_stream(_snapshot(), {"task-1": [{"id": "US-001", "name": "고객: 주문한다"}]})
    path = vs["processes"][0]["linearPaths"][0]

    assert [step["displayName"] for step in path] == ["접수", "검증", "종료"]
    assert [step["actor"] for step in path] == ["고객", "상담사", ""]
    assert path[0]["promotedTo"] == [{"id": "US-001", "name": "고객: 주문한다"}]
    assert path[0]["sourceSection"] == "1단계"
    assert vs["processes"][0]["actors"] == ["고객", "상담사"]
    assert vs["processes"][0]["taskCount"] == 3
    assert vs["bpmnXml"] == "<xml/>"


def test_value_stream_process_without_tasks_has_no_path():
    snap = _snapshot()
    snap["tasks"] = []
    vs = ad._build_value_stream(snap, {})

    assert vs["processes"][0]["linearPaths"] == []
    assert vs["processes"][0]["taskCount"] == 0


def test_section_keys_match_reference_template():
    """기준 템플릿(DocumentTemplate.vue)의 섹션 구성과 순서를 유지한다."""
    assert ad.SECTION_KEYS == [
        "userScenario",
        "valueStream",
        "boundedContext",
        "aggregateDesign",
        "eventStorming",
        "apiSpecification",
        "aggregateDetail",
        "traceabilityMatrix",
    ]


# ---------------------------------------------------------------------------
# 세션 목록
# ---------------------------------------------------------------------------


class _Rec(dict):
    pass


class _Session:
    """Cypher 본문으로 어떤 질의인지 구분하는 최소 스텁."""

    def __init__(self, rows, name="주문 처리"):
        self.rows = rows
        self.name = name

    def run(self, query, **params):
        if "BpmProcess {session_id: $sid}" in query and "RETURN p.name" in query:
            return _Result(single=_Rec({"name": self.name}))
        return _Result(rows=[_Rec(r) for r in self.rows])


class _Result:
    def __init__(self, rows=None, single=None):
        self._rows = rows or []
        self._single = single

    def __iter__(self):
        return iter(self._rows)

    def single(self):
        return self._single


class _Ctx:
    def __init__(self, s):
        self.s = s

    def __enter__(self):
        return self.s

    def __exit__(self, *a):
        return False


def test_list_sessions_marks_exportable(monkeypatch):
    """ES 승격이 끝나 BC 가 있는 세션만 산출물을 만들 수 있다."""
    rows = [
        {"id": "sess-a", "updatedAt": "2026-08-27T04:17:06Z", "processes": 2,
         "tasks": 19, "boundedContexts": 3, "userStories": 19},
        {"id": "sess-b", "updatedAt": "2026-08-26T00:00:00Z", "processes": 1,
         "tasks": 5, "boundedContexts": 0, "userStories": 0},
    ]
    monkeypatch.setattr(ad, "get_session", lambda: _Ctx(_Session(rows)))
    out = ad.list_sessions()

    assert [s["id"] for s in out] == ["sess-a", "sess-b"]
    assert out[0]["exportable"] is True
    assert out[1]["exportable"] is False   # BC 0 → 산출물 불가


def test_list_sessions_falls_back_to_id_when_unnamed(monkeypatch):
    """프로세스 이름이 없으면 세션 id 를 이름으로 쓴다 — 빈 라벨을 만들지 않는다."""
    rows = [{"id": "sess-a", "updatedAt": None, "processes": 0,
             "tasks": 0, "boundedContexts": 1, "userStories": 2}]
    monkeypatch.setattr(ad, "get_session", lambda: _Ctx(_Session(rows, name=None)))
    out = ad.list_sessions()

    assert out[0]["name"] == "sess-a"


def test_list_sessions_empty(monkeypatch):
    monkeypatch.setattr(ad, "get_session", lambda: _Ctx(_Session([])))

    assert ad.list_sessions() == []


def test_list_sessions_includes_standard_upload_without_bpm_session(monkeypatch):
    """파일 업로드는 BC 에만 session_id 를 남겨도 템플릿 목록에 보여야 한다."""
    class StandardOnlySession(_Session):
        def run(self, query, **params):
            if "MATCH (s:BpmSession)" in query:
                return _Result(rows=[])
            if "MATCH (seed:BoundedContext)" in query:
                return _Result(rows=[_Rec({
                    "id": "upload-session", "updatedAt": None,
                    "processes": 0, "tasks": 0,
                    "boundedContexts": 10, "userStories": 30,
                })])
            return super().run(query, **params)

    monkeypatch.setattr(ad, "get_session", lambda: _Ctx(StandardOnlySession([], name=None)))

    assert ad.list_sessions() == [{
        "id": "upload-session", "updatedAt": None,
        "processes": 0, "tasks": 0,
        "boundedContexts": 10, "userStories": 30,
        "name": "upload-session", "exportable": True,
    }]
