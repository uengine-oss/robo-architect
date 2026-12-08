"""적재 세션은 연 사람의 것이다 — 같은 프로젝트의 다른 사람도 엿보거나 멈추지 못한다.

자체 점검(12-08 수동 항목 19 · 44)에서 나온 것: 메모리 세션에 주인 확인이 없어
로그인한 누구나 남의 세션을 목록으로 보고 스트림을 듣고 멈춤 · 재개 · 취소할 수 있었다.
주인이 없는 세션(단일 PC · 인증 끔)은 예전처럼 누구나 본다.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.features.ingestion import ingestion_sessions as sessions
from api.features.ingestion import router as ingest_router
from api.features.ingestion.hybrid import router as hybrid_router


def _uid_from_header(request) -> str:
    return request.headers.get("x-test-uid", "")


@pytest.fixture()
def client(monkeypatch):
    # 토큰 검증 대신 머리글로 사람을 정한다 — 여기서 보는 것은 주인 확인뿐이다.
    monkeypatch.setattr(ingest_router, "request_uid", _uid_from_header)
    monkeypatch.setattr(hybrid_router, "request_uid", _uid_from_header)
    monkeypatch.setattr(sessions, "_sessions", {})
    app = FastAPI()
    app.include_router(ingest_router.router)
    app.include_router(hybrid_router.router)
    return TestClient(app)


def _session(uid: str = "") -> sessions.IngestionSession:
    s = sessions.create_session()
    s.uid = uid
    return s


ALICE = {"x-test-uid": "alice"}
BOB = {"x-test-uid": "bob"}


def test_status_only_for_owner(client):
    s = _session("alice")
    assert client.get(f"/api/ingest/session/{s.id}/status", headers=ALICE).json()["active"] is True
    assert client.get(f"/api/ingest/session/{s.id}/status", headers=BOB).json()["active"] is False


def test_list_hides_others(client):
    mine = _session("alice")
    theirs = _session("bob")
    ids = {row["id"] for row in client.get("/api/ingest/sessions", headers=ALICE).json()}
    assert mine.id in ids
    assert theirs.id not in ids


def test_stream_of_others_is_not_found(client):
    s = _session("alice")
    assert client.get(f"/api/ingest/stream/{s.id}", headers=BOB).status_code == 404
    assert client.get(f"/api/ingest/hybrid/stream/{s.id}", headers=BOB).status_code == 404


def test_pause_resume_cancel_of_others_do_nothing(client):
    s = _session("alice")
    assert client.post(f"/api/ingest/{s.id}/pause", headers=BOB).status_code == 404
    assert s.is_paused is False

    s.is_paused = True
    assert client.post(f"/api/ingest/{s.id}/resume", headers=BOB).status_code == 404
    assert s.is_paused is True
    s.is_paused = False

    # 취소는 원래 "없는 세션"에도 성공으로 답한다 — 남의 세션도 그렇게 보이고, 실제로 안 멈춘다.
    assert client.post(f"/api/ingest/{s.id}/cancel", headers=BOB).status_code == 200
    assert s.is_cancelled is False


def test_owner_can_pause(client):
    s = _session("alice")
    r = client.post(f"/api/ingest/{s.id}/pause", headers=ALICE)
    assert r.status_code == 200
    assert s.is_paused is True


def test_ownerless_session_is_shared(client):
    """단일 PC · 인증 끔: 세션에 주인이 없고 요청에도 사람이 없다."""
    s = _session("")
    assert client.get(f"/api/ingest/session/{s.id}/status").json()["active"] is True
    assert s.id in {row["id"] for row in client.get("/api/ingest/sessions").json()}


def test_promote_cannot_overwrite_others_session(client):
    s = _session("alice")
    r = client.post(f"/api/ingest/hybrid/{s.id}/promote-to-es", headers=BOB, json={})
    assert r.status_code == 404
    assert sessions._sessions[s.id] is s
