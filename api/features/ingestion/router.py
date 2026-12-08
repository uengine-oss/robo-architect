"""
Ingestion API (feature router) - Document Upload and Real-time Processing

Business capability:
- Upload requirements documents (text, PDF)
- Stream real-time progress (SSE)
- Run Event Storming extraction workflow and persist to Neo4j
"""

from __future__ import annotations
import logging

import json
import os
import sys
import asyncio
from typing import Any, List, Optional

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile

from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse
from starlette.requests import Request

from api.features.ingestion.ingestion_contracts import IngestionPhase, ProgressEvent
from api.features.ingestion.langchain_cache import disable_langchain_cache, enable_langchain_cache, is_cache_enabled
from api.features.ingestion.ingestion_sessions import (
    active_session_count,
    add_event,
    create_session,
    delete_session,
    get_owned_session,
    list_active_sessions,
    session_visible_to,
    subscribe,
    unsubscribe,
    wait_if_paused,
)
from api.features.ingestion.ingestion_workflow_runner import run_ingestion_workflow
from api.features.ingestion import runs
from api.features.ingestion.replacement import require_replace_ack
from api.features.projects.access import request_graph, request_uid, require_write
from api.features.projects import store as projects
from api.platform.neo4j import design_database
from api.features.ingestion.requirements_document_text import extract_text_from_pdf
from api.platform.observability.request_logging import (
    http_context,
    sha256_bytes,
    summarize_for_log,
)
from api.platform.observability.smart_logger import SmartLogger

# Keep a stable import root when running the API in varied contexts (dev/prod/tests).
# Historically this module was at `api/ingestion.py` and inserted the project root.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if _PROJECT_ROOT and _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

router = APIRouter(prefix="/api/ingest", tags=["ingestion"])


