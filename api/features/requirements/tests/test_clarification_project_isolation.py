"""명확화 세션은 프로젝트마다 따로다(2026-12-15).

이야기 번호(US-005)는 프로젝트마다 다시 1번부터 매겨진다. 세션을 범위 id 로만 묶어서,
철강 프로젝트의 질문 대기열이 배달 앱 프로젝트의 US-005 에 그대로 나왔다.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from api.features.projects import access
from api.features.requirements.clarification_agent import clarification_coverage as cov
from api.features.requirements.clarification_agent import clarification_flags as flags
from api.features.requirements.clarification_agent import clarification_session as cs
from api.features.requirements.clarification_contracts import (
    AmbiguityCategory,
    ClarificationQuestionDTO,
    CoverageRow,
    CoverageStatus,
    QuestionType,
)
from api.features.requirements.routes import clarification as route
from api.platform.neo4j_context import Neo4jOverride, get_override, set_override

URL = "/clarification/sessions"
SCOPE = {"scopeType": "user_story", "scopeId": "US-005"}


def _graph() -> str:
    return get_override().database


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(cs, "_SESSIONS", {})
    monkeypatch.setattr(flags, "_GRAPH", None)
    monkeypatch.setattr(flags, "_FLAGS", {})
    monkeypatch.setattr(cov, "_GRAPH", None)
    monkeypatch.setattr(cov, "_COVERAGE", {})
    monkeypatch.delenv("ROBO_GRAPH_MODE", raising=False)
    monkeypatch.delenv("ROBO_AUTHORITY_URL", raising=False)
    monkeypatch.setattr(access, "request_uid", lambda r: r.headers.get("x-test-uid", "writer"))
    monkeypatch.setattr(
        access.projects, "level_of", lambda uid, g: "read" if uid == "reader" else "write"
    )
    node = SimpleNamespace(id="US-005", role="r", action="a", benefit="", priority="medium",
                           status="draft", acceptanceCriteria=[])
    monkeypatch.setattr(route, "_scope_name_and_user_stories", lambda *_a: ("US-005", [node]))
    monkeypatch.setattr(
        route,
        "run_ambiguity_scan",
        lambda reqs, on_progress: SimpleNamespace(
            questions=[ClarificationQuestionDTO(
                questionId="q1", category=AmbiguityCategory.functional_scope,
                questionType=QuestionType.short_answer, questionText=f"{_graph()} 질문",
                referencedRequirementIds=["US-005"])],
            noAmbiguities=False, deferredNote=None,
            coverage=[CoverageRow(category=AmbiguityCategory.functional_scope,
                                  status=CoverageStatus.outstanding)],
        ),
    )

    app = FastAPI()

    @app.middleware("http")
    async def _bind(request: Request, call_next):  # main.neo4j_override_middleware 와 같은 모양
        set_override(Neo4jOverride("bolt://db", "u", "p", request.headers["x-project-graph"]))
        try:
            return await call_next(request)
        finally:
            set_override(None)

    app.include_router(route.router)
    with TestClient(app) as c:
        yield c


def _h(graph: str, uid: str = "writer") -> dict:
    return {"x-project-graph": graph, "x-test-uid": uid}


def _start(client, graph: str, uid: str = "writer"):
    return client.post(URL, json=SCOPE, headers=_h(graph, uid))


def _question(client, graph: str, sid: str) -> str:
    return client.get(f"{URL}/{sid}", headers=_h(graph)).json()["questions"][0]["questionText"]


def test_same_story_id_in_another_project_gets_its_own_queue(client):
    steel = _start(client, "steel").json()["sessionId"]
    delivery = _start(client, "delivery").json()["sessionId"]

    assert steel != delivery
    assert _question(client, "steel", steel) == "steel 질문"
    assert _question(client, "delivery", delivery) == "delivery 질문"
    # 같은 프로젝트에서 다시 열면 이어진다(FR-016).
    assert _start(client, "steel").json()["sessionId"] == steel


@pytest.mark.parametrize("method,path,body", [
    ("GET", "", None),
    ("GET", "/stream", None),
    ("GET", "/summary", None),
    ("POST", "/answer", {"questionId": "q1", "mode": "skip"}),
    ("POST", "/apply", {"questionId": "q1"}),
    ("POST", "/revert", {"requirementId": "US-005"}),
    ("POST", "/end", None),
    ("POST", "/discard", None),
])
def test_session_id_is_not_reachable_from_another_project(client, method, path, body):
    sid = _start(client, "steel").json()["sessionId"]

    resp = client.request(method, f"{URL}/{sid}{path}", json=body, headers=_h("delivery"))

    assert (resp.status_code, resp.json()["detail"]) == (404, "session_not_found")
    assert client.get(f"{URL}/{sid}", headers=_h("steel")).json()["status"] == "awaiting_answers"


@pytest.mark.parametrize("path,body", [
    ("/answer", {"questionId": "q1", "mode": "skip"}),
    ("/apply", {"questionId": "q1"}),
    ("/revert", {"requirementId": "US-005"}),
    ("/end", None),
    ("/discard", None),
])
def test_reader_can_follow_but_not_change_a_session(client, path, body):
    assert _start(client, "steel", "reader").status_code == 403  # 새 스캔은 쓰기 등급만
    sid = _start(client, "steel").json()["sessionId"]

    assert _start(client, "steel", "reader").json()["sessionId"] == sid
    resp = client.post(f"{URL}/{sid}{path}", json=body, headers=_h("steel", "reader"))

    assert resp.status_code == 403
    assert client.get(f"{URL}/{sid}", headers=_h("steel")).json()["status"] == "awaiting_answers"


def test_memory_fallback_flags_and_coverage_are_per_project(client):
    _start(client, "steel")

    def _read(graph):
        set_override(Neo4jOverride("bolt://db", "u", "p", graph))
        try:
            return set(flags.snapshot()), cov.get_coverage("user_story", "US-005") is not None
        finally:
            set_override(None)

    assert _read("steel") == ({"US-005"}, True)
    assert _read("delivery") == (set(), False)
