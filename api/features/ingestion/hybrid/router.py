"""Hybrid ingestion API router (dev-only toggle).

Endpoints:
- POST /api/ingest/hybrid/upload      — one or more docs (`file` and/or repeated `files`) + optional `text`
- GET  /api/ingest/hybrid/stream/{id} — SSE progress

Reuses ingestion_sessions infrastructure so the existing floating progress panel
on the frontend works without modification.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse
from starlette.requests import Request

from api.features.projects.access import request_uid, require_write
from api.features.ingestion import runs
from api.platform.neo4j import design_database
from api.features.ingestion.hybrid.document_to_bpm.config import (
    a2a_pdf_tmp_dir,
    hybrid_public_base_url,
)
from api.features.ingestion.hybrid.event_storming_bridge.promote_to_es import (
    clear_promoted_nodes,
)
from api.features.ingestion.hybrid.analysis_binding import (
    AnalysisBindingError,
    assert_session_analysis_binding,
)
from api.features.ingestion.hybrid.hybrid_workflow_runner import run_hybrid_workflow
from api.features.ingestion.hybrid.pipeline_verification import verify_pipeline_status
from api.features.ingestion.hybrid.ontology.neo4j_ops import (
    accept_review_mapping,
    assign_rule_to_task,
    clear_all_hybrid_workspace,
    debug_session_snapshot,
    fetch_processes_for_session,
    fetch_rules,
    fetch_session_snapshot,
    list_session_ids,
    move_rule_between_tasks,
    reject_review_mapping,
    unassign_rule_from_task,
    update_rule_es_role_manual,
)
from api.features.ingestion.ingestion_contracts import IngestionPhase, ProgressEvent
from api.features.ingestion.ingestion_sessions import (
    add_event,
    create_session,
    delete_session,
    get_owned_session,
    get_session,
    subscribe,
    unsubscribe,
)
from api.features.ingestion.requirements_document_text import extract_text_from_pdf
from api.features.ingestion.replacement import capture_before_replace, require_replace_ack
from api.platform.observability.smart_logger import SmartLogger

router = APIRouter(prefix="/api/ingest/hybrid", tags=["ingestion-hybrid"])


@router.post("/upload")
async def upload_hybrid(
    request: Request,
    file: Optional[UploadFile] = File(
        None,
        description="단일 업로드 (기존 호환). `files`와 함께내면 모두 합쳐 처리합니다.",
    ),
    files: Optional[list[UploadFile]] = File(
        None,
        description="같은 필드명 `files`로 여러 파일을 보낼 수 있습니다 (multipart).",
    ),
    text: Optional[str] = Form(None),
    analyzer_graph_ref: Optional[str] = Form(None),
    display_language: Optional[str] = Form("ko"),
    replace_ack: bool = Query(default=False, alias="replaceAck"),
) -> dict[str, Any]:
    """여러 문서의 본문은 합치고, PDF가 여러 개면 파일마다 저장한 뒤 Phase1에서 A2A를 PDF별로 호출합니다.

    **쓰기 권한을 여기서 먼저 본다.** 안 보면 읽기 등급 사용자도 200 과 세션을
    받고, 워크플로가 돌며 임베딩까지 부른 뒤 첫 쓰기에서 DB 가 막는다 —
    데이터는 안전하지만 **돈과 시간을 쓰고 화면에는 아무 말도 안 간다**
    (2026-10-02 실측: SSE 0바이트). 거절은 싸고 침묵은 비싸다.

    **교체 확인도 여기서 본다** (10/7) — 화면은 이미 묻지만 이 엔드포인트를 직접
    부르면 그 문을 지나지 않고 지우기부터 시작한다.
    """
    require_write(request)
    require_replace_ack(replace_ack)

    def _gather_uploads() -> list[UploadFile]:
        out: list[UploadFile] = []
        if file is not None and (file.filename or "").strip():
            out.append(file)
        if files:
            for uf in files:
                if uf is not None and (uf.filename or "").strip():
                    out.append(uf)
        return out

    uploads = _gather_uploads()
    if not uploads and not (text or "").strip():
        raise HTTPException(
            status_code=400,
            detail="Provide `file`, one or more `files`, and/or `text`.",
        )

    content_parts: list[str] = []
    pdf_raws: list[bytes] = []
    pdf_names: list[str] = []

    for uf in uploads:
        raw = await uf.read()
        name = Path(uf.filename or "document").name
        if name.lower().endswith(".pdf"):
            content_parts.append(f"=== {name} ===\n{extract_text_from_pdf(raw)}")
            pdf_raws.append(raw)
            pdf_names.append(name)
        else:
            try:
                decoded = raw.decode("utf-8")
            except UnicodeDecodeError:
                decoded = raw.decode("latin-1")
            content_parts.append(f"=== {name} ===\n{decoded}")

    if (text or "").strip():
        content_parts.append(f"=== form text ===\n{(text or '').strip()}")

    content = "\n\n".join(p for p in content_parts if p.strip())
    if not content.strip():
        raise HTTPException(status_code=400, detail="Document content is empty")

    pdf_path: Optional[str] = None
    pdf_url: Optional[str] = None
    source_pdf_name: Optional[str] = None
    pdf_artifacts: list[dict[str, str]] = []

    if pdf_raws:
        shared_dir = a2a_pdf_tmp_dir()
        os.makedirs(shared_dir, exist_ok=True)
        for raw, name in zip(pdf_raws, pdf_names):
            stored_name = f"{uuid.uuid4().hex}_{name}"
            full_path = str(Path(shared_dir) / stored_name)
            with open(full_path, "wb") as fp:
                fp.write(raw)
            url = f"{hybrid_public_base_url()}/api/ingest/hybrid/pdf/{stored_name}"
            pdf_artifacts.append(
                {
                    "pdf_path": full_path,
                    "pdf_url": url,
                    "source_pdf_name": name,
                }
            )
        pdf_path = pdf_artifacts[0]["pdf_path"]
        pdf_url = pdf_artifacts[0]["pdf_url"]
        source_pdf_name = pdf_artifacts[0]["source_pdf_name"]
        try:
            with open(pdf_path + ".txt", "w", encoding="utf-8") as fp:
                fp.write(content)
        except OSError:
            pass

    session = create_session()
    session.content = content
    # 누가 돌리는 작업인가. 강제 종료되면 **이 값만이** 경고에 이름을 붙인다(`runs.py`).
    setattr(session, "uid", request_uid(request))
    session.source_type = "hybrid"
    session.display_language = (display_language or "ko").strip().lower() or "ko"
    setattr(session, "analyzer_graph_ref", analyzer_graph_ref)
    setattr(session, "pdf_path", pdf_path)
    setattr(session, "pdf_url", pdf_url)
    setattr(session, "source_pdf_name", source_pdf_name)
    setattr(session, "hybrid_pdf_artifacts", pdf_artifacts if pdf_artifacts else None)
    setattr(session, "hybrid_upload_pdf_count", len(pdf_raws))
    setattr(session, "hybrid_upload_file_count", len(uploads))

    SmartLogger.log(
        "INFO",
        "Hybrid ingestion session created",
        category="ingestion.hybrid.upload",
        params={
            "session_id": session.id,
            "chars": len(content),
            "analyzer_graph_ref": analyzer_graph_ref,
            "upload_count": len(uploads),
            "pdf_count": len(pdf_raws),
            "a2a_pdf_passes": len(pdf_artifacts),
        },
    )

    return {
        "session_id": session.id,
        "content_length": len(content),
        "source_type": "hybrid",
        "preview": content[:500] + ("..." if len(content) > 500 else ""),
        "upload_count": len(uploads),
        "pdf_count": len(pdf_raws),
        "a2a_pdf_passes": len(pdf_artifacts),
    }


@router.get("/stream/{session_id}")
async def stream_hybrid(session_id: str, request: Request, reconnect: bool = False):
    session = get_owned_session(session_id, request_uid(request))
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    queue = subscribe(session)

    if not getattr(session, "is_workflow_running", False):
        session.is_workflow_running = True
        analyzer_graph_ref = getattr(session, "analyzer_graph_ref", None)
        pdf_path = getattr(session, "pdf_path", None)
        pdf_url = getattr(session, "pdf_url", None)
        source_pdf_name = getattr(session, "source_pdf_name", None)
        pdf_artifacts = getattr(session, "hybrid_pdf_artifacts", None)
        uid = getattr(session, "uid", None)

        async def _run():
            try:
                async for event in run_hybrid_workflow(
                    session.id, session.content, analyzer_graph_ref,
                    pdf_path=pdf_path, pdf_url=pdf_url,
                    source_pdf_name=source_pdf_name,
                    pdf_artifacts=pdf_artifacts,
                    uid=uid,
                ):
                    if getattr(session, "is_cancelled", False):
                        add_event(session, ProgressEvent(
                            phase=IngestionPhase.ERROR, message="❌ 생성이 중단되었습니다",
                            progress=session.progress or 0, data={"cancelled": True},
                        ))
                        return
                    add_event(session, event)
            except Exception as e:
                add_event(session, ProgressEvent(
                    phase=IngestionPhase.ERROR, message=f"❌ 오류: {e}",
                    progress=session.progress or 0, data={"error": str(e)},
                ))
            finally:
                session.is_workflow_running = False

        session.workflow_task = asyncio.create_task(_run())

    async def event_generator():
        try:
            if reconnect and session.events:
                for stored in session.events:
                    yield {"event": "progress", "data": ProgressEvent(**stored).model_dump_json()}
            if session.status in (IngestionPhase.COMPLETE, IngestionPhase.ERROR):
                return
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                yield {"event": "progress", "data": ProgressEvent(**item).model_dump_json()}
                if item.get("phase") in (IngestionPhase.COMPLETE.value, IngestionPhase.ERROR.value):
                    break
        finally:
            unsubscribe(session, queue)
            if session.status in (IngestionPhase.COMPLETE, IngestionPhase.ERROR) and not session.event_queues:
                delete_session(session_id)

    return EventSourceResponse(event_generator())


@router.get("/pdf/{filename}")
async def serve_hybrid_pdf(filename: str):
    """Serve an uploaded PDF so the external A2A service can fetch it via httpx."""
    safe = Path(filename).name  # strip any path components
    full = Path(a2a_pdf_tmp_dir()) / safe
    if not full.is_file():
        raise HTTPException(status_code=404, detail="PDF not found")
    return FileResponse(str(full), media_type="application/pdf", filename=safe)


@router.get("/sessions")
async def list_hybrid_sessions() -> dict[str, Any]:
    """이 프로젝트 graph 가 들고 있는 BPM 세션.

    **화면이 프로젝트를 바꿔도 세션을 못 따라온다.** 세션 아이디가 브라우저
    `localStorage` 에 키 하나로만 있어서, 다른 프로젝트를 고르면 이전 세션이
    그대로 남고 새 기기·새 창에서는 아예 없다. 그러면 BPM 이 graph 에 멀쩡히
    있는데 Process 탭이 비어 보인다.

    진실은 graph 에 있다 — `BpmSession` 노드가 프로젝트마다 남는다.

    **반쯤 쓰인 세션에 표를 붙인다.** `BpmSession` 에는 완료 표시가 없어서, 적재가
    중간에 죽어 생긴 판이 완주한 판과 **건수만 다른 똑같은 줄**로 보인다. 중단된
    적재가 쓰던 세션 아이디는 적재 기록이 들고 있다(`ingestion/runs.py`) —
    그것을 `interrupted` 로 실어 보낸다. **지우지는 않는다**: 반쯤이라도 그게 그
    프로젝트에 남은 전부일 수 있고, 지우는 판단은 사람의 것이다.
    """
    half = runs.interrupted_session_ids(design_database())
    rows = list_session_ids()
    for row in rows:
        if row.get("session_id") in half:
            row["interrupted"] = True
    return {"sessions": rows}


@router.get("/session/{session_id}/snapshot")
async def get_session_snapshot(session_id: str) -> dict[str, Any]:
    """Full rehydration payload for a hybrid session — actors + enriched tasks +
    rules + glossary + review queue + bpmn_xml. Source of truth is Neo4j; the
    frontend uses this on cold load instead of relying on localStorage."""
    return fetch_session_snapshot(session_id)


@router.get("/session/{session_id}/pipeline-status")
async def get_pipeline_status(session_id: str) -> dict[str, Any]:
    """End-to-end readiness for BPM -> Rule mapping -> ES -> PRD generation."""
    return verify_pipeline_status(session_id)


def _sse_runner(
    work: "Callable[[Sink], Awaitable[Any]]",
) -> tuple[asyncio.Queue, asyncio.Task]:
    """Wire an SSE event_queue to an async work function that takes a sink.

    Drains until `__done__` is enqueued. Used by both single-task and
    process-batch SSE endpoints so the streaming/heartbeat plumbing stays
    in one place.
    """
    event_queue: asyncio.Queue = asyncio.Queue()

    async def sink(ev: dict) -> None:
        await event_queue.put(ev)

    async def runner_task():
        try:
            await work(sink)
        except Exception as e:
            await event_queue.put({"type": "AgentError", "error": str(e)})
        finally:
            await event_queue.put({"type": "__done__"})

    task = asyncio.create_task(runner_task())
    return event_queue, task


def _sse_response(event_queue: asyncio.Queue, request: Request) -> EventSourceResponse:
    """Stream `event_queue` until `__done__` arrives or the client disconnects."""
    async def event_gen():
        while True:
            if await request.is_disconnected():
                break
            try:
                ev = await asyncio.wait_for(event_queue.get(), timeout=30.0)
            except asyncio.TimeoutError:
                yield {"event": "ping", "data": "{}"}
                continue
            if ev.get("type") == "__done__":
                break
            import json as _json
            yield {"event": "agent", "data": _json.dumps(ev, ensure_ascii=False)}

    return EventSourceResponse(event_gen())


@router.get("/task/{session_id}/{task_id}/retrieve")
async def task_agent_retrieval(
    session_id: str, task_id: str, request: Request,
    force: bool = False,
):
    """SSE — explore (or replay) a single task's agentic retrieval.

    `force=false` (default): if REALIZED_BY mappings already exist for this
    task they are returned via an `AgentCacheHit` event without an LLM call.
    `force=true` (passed by Inspector's 🔄 button): re-run the agent and
    replace existing mappings.

    After mappings are saved, post-explore arbitration runs to resolve any
    new conflicts with already-accepted rules in other (process, task) pairs.
    Cheap when there's nothing to arbitrate.
    """
    from api.features.ingestion.hybrid.explore_service import (
        explore_task as _explore_task,
        post_explore_arbitration as _post_arb,
    )

    async def work(sink):
        result = await _explore_task(session_id, task_id, force=force, sink=sink)
        # Don't run arbitration on a pure cache hit — nothing changed.
        if not result.get("cached"):
            await _post_arb(session_id, sink=sink)

    queue, _ = _sse_runner(work)
    return _sse_response(queue, request)


@router.get("/process/{session_id}/{process_id}/explore")
async def process_explore(
    session_id: str, process_id: str, request: Request,
    force: bool = False,
):
    """SSE — explore every task in a process (parallel, bounded concurrency).

    `force=false`: tasks that already have REALIZED_BY mappings are skipped
    via cache hits.
    `force=true`: every task is re-explored and existing mappings replaced.

    Per-task SSE events use the same names as `/task/.../retrieve` so the
    frontend store handles them with the same code path.
    """
    from api.features.ingestion.hybrid.explore_service import (
        explore_process as _explore_process,
        post_explore_arbitration as _post_arb,
    )

    async def work(sink):
        result = await _explore_process(session_id, process_id, force=force, sink=sink)
        if result.get("explored", 0) > 0:
            # Only run arbitration when something actually changed.
            await _post_arb(session_id, sink=sink)

    queue, _ = _sse_runner(work)
    return _sse_response(queue, request)


@router.get("/debug/{session_id}")
async def debug_hybrid(session_id: str) -> dict[str, Any]:
    """Diagnostic: counts + small samples of every hybrid node label + key relationships."""
    return debug_session_snapshot(session_id)


@router.post("/review/{session_id}/{task_id}/{rule_id}/accept")
async def accept_review(session_id: str, task_id: str, rule_id: str) -> dict[str, Any]:
    """Promote a review-queue mapping into an auto REALIZED_BY edge."""
    res = accept_review_mapping(session_id, task_id, rule_id)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "not found"))
    return res


@router.post("/review/{session_id}/{task_id}/{rule_id}/reject")
async def reject_review(session_id: str, task_id: str, rule_id: str) -> dict[str, Any]:
    """Drop a review-queue mapping so it stays unmapped."""
    return reject_review_mapping(session_id, task_id, rule_id)


# ---------------------------------------------------------------------------
# BL (Rule) manual control — user moves BL between tasks or changes promotion target.
# See PRD §8.2.4.
# ---------------------------------------------------------------------------

@router.post("/rule/{session_id}/{rule_id}/unassign/{task_id}")
async def unassign_rule(session_id: str, rule_id: str, task_id: str) -> dict[str, Any]:
    """Detach a Rule from a Task (remove REALIZED_BY + ActivityMapping)."""
    return unassign_rule_from_task(session_id, rule_id, task_id)


@router.post("/rule/{session_id}/{rule_id}/assign/{task_id}")
async def assign_rule(session_id: str, rule_id: str, task_id: str) -> dict[str, Any]:
    """Manually attach a Rule to a Task (method='manual', reviewed=true)."""
    res = assign_rule_to_task(session_id, rule_id, task_id)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "not found"))
    return res


@router.post("/rule/{session_id}/{rule_id}/move/{from_task_id}/{to_task_id}")
async def move_rule(
    session_id: str, rule_id: str, from_task_id: str, to_task_id: str,
) -> dict[str, Any]:
    """Move a Rule from one Task to another in a single request."""
    res = move_rule_between_tasks(session_id, rule_id, from_task_id, to_task_id)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "move failed"))
    return res


@router.patch("/rule/{session_id}/{rule_id}/es-role")
async def set_rule_es_role(session_id: str, rule_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Override a Rule's es_role (DDD/ES promotion target). Body: {"es_role": "invariant"|...}."""
    role = (payload or {}).get("es_role") or (payload or {}).get("role")
    if not role:
        raise HTTPException(status_code=400, detail="body must include es_role")
    res = update_rule_es_role_manual(session_id, rule_id, role)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "update failed"))
    return res