@router.post("/upload")
async def upload_document(
    request: Request,
    file: Optional[UploadFile] = File(None),
    text: Optional[str] = Form(None),
    display_language: Optional[str] = Form("ko"),
    source_type: Optional[str] = Form("rfp"),
    ui_generation_mode: Optional[str] = Form("html"),
    replace_ack: bool = Query(default=False, alias="replaceAck"),
) -> dict[str, Any]:
    """
    Upload a requirements document (text or PDF) to start ingestion.
    Returns a session_id for SSE streaming of progress.
    
    Note: Large file uploads are supported.
    Text input is limited to 1024KB due to Starlette's FormData default limit.
    For large content, please use file upload instead.

    **쓰기 권한을 여기서 먼저 본다.** 안 보면 읽기 등급 사용자도 세션을 받고,
    워크플로가 지우기와 임베딩까지 간 뒤 첫 쓰기에서 DB 가 막는다 — 데이터는
    안전하지만 돈과 시간을 쓰고 화면에는 아무 말도 안 간다. 하이브리드 업로드는
    2026-10-02 에 같은 이유로 막았고(`projects/access.py`), **이 표준 경로 셋은
    그때 빠져 있었다.**
    """
    require_write(request)
    # **지울 것이 있으면 확인을 받았는지 본다** (10/7). 화면은 이미 묻지만
    # (`RequirementsIngestionModal`), 이 엔드포인트를 직접 부르면 그 문을 지나지
    # 않고 **지우기부터 시작한다.** 확인 없으면 409 + 무엇이 지워지는지.
    replacing = require_replace_ack(replace_ack)
    content = ""

    if file:
        file_content = await file.read()
        filename = file.filename or ""
        SmartLogger.log(
            "INFO",
            "Ingestion upload received (file): reading file bytes and extracting text.",
            category="ingestion.api.upload.inputs",
            params={
                **http_context(request),
                "inputs": {
                    "file": {
                        "filename": filename,
                        "content_type": getattr(file, "content_type", None),
                        "bytes": len(file_content),
                        "sha256": sha256_bytes(file_content),
                    },
                    "text_form_provided": bool(text),
                },
            },
        )
        SmartLogger.log(
            "INFO",
            "Upload received (file)",
            category="ingestion.api.upload",
            params={"filename": filename, "bytes": len(file_content)},
        )

        if filename.lower().endswith(".pdf"):
            content = extract_text_from_pdf(file_content)
        else:
            try:
                content = file_content.decode("utf-8")
            except UnicodeDecodeError:
                content = file_content.decode("latin-1")
    elif text:
        content = text
        SmartLogger.log(
            "INFO",
            "Ingestion upload received (text): starting ingestion session from raw text.",
            category="ingestion.api.upload.inputs",
            params={**http_context(request), "inputs": {"text": summarize_for_log(text)}},
        )
        SmartLogger.log(
            "INFO",
            "Upload received (text)",
            category="ingestion.api.upload",
            params={"text": content},
        )
    else:
        SmartLogger.log(
            "WARNING",
            "Ingestion upload rejected: neither 'file' nor 'text' was provided.",
            category="ingestion.api.upload.invalid",
            params=http_context(request),
        )
        raise HTTPException(status_code=400, detail="Either 'file' or 'text' must be provided")

    resolved_source_type = (source_type or "rfp").strip().lower()
    if resolved_source_type not in ("rfp", "figma"):
        resolved_source_type = "rfp"

    if not content.strip():
        SmartLogger.log(
            "WARNING",
            "Ingestion upload rejected: extracted content is empty after parsing.",
            category="ingestion.api.upload.empty",
            params={**http_context(request), "content": content},
        )
        raise HTTPException(status_code=400, detail="Document content is empty")

    SmartLogger.log(
        "INFO",
        "Ingestion content prepared: extracted text ready for workflow.",
        category="ingestion.api.upload.content",
        params={
            **http_context(request),
            "content": content,
        },
    )

    session = create_session()
    session.content = content
    # 누가 돌리는 작업인가. 강제 종료되면 **이 값만이** 경고에 이름을 붙인다(`runs.py`).
    setattr(session, "uid", request_uid(request))
    session.display_language = (display_language or "ko").strip().lower() or "ko"
    if session.display_language not in ("ko", "en"):
        session.display_language = "ko"
    session.source_type = resolved_source_type
    resolved_ui_mode = (ui_generation_mode or "html").strip().lower()
    if resolved_ui_mode not in ("html", "figma", "figma-with-components"):
        resolved_ui_mode = "html"
    session.ui_generation_mode = resolved_ui_mode
    SmartLogger.log(
        "INFO",
        "Ingestion session created",
        category="ingestion.api.upload",
        params={
            "session_id": session.id,
            "display_language": session.display_language,
            "source_type": session.source_type,
            "ui_generation_mode": session.ui_generation_mode,
        },
    )

    return {
        "session_id": session.id,
        "content_length": len(content),
        "display_language": session.display_language,
        "source_type": session.source_type,
        "ui_generation_mode": session.ui_generation_mode,
        "preview": content[:500] + "..." if len(content) > 500 else content,
    }


class FigmaUploadRequest(BaseModel):
    figma_nodes: List[dict]
    source_type: str = "figma"
    display_language: str = "ko"
    figma_file_key: str | None = None
    figma_node_id_map: dict[str, str] | None = None  # screen_name → figma_node_id
    ui_generation_mode: str = "html"  # "html" | "figma"


