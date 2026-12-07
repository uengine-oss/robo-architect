"""
Ingestion Sessions (in-memory)

Business capability: track an ingestion run across upload -> streaming workflow execution.
"""

from __future__ import annotations
import logging

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Optional

from api.features.ingestion.ingestion_contracts import CreatedObject, IngestionPhase, ProgressEvent


@dataclass
class IngestionSession:
    """Tracks state of an ingestion session."""

    id: str
    project_graph: Optional[str] = None
    status: IngestionPhase = IngestionPhase.UPLOAD
    progress: int = 0
    message: str = ""
    events: list[dict] = field(default_factory=list)
    created_objects: list[CreatedObject] = field(default_factory=list)
    error: Optional[str] = None
    content: str = ""
    is_paused: bool = False
    is_cancelled: bool = False
    is_workflow_running: bool = False
    event_queues: list[asyncio.Queue] = field(default_factory=list)  # per-subscriber queues
    workflow_task: Optional[asyncio.Task] = None
    # Display language for UI labels: "ko" (한글) or "en" (English). Used to generate displayName on nodes/properties.
    display_language: str = "ko"
    # Source type: "rfp" | "figma" | "hybrid"
    source_type: str = "rfp"
    # When source_type == "hybrid": id of the upstream hybrid ingestion session
    # whose BPM (BpmTask + Rule + REALIZED_BY) is the source of UserStories.
    hybrid_source_session_id: Optional[str] = None
    # UI generation mode (one of):
    #   "html"                    legacy HTML wireframe template path
    #   "figma"                   skip HTML; generate sceneGraph via the backend
    #                             JSX-based open-pencil agent (spec 020 path)
    #   "figma-with-components"   spec 024 — same as "figma" but seeds the LLM
    #                             prompt with the bound Figma file's scanned
    #                             component catalog so the resulting sceneGraph
    #                             references existing design-system components
    ui_generation_mode: str = "html"

    # ─── Spec 017: Token counter ─────────────────────────────────────────
    # Cumulative across the run; updated by IngestionTokenCallback on every
    # successful LLM call. Reset implicitly because sessions are recreated
    # per upload.
    tokens_total: int = 0
    # Per-phase aggregation; key = `IngestionPhase` value (e.g. "extracting_events").
    tokens_by_phase: dict[str, int] = field(default_factory=dict)
    # Sticky once True — flips when at least one call was tokenized via the
    # heuristic / fallback path (D2). Drives the `~` prefix in the UI chip.
    tokens_approximate: bool = False
    # Most recent LLM call's contribution. Used for the "this call cost N"
    # diff-display in SSE; overwritten per call.
    tokens_last_call: Optional[int] = None
    # Sequence number of the most recent emitted-progress event that carried
    # `tokens_by_phase`; lets the workflow runner emit a sparse `byPhase`
    # diff (only include phases that changed since the last emit).
    _tokens_by_phase_emit_snapshot: dict[str, int] = field(default_factory=dict)

    # ─── Spec 017: Granular suspend ──────────────────────────────────────
    # User-visible suspend state machine: "running" | "suspending" | "suspended".
    # Distinct from `is_cancelled` (the trigger flag) so the UI doesn't have
    # to combine multiple booleans. Transitions:
    #   running ──user clicks 취소──▶ suspending ──gate fires──▶ suspended
    suspend_state: str = "running"
    # The phase currently executing — set by the workflow runner at each
    # phase boundary; consumed by the suspend gate's log emit and by the
    # token callback's per-phase aggregation.
    current_phase: str = ""
    # Wall-clock time of the most recent SSE progress event emit. Used by
    # IngestionTokenCallback to decide whether to schedule a synthetic
    # micro-emit (SC-003: ≤ 2 s update visibility).
    last_progress_emit_at: float = 0.0


# Active sessions (feature-local, in-memory)
_sessions: dict[str, IngestionSession] = {}


def get_session(session_id: str) -> Optional[IngestionSession]:
    session = _sessions.get(session_id)
    from api.features.ingestion.server_scope import execution_scope
    scope = execution_scope.get()
    if scope and session and session.project_graph != scope.graph:
        return None
    return session


def create_session(session_id: str | None = None) -> IngestionSession:
    """Create (or re-create) an ingestion session.

    `session_id` lets a caller pin a known id instead of a fresh random one.
    The hybrid → Event Storming promotion passes its upstream hybrid session
    id so the whole pipeline (BPM + ES) carries one unified `session_id` —
    no split between a Hybrid id and a separate ingestion id.
    """
    sid = session_id or str(uuid.uuid4())[:8]
    session = IngestionSession(id=sid)
    from api.features.ingestion.server_scope import execution_scope
    scope = execution_scope.get()
    if scope:
        old = _sessions.get(sid)
        if old and old.project_graph != scope.graph:
            raise ValueError('다른 프로젝트의 세션을 덮어쓸 수 없습니다.')
        session.project_graph = scope.graph
    _sessions[sid] = session
    return session


def add_event(session: IngestionSession, event: ProgressEvent) -> None:
    """Add event to session, update status, and broadcast to subscribers."""
    event_dict = event.model_dump()
    session.events.append(event_dict)
    session.status = event.phase
    session.progress = event.progress
    session.message = event.message

    # Broadcast to all subscriber queues (best-effort)
    for q in list(session.event_queues):
        try:
            q.put_nowait(event_dict)
        except Exception:
            logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)


async def wait_if_paused(session: IngestionSession, ctx=None, current_phase: str | None = None) -> bool:
    """
    If the ingestion session is paused, wait until it is resumed.
    After resuming, synchronize context from Neo4j if provided.

    Args:
        session: The ingestion session to check
        ctx: Optional IngestionWorkflowContext to sync after resume
        current_phase: Optional phase name to limit sync scope

    Returns True if we actually waited (was paused), False otherwise.
    """
    if not getattr(session, "is_paused", False):
        return False

    # Reduced sleep interval for faster response (0.1s instead of 0.25s)
    while getattr(session, "is_paused", False):
        await asyncio.sleep(0.1)

    # After resume, sync context from Neo4j if provided
    if ctx is not None and hasattr(ctx, "sync_from_neo4j"):
        ctx.sync_from_neo4j(up_to_phase=current_phase)

    return True


def check_pause(session: IngestionSession) -> bool:
    """
    Quick synchronous check if session is paused.
    Use this before/after long-running operations for faster pause response.
    
    Returns True if paused, False otherwise.
    """
    return getattr(session, "is_paused", False)


def subscribe(session: IngestionSession) -> asyncio.Queue:
    """Register an SSE subscriber queue for this session."""
    q: asyncio.Queue = asyncio.Queue()
    session.event_queues.append(q)
    return q


def unsubscribe(session: IngestionSession, q: asyncio.Queue) -> None:
    """Unregister an SSE subscriber queue from this session."""
    try:
        session.event_queues.remove(q)
    except ValueError:
        pass


def delete_session(session_id: str) -> None:
    _sessions.pop(session_id, None)


def list_active_sessions() -> list[IngestionSession]:
    return list(_sessions.values())


def active_session_count() -> int:
    return len(_sessions)