@router.delete("/reset")
async def reset_hybrid_workspace() -> dict[str, Any]:
    """Wipe every hybrid-owned node (all sessions), preserving analyzer + legacy event_storming.
    Use this before starting a fresh hybrid run when analyzer DB shares the default Neo4j DB.
    Also wipes hybrid-tagged Phase 5 promotion nodes (UserStory/Event/BC/... with session_id).
    """
    deleted = clear_all_hybrid_workspace()
    # Phase 5 promoted nodes use the same labels as legacy ES but are tagged with session_id.
    # We only wipe nodes that carry a session_id (legacy ingestion ones lack it → preserved).
    # ALL_CLEARED_LABELS includes Feature/Invariant so re-ingestion leaves nothing behind.
    from api.features.ingestion.hybrid.event_storming_bridge.promote_to_es import (
        ALL_CLEARED_LABELS,
    )
    from api.platform.neo4j import get_session as _gs
    promoted_deleted: dict[str, int] = {}
    with _gs() as s:
        for label in ALL_CLEARED_LABELS:
            r = s.run(
                f"MATCH (n:{label}) WHERE n.session_id IS NOT NULL RETURN count(n) AS c"
            ).single()
            if r and r["c"]:
                promoted_deleted[label] = int(r["c"])
                s.run(f"MATCH (n:{label}) WHERE n.session_id IS NOT NULL DETACH DELETE n")
    return {"success": True, "deleted": deleted, "promoted_deleted": promoted_deleted}