@router.post("/upload/figma")
async def upload_figma_document(
    request: Request,
    body: FigmaUploadRequest,
    replace_ack: bool = Query(default=False, alias="replaceAck"),
) -> dict[str, Any]:
    """
    Upload Figma node data (JSON) to start ingestion.
    Parses Figma UI element structure into requirements for Event Storming extraction.

    쓰기 권한을 먼저 본다 — `/upload` 와 같은 이유다.
    """
    require_write(request)
    require_replace_ack(replace_ack)
    if not body.figma_nodes:
        raise HTTPException(status_code=400, detail="figma_nodes must not be empty")

    SmartLogger.log(
        "INFO",
        "Ingestion upload received (figma): parsing Figma node changes.",
        category="ingestion.api.upload.figma",
        params={
            **http_context(request),
            "node_count": len(body.figma_nodes),
        },
    )

    # Serialize figma nodes as the content (JSON string for workflow)
    content = json.dumps(body.figma_nodes, ensure_ascii=False)

    session = create_session()
    session.content = content
    setattr(session, "uid", request_uid(request))
    session.display_language = (body.display_language or "ko").strip().lower() or "ko"
    if session.display_language not in ("ko", "en"):
        session.display_language = "ko"
    session.source_type = "figma"
    resolved_ui_mode_figma = (body.ui_generation_mode or "html").strip().lower()
    if resolved_ui_mode_figma not in ("html", "figma", "figma-with-components"):
        resolved_ui_mode_figma = "html"
    session.ui_generation_mode = resolved_ui_mode_figma
    # Store Figma API metadata for the ingestion workflow to preserve node IDs
    if body.figma_file_key:
        session.figma_file_key = body.figma_file_key
    if body.figma_node_id_map:
        session.figma_node_id_map = body.figma_node_id_map

    SmartLogger.log(
        "INFO",
        "Ingestion session created (figma)",
        category="ingestion.api.upload",
        params={"session_id": session.id, "display_language": session.display_language, "source_type": "figma", "node_count": len(body.figma_nodes)},
    )

    return {
        "session_id": session.id,
        "content_length": len(content),
        "display_language": session.display_language,
        "source_type": "figma",
        "preview": f"Figma storyboard: {len(body.figma_nodes)} UI elements",
    }


class DesignForUserStoriesRequest(BaseModel):
    userStoryIds: List[str]
    display_language: str = "ko"


@router.post("/user-stories/design")
async def design_for_user_stories(
    request: Request,
    body: DesignForUserStoriesRequest,
) -> dict[str, Any]:
    """선택된 User Story에 대해 기존 인제스천 설계 단계(events→aggregate→command→
    readmodel)를 정순 실행한다. 진행은 기존 `/api/ingest/stream/{session_id}` SSE로 흐른다
    (034 US7 — 기존 인제스천 루프·UI·순서 재사용).

    쓰기 권한을 먼저 본다 — 이 길도 설계 graph 에 쓴다.

    **교체 확인은 여기서 보지 않는다.** 이 길은 증분이다 — `incremental_design_runner`
    가 그래프를 지우지 않고 기존 BC·Aggregate 를 MERGE 로 재사용한다. 지우지 않는
    일에 확인을 물으면 **확인이 싸구려가 된다**(사람이 읽지 않고 누른다)."""
    require_write(request)
    ids = [i for i in (body.userStoryIds or []) if i]
    if not ids:
        raise HTTPException(status_code=400, detail="userStoryIds must not be empty")

    session = create_session()
    session.content = ""
    setattr(session, "uid", request_uid(request))
    session.display_language = (body.display_language or "ko").strip().lower() or "ko"
    session.source_type = "rfp"
    # 스트림 핸들러가 이 모드를 보고 incremental 러너로 분기한다.
    session.workflow_mode = "design_for_us"
    session.target_user_story_ids = ids

    SmartLogger.log(
        "INFO",
        "Incremental design session created",
        category="ingestion.api.design_for_us",
        params={**http_context(request), "session_id": session.id, "us_count": len(ids)},
    )
    return {"session_id": session.id, "userStoryCount": len(ids)}


@router.get("/session/{session_id}/status")
async def get_ingestion_session_status(session_id: str, request: Request) -> dict[str, Any]:
    """
    Page refresh recovery / session restore helper.

    Returns whether the session is still active, plus a compact status snapshot.
    """
    session = get_owned_session(session_id, request_uid(request))
    if not session:
        return {"active": False, "reason": "Session not found or expired"}

    if session.status == IngestionPhase.COMPLETE:
        return {"active": False, "reason": "Session completed"}

    if session.status == IngestionPhase.ERROR:
        return {"active": False, "reason": "Session has error"}

    last_event = session.events[-1] if session.events else None
    return {
        "active": True,
        "phase": session.status.value if session.status else "processing",
        "message": (last_event.get("message") if last_event else None) or "Processing...",
        "progress": (last_event.get("progress") if last_event else None) or 0,
        "isPaused": bool(getattr(session, "is_paused", False)),
        # Spec 017 (FR-009): surface suspend state + token totals on reconnect
        # so a page reload doesn't lose the chip's value or auto-resume a
        # cancelled run.
        "suspendState": getattr(session, "suspend_state", "running"),
        "tokens": {
            "total": int(getattr(session, "tokens_total", 0) or 0),
            "approximate": bool(getattr(session, "tokens_approximate", False)),
            "byPhase": dict(getattr(session, "tokens_by_phase", {}) or {}),
        } if (
            getattr(session, "tokens_total", 0) or getattr(session, "tokens_approximate", False)
        ) else None,
    }


@router.get("/stream/{session_id}")
async def stream_progress(session_id: str, request: Request, reconnect: bool = False):
    """
    SSE endpoint for streaming ingestion progress.
    Client should connect after receiving session_id from /upload.
    """
    session = get_owned_session(session_id, request_uid(request))

    if not session:
        SmartLogger.log(
            "WARNING",
            "Ingestion stream requested for missing session: client may be using an expired/invalid session_id.",
            category="ingestion.api.stream.not_found",
            params={**http_context(request), "inputs": {"session_id": session_id}, "active_sessions": active_session_count()},
        )
        raise HTTPException(status_code=404, detail="Session not found")

    SmartLogger.log(
        "INFO",
        "Ingestion stream connected: starting SSE progress events for workflow execution.",
        category="ingestion.api.stream.connected",
        params={**http_context(request), "inputs": {"session_id": session_id}},
    )

    # Create a queue for this subscriber
    subscriber_queue = subscribe(session)

    # Ensure workflow is running (single runner per session)
    if not getattr(session, "is_workflow_running", False):
        session.is_workflow_running = True

        async def _run():
            # 034 US7 — 'design_for_us' 모드면 incremental 설계 러너로 분기.
            if getattr(session, "workflow_mode", None) == "design_for_us":
                from api.features.ingestion.workflow.incremental_design_runner import (
                    run_design_for_user_stories,
                )
                _workflow_gen = run_design_for_user_stories(
                    session, getattr(session, "target_user_story_ids", []) or []
                )
            else:
                _workflow_gen = run_ingestion_workflow(session, session.content)
            try:
                async for event in _workflow_gen:
                    # Check cancellation before adding event
                    if getattr(session, "is_cancelled", False):
                        add_event(
                            session,
                            ProgressEvent(
                                phase=IngestionPhase.ERROR,
                                message="❌ 생성이 중단되었습니다",
                                progress=session.progress or 0,
                                data={"error": "Cancelled by user", "cancelled": True},
                            ),
                        )
                        return
                    add_event(session, event)
            except asyncio.CancelledError:
                # Task was cancelled, emit cancellation event
                add_event(
                    session,
                    ProgressEvent(
                        phase=IngestionPhase.ERROR,
                        message="❌ 생성이 중단되었습니다",
                        progress=session.progress or 0,
                        data={"error": "Cancelled by user", "cancelled": True},
                    ),
                )
                raise  # Re-raise to properly cancel the task
            except Exception as e:
                # Only emit error if not cancelled
                if not getattr(session, "is_cancelled", False):
                    add_event(
                        session,
                        ProgressEvent(
                            phase=IngestionPhase.ERROR,
                            message=f"❌ 오류 발생: {str(e)}",
                            progress=session.progress or 0,
                            data={"error": str(e)},
                        ),
                    )
            finally:
                session.is_workflow_running = False

        session.workflow_task = asyncio.create_task(_run())

    async def event_generator():
        SmartLogger.log(
            "INFO",
            "Ingestion stream generator started: emitting 'progress' SSE events.",
            category="ingestion.api.stream.generator_start",
            params={**http_context(request), "inputs": {"session_id": session_id, "reconnect": reconnect}},
        )
        try:
            # Replay stored events on reconnect (or when explicitly requested)
            if reconnect and session.events:
                for stored in session.events:
                    yield {"event": "progress", "data": ProgressEvent(**stored).model_dump_json()}

            # If already finished, stop immediately after replay (if any)
            if session.status in (IngestionPhase.COMPLETE, IngestionPhase.ERROR):
                return

            while True:
                if await request.is_disconnected():
                    break

                try:
                    item = await asyncio.wait_for(subscriber_queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue

                yield {"event": "progress", "data": ProgressEvent(**item).model_dump_json()}

                if item.get("phase") in (IngestionPhase.COMPLETE.value, IngestionPhase.ERROR.value):
                    break
        finally:
            unsubscribe(session, subscriber_queue)
            # Cleanup completed sessions when no subscribers remain
            if session.status in (IngestionPhase.COMPLETE, IngestionPhase.ERROR) and not session.event_queues:
                delete_session(session_id)
                SmartLogger.log(
                    "INFO",
                    "Ingestion session cleaned up: workflow completed and session removed from memory.",
                    category="ingestion.api.stream.cleaned",
                    params={**http_context(request), "inputs": {"session_id": session_id}},
                )

    return EventSourceResponse(event_generator())


@router.post("/{session_id}/pause")
async def pause_ingestion(session_id: str, request: Request) -> dict[str, Any]:
    """
    Pause an ongoing ingestion process.

    Note: the workflow pauses at the next checkpoint (cooperative pause).
    """
    session = get_owned_session(session_id, request_uid(request))
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    session.is_paused = True
    SmartLogger.log(
        "INFO",
        "Ingestion paused",
        category="ingestion.api.pause",
        params={**http_context(request), "inputs": {"session_id": session_id}},
    )
    return {"success": True, "status": "paused", "session_id": session_id, "is_paused": session.is_paused}


@router.post("/{session_id}/resume")
async def resume_ingestion(session_id: str, request: Request) -> dict[str, Any]:
    """Resume a paused ingestion process."""
    session = get_owned_session(session_id, request_uid(request))
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    if not getattr(session, "is_paused", False):
        raise HTTPException(status_code=400, detail="Ingestion is not paused")

    session.is_paused = False
    SmartLogger.log(
        "INFO",
        "Ingestion resumed",
        category="ingestion.api.resume",
        params={**http_context(request), "inputs": {"session_id": session_id}},
    )
    return {"success": True, "status": "resumed", "session_id": session_id, "is_paused": session.is_paused}


@router.post("/{session_id}/cancel")
async def cancel_ingestion(session_id: str, request: Request) -> dict[str, Any]:
    """Cancel an ongoing ingestion process."""
    session = get_owned_session(session_id, request_uid(request))
    if not session:
        # Session already expired/deleted - return success since cancellation intent is clear
        SmartLogger.log(
            "INFO",
            "Cancel requested for non-existent session: session already expired/deleted, treating as success",
            category="ingestion.api.cancel.not_found",
            params={**http_context(request), "inputs": {"session_id": session_id}},
        )
        return {"success": True, "status": "cancelled", "session_id": session_id, "message": "Session already expired or completed"}

    # Mark session as cancelled (FR-005: cooperative cancel — the suspend gate
    # will fire at the next LLM/wireframe/bulk-flush boundary).
    session.is_cancelled = True
    session.is_paused = False  # Cancel overrides pause
    # Spec 017: flip the user-visible state machine to "suspending" so the
    # frontend chip dims immediately. The workflow runner sets it to
    # "suspended" once the workflow actually unwinds through the gate.
    session.suspend_state = "suspending"

    # Spec 017 FR-005: do NOT call session.workflow_task.cancel() — that's the
    # brutal force-cancel which can leave LangChain coroutines / Neo4j writes
    # in inconsistent states. The cooperative gate (`session_call_slot`) is
    # the canonical halt mechanism. The workflow's outer except CancelledError
    # handler emits the final "suspended" event when the gate unwinds.

    # Synthetic "suspending" SSE event so the panel flips to "취소 중..."
    # within ~1 s of click without waiting for the next phase event.
    from api.features.ingestion.ingestion_contracts import ProgressEvent, IngestionPhase
    suspending_event = ProgressEvent(
        phase=session.status if session.status else IngestionPhase.PARSING,
        message="❌ 취소 요청 — 다음 LLM 호출 경계에서 정지합니다...",
        progress=session.progress or 0,
        data={"cancelRequested": True},
    )
    # Manually set the spec-017 fields (add_event will broadcast them as-is).
    try:
        suspending_event.suspendState = "suspending"
        # Include the locked-in token total so the chip stays accurate during
        # the suspend wait.
        if getattr(session, "tokens_total", 0) or getattr(session, "tokens_approximate", False):
            suspending_event.tokens = {
                "total": int(getattr(session, "tokens_total", 0) or 0),
                "approximate": bool(getattr(session, "tokens_approximate", False)),
            }
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)
    add_event(session, suspending_event)
    
    SmartLogger.log(
        "INFO",
        "Ingestion cancelled",
        category="ingestion.api.cancel",
        params={**http_context(request), "inputs": {"session_id": session_id}},
    )
    return {"success": True, "status": "cancelled", "session_id": session_id, "is_cancelled": session.is_cancelled}