# ---------------------------------------------------------------------------
# Phase 5 — Event Storming promotion (manual trigger)
# ---------------------------------------------------------------------------


_VALID_UI_MODES = ("html", "figma", "figma-with-components")


class PromoteToEsRequest(BaseModel):
    """Settings collected by the frontend PromoteToEsModal at promote time.

    These are user choices that downstream ES phases consume:
      - `display_language`: language for UserStory / Event / Command labels
      - `ui_generation_mode`: drives the UI Wireframe phase's branch
        ("html" / "figma" / "figma-with-components")

    Defaults exist so curl / older clients still work, but in practice the UI
    always sends both.
    """

    display_language: str = "ko"
    ui_generation_mode: str = "figma"


@router.post("/{session_id}/promote-to-es")
async def promote_start(
    session_id: str,
    request: Request,
    body: PromoteToEsRequest | None = None,
) -> dict[str, Any]:
    """Start Phase 5 Event Storming promotion for a finished BPM session.

    Reuses the standard ingestion infrastructure:
      1. Create an IngestionSession with source_type="hybrid" + hybrid_source_session_id
      2. Frontend subscribes to GET /api/ingest/stream/{ingestion_session_id} (existing route)
      3. The standard ingestion workflow runs, but `user_stories` phase now branches into
         hybrid mode (build_grouped_unit_contexts_from_bpm + extract_user_stories_from_bpm_group)
         and downstream phases (Event/BC/Aggregate/Command/ReadModel/Policy/...) reuse the
         existing event_storming code unchanged.
      4. After the workflow finishes, hybrid_post_workflow_hook attaches BpmTask→US/Event/Cmd
         PROMOTED_TO bridges + cross-BC Policy auto-detection.

    `display_language` and `ui_generation_mode` come from the frontend
    PromoteToEsModal — the BPM-creation modal cannot capture them because they
    only matter at the ES stage (BPM analysis is language-neutral and has no
    UI phase).
    """
    # 이 아이디로 적재 세션을 다시 만든다 — 남이 돌리고 있는 세션이면 아무것도 하지
    # 않는다(지우기 · 덮어쓰기 전에 본다).
    uid = request_uid(request)
    if get_session(session_id) is not None and get_owned_session(session_id, uid) is None:
        raise HTTPException(status_code=404, detail="Session not found")

    # **기존 ES를 지우기 전에** BPM이 현재 프로젝트의 현재 분석과 같은지 본다.
    # 불일치인데 먼저 clear하면 재생성도 못 하고 앞판만 잃는다.
    try:
        assert_session_analysis_binding(session_id)
    except AnalysisBindingError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": exc.detail},
        ) from exc

    snap = fetch_session_snapshot(session_id)
    if not snap.get("tasks"):
        raise HTTPException(
            status_code=400,
            detail="BPM 가 아직 없습니다. Phase 1~4 (BPM 생성) 를 먼저 완료하세요.",
        )

    # 재승격 idempotency: 이 세션의 기존 ES 산출물을 먼저 비운다. 안 하면 같은 세션을 다시
    # 승격할 때 Command/Event/ReadModel/UI 등이 전부 중복 생성된다(BpmTask 척추는 미포함).
    #
    # **지우기 전에 보관한다.** 이 경로는 "먼저 지우고 다시 만든다"인데, 다시 만드는
    # 단계가 실패하면 앞판이 그냥 사라진다. 실제로 그렇게 robo 의 설계 243개가
    # 날아갔고, 그때 보관이 없어 되돌릴 방법이 없었다.
    capture_before_replace(reason="promote-to-es")
    cleared = clear_promoted_nodes(session_id)
    if cleared:
        SmartLogger.log(
            "INFO", "Re-promotion: cleared previous ES output before promoting",
            category="ingestion.hybrid.es.promote.clear",
            params={"session_id": session_id, "cleared": cleared},
        )

    body = body or PromoteToEsRequest()
    resolved_lang = (body.display_language or "ko").strip().lower()
    if resolved_lang not in ("ko", "en"):
        resolved_lang = "ko"
    resolved_ui_mode = (body.ui_generation_mode or "figma").strip().lower()
    if resolved_ui_mode not in _VALID_UI_MODES:
        resolved_ui_mode = "figma"

    # Reuse the hybrid session id as the ingestion session id so the whole
    # pipeline (BPM + Event Storming) carries one unified `session_id` — no
    # split between a BpmSession id and a separate ingestion id.
    ingestion_session = create_session(session_id)
    ingestion_session.uid = uid
    ingestion_session.source_type = "hybrid"
    ingestion_session.hybrid_source_session_id = session_id
    ingestion_session.content = ""  # downstream phases don't use ctx.content in hybrid mode
    ingestion_session.display_language = resolved_lang
    ingestion_session.ui_generation_mode = resolved_ui_mode
    SmartLogger.log(
        "INFO", "Hybrid → Event Storming promotion session created",
        category="ingestion.hybrid.es.promote",
        params={
            "ingestion_session_id": ingestion_session.id,
            "hybrid_source_session_id": session_id,
            "display_language": resolved_lang,
            "ui_generation_mode": resolved_ui_mode,
        },
    )
    return {
        # The frontend should subscribe to /api/ingest/stream/{ingestion_session_id}
        "ingestion_session_id": ingestion_session.id,
        "hybrid_source_session_id": session_id,
        "display_language": resolved_lang,
        "ui_generation_mode": resolved_ui_mode,
    }


@router.delete("/{session_id}/promote-to-es")
async def reset_promotion(session_id: str) -> dict[str, Any]:
    """Wipe Phase 5 promotion artifacts (UserStory/Event/BC/... with this session_id).

    화면의 `ES 승격` 은 **이걸 먼저 부르고** 승격을 시작한다. 그래서 승격이 실패하면
    앞판만 사라진다 — 지우기 전에 보관한다.
    """
    capture_before_replace(reason="promote-reset")
    deleted = clear_promoted_nodes(session_id)
    return {"success": True, "deleted": deleted}