# =============================================================================
# Cache Control Endpoints
# =============================================================================


@router.get("/cache/status")
async def get_cache_status() -> dict[str, Any]:
    return {"enabled": is_cache_enabled()}


@router.post("/cache/enable")
async def enable_cache() -> dict[str, Any]:
    success = enable_langchain_cache()
    return {
        "success": success,
        "enabled": is_cache_enabled(),
        "message": "LangChain 캐시가 활성화되었습니다." if success else "캐시 활성화 실패",
    }


@router.post("/cache/disable")
async def disable_cache() -> dict[str, Any]:
    success = disable_langchain_cache()
    return {
        "success": success,
        "enabled": is_cache_enabled(),
        "message": "LangChain 캐시가 비활성화되었습니다." if success else "캐시 비활성화 실패",
    }


@router.get("/sessions")
async def list_sessions(request: Request) -> list[dict[str, Any]]:
    """List this user's active ingestion sessions (others' are not shown)."""
    uid = request_uid(request)
    SmartLogger.log(
        "INFO",
        "List ingestion sessions: returning in-memory active sessions.",
        category="ingestion.api.sessions.request",
        params={**http_context(request), "active": active_session_count()},
    )
    return [
        {
            "id": s.id,
            "status": s.status.value,
            "progress": s.progress,
            "message": s.message,
            "isPaused": bool(getattr(s, "is_paused", False)),
            "isWorkflowRunning": bool(getattr(s, "is_workflow_running", False)),
        }
        for s in list_active_sessions()
        if session_visible_to(s, uid)
    ]


@router.get("/runs")
def ingestion_runs(request: Request) -> dict[str, Any]:
    """이 프로젝트에서 **지금 돌고 있는 적재**와 **중단된 적재**.

    화면이 프로젝트를 열 때마다 묻는다. 중단 판정은 박동이 한다(`runs.py`).

    **격리를 여기서 본다.** 적재 기록은 `public.*` 표라 소유자 자격으로 열리고
    **Postgres 가 안 막는다**(`runs.py` 머리말). 그래서 참여자 표가 있는 구성에서는
    참여자가 아닌 사람에게 빈 목록을 준다. 표가 **비어 있으면 그대로 통과**시킨다 —
    단일 PC 는 등급을 아예 쓰지 않으므로, 여기서 막으면 멀쩡한 화면이 조용해진다.
    """
    graph = request_graph(request) or design_database() or ""
    empty = {"graph": graph, "running": [], "interrupted": []}
    if not graph:
        return empty
    uid = request_uid(request)
    if uid:
        try:
            member_uids = [m.get("uid") for m in projects.members(graph)]
        except Exception:  # noqa: BLE001 — 참여자를 못 읽는 것은 거절의 근거가 아니다
            member_uids = []
        if member_uids and uid not in member_uids:
            return empty
    return {"graph": graph, **runs.state(graph)}


@router.post("/runs/{run_id}/ack")
async def ack_ingestion_run(request: Request, run_id: str) -> dict[str, Any]:
    """중단 경고를 사람이 닫는다.

    **읽기 등급은 닫을 수 없다** — 경고는 프로젝트의 상태이고, 보는 사람이 치우면
    소유자가 영영 못 본다. graph 를 함께 걸러 남의 프로젝트는 닫지 못한다.
    """
    require_write(request)
    graph = request_graph(request) or design_database() or ""
    closed = runs.acknowledge(run_id, request_uid(request), graph=graph or None)
    if not closed:
        raise HTTPException(status_code=404, detail="이미 닫혔거나 없는 적재 기록입니다")
    return {"acked": run_id}


@router.get("/replacement-preview")
async def replacement_preview(request: Request) -> dict[str, Any]:
    """다시 인제스천하면 무엇이 사라지는가.

    인제스천은 **교체**다 — 시작하자마자 이 프로젝트의 생성물을 통째로 지운다.
    지금까지는 그것을 묻지도 알리지도 않았다. 화면이 시작 전에 이걸 불러 사용자에게
    보여주고 확인을 받는다.

    `total` 이 0 이면 첫 인제스천이라 확인할 것이 없다.
    """
    from api.features.ingestion.replacement import preview

    data = preview()
    SmartLogger.log(
        "INFO", "인제스천 교체 미리보기",
        category="ingestion.replace.preview",
        params={**http_context(request), "graph": data.get("graph"),
                "total": data.get("total"), "sessions": data.get("sessions")},
    )
    return data


@router.delete("/clear-all")
async def clear_all_data(request: Request) -> dict[str, Any]:
    """
    Clear all nodes and relationships from Neo4j. Used before starting a fresh ingestion.
    """
    from api.features.ingestion.event_storming.neo4j_client import get_neo4j_client

    from api.features.ingestion.replacement import capture_before_replace

    client = get_neo4j_client()

    try:
        # 사용자가 명시로 부른 파괴 동작이지만, 되돌릴 자리는 남겨 둔다.
        capture_before_replace(reason="clear-all")
        SmartLogger.log(
            "WARNING",
            "Clear-all requested: deleting all nodes/relationships from Neo4j (destructive).",
            category="ingestion.api.clear_all.request",
            params=http_context(request),
        )
        with client.session() as session:
            # Preserve figma_binding feature 016 labels — see graph_maintenance.py
            # for the same guard. Disconnect goes through DELETE /api/figma-binding,
            # not this endpoint; without this filter, `삭제하고 계속` in the
            # ingestion modal silently disconnects the user's Figma document
            # binding mid-flow (broke FR-019b end-to-end testing).
            # `:FigmaComponent` (spec 024 scan catalog) is also preserved so the
            # user-triggered "컴포넌트 스캔" survives re-ingestion; the dedicated
            # `DELETE /api/figma-binding/components` clears it explicitly.
            count_query = """
            MATCH (n)
            WHERE NOT (n:FigmaBinding OR n:StoryboardPageMapping OR n:BindingHistoryEvent OR n:FigmaComponent)
            WITH labels(n)[0] as label, count(n) as count
            RETURN collect({label: label, count: count}) as counts
            """
            result = session.run(count_query)
            record = result.single()
            before_counts = {item["label"]: item["count"] for item in record["counts"]} if record else {}

            delete_query = """
            MATCH (n)
            WHERE NOT (n:FigmaBinding OR n:StoryboardPageMapping OR n:BindingHistoryEvent OR n:FigmaComponent)
            DETACH DELETE n
            """
            session.run(delete_query)
            SmartLogger.log(
                "INFO",
                "Clear-all completed: Neo4j graph wiped.",
                category="ingestion.api.clear_all.done",
                params={**http_context(request), "deleted": before_counts},
            )

            return {"success": True, "message": "모든 데이터가 삭제되었습니다", "deleted": before_counts}
    except Exception as e:
        SmartLogger.log(
            "ERROR",
            "Clear-all failed: Neo4j delete operation raised an exception.",
            category="ingestion.api.clear_all.error",
            params={**http_context(request), "error": {"type": type(e).__name__, "message": str(e)}},
        )
        return {"success": False, "message": f"삭제 실패: {str(e)}", "deleted": {}}


#: 분석 그래프의 노드에 붙는 **표시용 라벨** — 타입이 아니다. 라벨별 집계에서 걷어 내지
#: 않으면 전체 수와 같은 한 통이 섞여 나온다(2026-11-12 측정).
_MARKER_LABELS = frozenset({"ANALYZER_OWNED"})


@router.get("/stats")
async def get_data_stats(request: Request) -> dict[str, Any]:
    """Count what the analyzer put in the graph — the code-analysis mode's gate.

    This reads the **analyzer** graph, not the design one. Its only caller is the
    ingestion modal's code-analysis tab, which shows "분석 데이터가 없습니다" when the
    count is zero. It used to go through the event-storming client, whose database
    is the design graph, so it counted the wrong side: the analysis finished, the
    nodes were there, and the screen still said there was nothing. Every sibling
    that reads analyzer output (`module_retriever`, `rule_context`,
    `glossary_extractor`) already uses `analyzer_database`.

    Where the two are one database — the packaged compose gives both services the
    same one — this changes nothing.
    """
    from api.platform.neo4j import analyzer_database, analyzer_session

    try:
        SmartLogger.log(
            "INFO",
            "Ingestion stats requested: counting Neo4j nodes by label.",
            category="ingestion.api.stats.request",
            params=http_context(request),
        )
        sess = analyzer_session()
        if sess is None:
            # 분석 짝이 없는 프로젝트(문서만 올린 경우)는 정상 상태다 — 화면이 읽는
            # `hasData`·`total` 을 함께 돌려준다(없으면 undefined 로 읽힌다).
            SmartLogger.log(
                "INFO",
                "Ingestion stats: no analyzer graph configured.",
                category="ingestion.api.stats.no_analyzer",
                params=http_context(request),
            )
            return {"success": True, "total": 0, "counts": {}, "hasData": False, "analyzerGraph": None}
        with sess as session:
            # ⚠ `labels(n)[0]` 로는 **한 통**만 나온다. 분석기가 넣은 노드는 이 엔진에서
            # 라벨이 **정확히 둘**이고(2026-11-12 실측: size(labels(n))=2 인 노드 전부)
            # 그 첫 칸이 표시용 marker `ANALYZER_OWNED` 다. 그래서 예전 질의는
            # `{"ANALYZER_OWNED": N}` 을 돌려주었고 화면의 타입별 카드가 비었다.
            # UNWIND 로 펼쳐 세고(실제 그래프에 돌려 되는 것을 확인했다) marker 는
            # 파이썬에서 걷는다. total 은 노드 수를 따로 센다 — 라벨 수에 기대지 않으려고.
            # ⓘ 설계 그래프를 세는 질의(clear-all 의 before_counts)는 라벨이 하나라
            #   `labels(n)[0]` 이 맞다 — 그쪽은 그대로 둔다.
            total = session.run("MATCH (n) RETURN count(n) AS total").single()["total"]
            record = session.run(
                """
                MATCH (n)
                UNWIND labels(n) AS label
                WITH label, count(*) AS count
                RETURN collect({label: label, count: count}) AS counts
                """
            ).single()
            raw = {item["label"]: item["count"] for item in record["counts"]} if record else {}
            counts = {k: v for k, v in raw.items() if k not in _MARKER_LABELS}
            SmartLogger.log(
                "INFO",
                "Ingestion stats returned.",
                category="ingestion.api.stats.done",
                params={
                    **http_context(request),
                    "total": total,
                    "counts": counts,
                    "analyzerGraph": analyzer_database(),
                },
            )

            return {
                "total": total,
                "counts": counts,
                "hasData": total > 0,
                "analyzerGraph": analyzer_database(),
            }
    except Exception as e:
        SmartLogger.log(
            "ERROR",
            "Ingestion stats failed: Neo4j count query raised an exception.",
            category="ingestion.api.stats.error",
            params={**http_context(request), "error": {"type": type(e).__name__, "message": str(e)}},
        )
        return {"total": 0, "counts": {}, "hasData": False, "error": str(e)}


