"""
FastAPI Backend for Event Storming Navigator

Provides REST APIs for:
- BC (Bounded Context) listing and tree structure
- Subgraph queries for canvas rendering
- Document ingestion with real-time progress streaming
"""

from __future__ import annotations

from dotenv import load_dotenv
load_dotenv()

import os
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware

from api.platform.observability.request_logging import (
    RequestTimer,
    http_context,
    new_request_id,
    set_request_id,
)
from api.platform.observability.smart_logger import SmartLogger
from api.platform.middleware.language_middleware import language_middleware
from api.platform.neo4j import init_neo4j_driver, close_neo4j_driver

# Neo4j 드라이버의 경고 로그 필터링
# "Received notification from DBMS server" 메시지를 필터링
class Neo4jNotificationFilter(logging.Filter):
    """Neo4j DBMS notification 경고를 필터링하는 필터"""
    def filter(self, record):
        # "Received notification from DBMS server" 메시지 필터링
        if "Received notification from DBMS server" in record.getMessage():
            return False
        return True

# Neo4j 로거에 필터 적용
neo4j_logger = logging.getLogger("neo4j")
neo4j_logger.addFilter(Neo4jNotificationFilter())
# Neo4j 로거의 레벨을 ERROR로 설정하여 WARNING 메시지 차단
neo4j_logger.setLevel(logging.ERROR)

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage Neo4j connection lifecycle + Robo-Spec MCP session manager."""
    SmartLogger.log(
        "INFO",
        "Starting API (lifespan init)",
        category="api.lifespan",
        params={
            "logger_impl": getattr(SmartLogger, "impl_source", "unknown"),
        },
    )
    init_neo4j_driver(log=True)

    # 인증 상태를 기동 때 한 번 남긴다. 우회로가 열린 채로 배포되는 것이 이
    # 기능의 유일한 실패 방식이라, 로그를 훑기만 해도 보이게 한다.
    try:
        from api.features.auth.dev_login import dev_login_enabled
        from api.features.auth.tokens import jwt_secret_configured
        from api.platform.identity.auth_guard import auth_enforced as _enforced
        if dev_login_enabled():
            SmartLogger.log(
                "WARN",
                "개발용 우회 로그인이 켜져 있다 (AUTH_DEV_LOGIN_ENABLED). "
                "사내 배포본에서는 반드시 꺼야 한다.",
                category="auth.dev_login.enabled_at_startup",
            )
        if _enforced() and not jwt_secret_configured():
            SmartLogger.log(
                "WARN",
                "인증을 강제하는데 AUTH_JWT_SECRET 이 없다. 재시작마다 세션이 끊긴다.",
                category="auth.jwt.secret_missing",
            )
        SmartLogger.log(
            "INFO", "인증 설정 확인.",
            category="auth.startup",
            params={"enforce": _enforced(), "dev_login": dev_login_enabled()},
        )
    except Exception as e:  # noqa: BLE001 — 진단이므로 기동을 막지 않는다
        SmartLogger.log(
            "WARN", f"인증 설정을 확인하지 못했다: {e}",
            category="auth.startup.failed", params={"error": str(e)},
        )
    # Apply ingestion cache default (on by default; override INGESTION_CACHE_DEFAULT=0).
    try:
        from api.features.ingestion.langchain_cache import ensure_default_cache_state
        ensure_default_cache_state()
    except Exception as e:  # noqa: BLE001 — cache is best-effort
        SmartLogger.log(
            "WARN",
            f"Failed to apply ingestion cache default: {e}",
            category="ingestion.cache.default_failed",
            params={"error": str(e)},
        )
    # 020: release any stale Figma full-sync locks left over from a prior crash.
    try:
        from api.features.figma_binding.service import release_stale_locks_on_startup
        release_stale_locks_on_startup()
    except Exception as e:  # noqa: BLE001 — recovery is best-effort
        SmartLogger.log(
            "WARN",
            f"Failed to release stale figma_binding locks: {e}",
            category="figma_binding.full_sync.stale_lock_released",
            params={"error": str(e)},
        )
    # 057: 기동 시 유령 선점을 치운다.
    #
    # **붙은 창이 하나도 없을 때가 유령이 가장 잘 남는 자리다.** 정리는 스트림
    # 한 바퀴마다 도는데, 백엔드가 재시작되면 그 바퀴가 아무도 안 돈다 —
    # 그러면 재시작 전에 잡혀 있던 잠금이 **아무도 못 고치는 요소**로 남는다.
    try:
        from api.features.collab import store as collab_store
        collab_store.ensure_schema()
        swept = collab_store.sweep_absent_locks()
        # **-1 은 "치울 게 없었다"가 아니라 "못 했다"이다.** 그쪽은
        # `sweep_absent_locks` 가 이미 따로 알린다.
        if swept > 0:
            SmartLogger.log(
                "INFO",
                f"기동 시 보유자 없는 선점 {swept}건을 치웠다",
                category="collab.locks.swept_on_startup",
                params={"count": swept},
            )
    except Exception as e:  # noqa: BLE001 — 정리 실패가 기동을 막으면 안 된다
        SmartLogger.log(
            "WARN",
            f"Failed to sweep absent collab locks: {e}",
            category="collab.locks.sweep_failed",
            params={"error": str(e)},
        )
    # 029: enter the robo-spec MCP session-manager context for the lifetime
    # of the app. Without this the streamable-HTTP handler raises
    # "Task group is not initialized" on the first request. Falls back to
    # a no-op when the MCP SDK is unavailable.
    # 038: 기존 RequirementChange 노드 초기화 (RESET_CHANGE_DATA=true 시에만)
    try:
        from api.features.requirement_changes.services.migration import reset_change_data
        reset_change_data()
    except Exception as e:  # noqa: BLE001
        SmartLogger.log(
            "WARN",
            f"requirement_changes migration skipped: {e}",
            category="requirement_changes.migration.skipped",
            params={"error": str(e)},
        )

    # 039: Proposal Lifecycle — git worktree prune (고아 worktree 정리)
    # Worktree는 robo-architect가 아니라 각 Proposal의 대상 프로젝트(projectRoot)
    # 하위에 있으므로, 저장된 distinct projectRoot마다 prune한다.
    try:
        from api.features.proposal_lifecycle.services.sandbox_manager import SandboxManager
        from api.platform.neo4j import get_session as _get_session
        sm = SandboxManager()
        with _get_session() as _session:
            roots = [
                r["root"] for r in _session.run(
                    "MATCH (p:Proposal) WHERE p.projectRoot IS NOT NULL "
                    "RETURN DISTINCT p.projectRoot AS root"
                )
            ]
        for _root in roots:
            try:
                sm.prune_dead_worktrees(_root)
            except Exception:  # noqa: BLE001 — 개별 프로젝트 prune 실패는 무시
                logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)
    except Exception as e:  # noqa: BLE001
        SmartLogger.log(
            "WARN",
            f"proposal_lifecycle worktree prune skipped: {e}",
            category="proposal_lifecycle.sandbox.prune_skipped",
            params={"error": str(e)},
        )

    from api.features.robo_spec.router import mcp_lifespan
    async with mcp_lifespan():
        yield
    close_neo4j_driver(log=True)
    SmartLogger.log("INFO", "API stopped", category="api.lifespan")


# API 문서(Swagger · ReDoc · OpenAPI)는 **기본으로 끈다**(2026-12-14 동적 점검 —
# 모의해킹 A-015 "유추 가능한 경로"). 납품판에서 API 포트에 직접 닿으면 전체 API
# 목록이 로그인 없이 보였다. 개발 중에만 `ROBO_API_DOCS=1` 로 켠다(켜도 기업 모드에서는
# 로그인이 필요하다 — auth_guard 의 열린 목록에서 뺐다). authority · ingestion 은 이미 껐다.
_API_DOCS = (os.environ.get("ROBO_API_DOCS") or "").strip().lower() in ("1", "true", "yes", "on")

app = FastAPI(
    title="Event Storming Navigator API",
    description="API for Ontology-based Event Storming Canvas",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs" if _API_DOCS else None,
    redoc_url="/redoc" if _API_DOCS else None,
    openapi_url="/openapi.json" if _API_DOCS else None,
)

# CORS for Vue.js frontend + Figma plugin sandbox.
#
# allow_credentials MUST be False while allow_origins is "*", per CORS spec:
# browsers reject any actual response (not just preflight) that combines
# Access-Control-Allow-Origin: * with Access-Control-Allow-Credentials: true,
# which surfaces in the Figma plugin as "Failed to fetch" with no other
# diagnostic. The project has no cookie/session auth, so credentials are
# unused — flipping the flag is safe. Switch back to a concrete origin
# allow-list (and credentials=True) only when introducing real auth.
# -----------------------------------------------------------------------------
# Request Correlation + Narrative Logging (LDVC)
# -----------------------------------------------------------------------------

@app.middleware("http")
async def _request_id_middleware(request: Request, call_next):
    """
    Assign a request_id to every inbound HTTP request and emit start/end logs.
    This gives us a deterministic "Bridge of Trust" for tracing execution.
    """
    rid = request.headers.get("x-request-id") or new_request_id()
    set_request_id(rid)
    timer = RequestTimer()

    SmartLogger.log(
        "INFO",
        "HTTP request received: starting route execution.",
        category="api.http.start",
        params=http_context(request),
    )

    try:
        response: Response = await call_next(request)
        SmartLogger.log(
            "INFO",
            "HTTP request completed.",
            category="api.http.end",
            params={
                **http_context(request),
                "result": {
                    "status_code": response.status_code,
                    "duration_ms": timer.ms(),
                },
            },
        )
        response.headers["X-Request-Id"] = rid
        return response
    except Exception as e:
        SmartLogger.log(
            "ERROR",
            "HTTP request failed: route raised an exception.",
            category="api.http.error",
            params={
                **http_context(request),
                "error": {"type": type(e).__name__, "message": str(e)},
                "duration_ms": timer.ms(),
            },
        )
        # Convert the unhandled exception into a real 500 *response* here rather
        # than re-raising. A re-raised exception unwinds past CORSMiddleware (it
        # only decorates responses it actually `send`s, not exceptions passing
        # through) and is finally turned into a 500 by Starlette's outermost
        # ServerErrorMiddleware — a 500 that never gets an
        # `Access-Control-Allow-Origin` header. The browser then blocks that
        # cross-origin response and the frontend sees an opaque
        # `TypeError: Failed to fetch` instead of the actual status/body. By
        # returning a JSONResponse with the CORS header attached, callers get a
        # genuine 500 they can read and branch on. allow_origins is "*" with
        # credentials disabled (see CORS config below), so "*" is the correct,
        # safe value to echo here.
        error_response = JSONResponse(
            status_code=500,
            content={"detail": "internal server error", "type": type(e).__name__},
        )
        error_response.headers["Access-Control-Allow-Origin"] = "*"
        error_response.headers["X-Request-Id"] = rid
        return error_response
    finally:
        # Avoid leaking request_id into unrelated async contexts.
        set_request_id(None)


# -----------------------------------------------------------------------------
# Identity propagation (spec 032)
# -----------------------------------------------------------------------------
# Reads `X-User-Name` / `X-User-Email` headers set by the Electron launcher
# hand-off and attaches an `Actor` to `request.state.actor`. Registered AFTER
# the request_id middleware so the actor log line carries the same
# correlation id as the rest of the request lifecycle.
#
# Trust model: local-loopback only. See
# `specs/032-desktop-startup-picker/contracts/identity-header-contract.md`.
from api.platform.identity import IdentityMiddleware  # noqa: E402

app.add_middleware(IdentityMiddleware)

# 기업 모드에서만 문을 잠근다. `AUTH_ENFORCE` 가 꺼져 있으면 아무 일도 하지
# 않으므로 지금까지의 동작이 그대로다. Starlette 은 나중에 등록한 미들웨어가
# 바깥에 서므로, 여기 두면 인증 판정이 actor 해석보다 먼저 일어난다.
from api.platform.identity.auth_guard import AuthGuardMiddleware, WebSocketAuthGuard, auth_enforced  # noqa: E402

app.add_middleware(AuthGuardMiddleware)
# AuthGuardMiddleware 는 HTTP 만 본다 — 웹소켓은 이것이 막는다(2026-12-07 점검).
app.add_middleware(WebSocketAuthGuard)

# -----------------------------------------------------------------------------
# Neo4j connection override (Electron)
# -----------------------------------------------------------------------------
# 데스크톱이 고른 연결이 `X-Neo4j-*` 헤더로 들어오면 그 요청은 그 DB를 쓴다.
# 헤더가 없으면(브라우저/로컬 테스트/CLI) `.env` 폴백 — analyzer / catalog /
# data-fabric 과 동일한 계약. contextvar 라 요청별 격리.
from api.platform.neo4j_context import Neo4jOverride, set_override  # noqa: E402


# 세션이 있으면 그 사람의 role 자격으로 붙는다. 브라우저 경로가 `.env` 소유자로
# 붙던 구멍을 여기서 막는다 — `connection_binding` 의 설명 참고. 기본은 꺼짐.
from api.platform.identity.connection_binding import (  # noqa: E402
    BindingDenied, binding_enabled, needs_graph, resolve_for_request,
)
from api.features.collab import notify as collab_notify  # noqa: E402
from neo4j.exceptions import Neo4jError  # noqa: E402
from api.platform.identity.graph_errors import explain as explain_graph_error  # noqa: E402
from api.platform.pg import PgUnavailable  # noqa: E402
from api.platform.pg_errors import explain as explain_pg_error  # noqa: E402
from api.platform.pg_errors import sqlstate_of as pg_sqlstate_of  # noqa: E402


# 그래프가 거절한 것을 500 으로 흘리지 않는다.
#
# 읽기 등급 사용자는 **자기 role 로** Bolt 에 붙는다. 그래서 자격 실패는 바인딩할
# 때가 아니라 세션을 열 때, 즉 **라우터 안에서** 난다. 그대로 두면 화면에는 "서버
# 오류" 가 보이고, 같은 원인을 `ensure_role` 쪽은 503 으로 설명해 준다 — 사람이
# 먼저 만나는 쪽이 침묵하던 것이다(2026-10-02 실측). 자리를 하나만 둔다.
def _graph_error_response(exc: BaseException) -> JSONResponse | None:
    told = explain_graph_error(exc)
    if not told:
        return None   # 모르는 실패는 **아는 척하지 않는다** — 500 이 맞다.
    status, code, detail = told
    SmartLogger.log(
        "WARN", f"그래프가 거절했다 → {status} {code}",
        category="auth.graph.denied",
        params={"code": code, "error_type": type(exc).__name__,
                "server_code": str(getattr(exc, "code", "") or "")},
    )
    return JSONResponse({"detail": detail, "code": code}, status_code=status)


@app.exception_handler(Neo4jError)
async def neo4j_error_handler(request: Request, exc: Neo4jError):
    """라우터가 안 잡은 그래프 오류. 아는 둘만 옮기고 나머지는 500 그대로 올린다."""
    response = _graph_error_response(exc)
    if response is not None:
        return response
    raise exc


@app.exception_handler(PgUnavailable)
async def pg_unavailable_handler(request: Request, exc: PgUnavailable):
    """Postgres 에 붙지 못한 것. **아무도 안 잡던 자리다**(2026-10-08).

    중앙 DB 는 PC 20여 대가 같이 본다. 그래서 여기서 나는 실패는 "우리 잘못" 이
    아니라 **설치·용량·주소** 쪽이고, 그 사실을 사람에게 말해 줘야 한다 — 특히
    동시 접속 한계(`53300`)는 **잠시 뒤 다시 하면 되는 것**이라 500 으로 보여선
    안 된다. 모르는 실패는 그대로 올려 500 으로 둔다(아는 척하지 않는다).
    """
    told = explain_pg_error(exc.__cause__ or exc)
    if told is None:
        raise exc
    status, code, detail = told
    SmartLogger.log(
        "WARN",
        f"중앙 DB 가 거절했다 → {status} {code}",
        category="db.unavailable",
        params={
            "code": code,
            "sqlstate": pg_sqlstate_of(exc.__cause__ or exc),
            "error_type": type(exc.__cause__ or exc).__name__,
            # **메시지 본문은 싣지 않는다** — 접속 문자열이 섞일 수 있다.
        },
    )
    return JSONResponse({"detail": detail, "code": code}, status_code=status)


@app.middleware("http")
async def neo4j_override_middleware(request: Request, call_next):
    bound = None
    # 프로젝트·계정·로그인 API 는 graph 를 안 쓴다(Postgres 직결). 여기까지 바인딩을
    # 걸면 **프로젝트가 없는 새 사용자가 첫 프로젝트를 만들러 갈 수 없다** —
    # 보낼 graph 가 없어 `.env` 로 떨어지고, 거기 권한이 없어 403 이 난다.
    if binding_enabled() and needs_graph(request.url.path):
        try:
            bound = resolve_for_request(request.headers, os.environ.get("NEO4J_DATABASE"))
        except BindingDenied as exc:
            return JSONResponse(
                {"detail": str(exc), "code": exc.code}, status_code=403,
            )
    # 세션으로 자격이 정해졌으면 클라이언트가 보낸 헤더는 쓰지 않는다.
    effective = bound or Neo4jOverride.from_headers(request.headers)
    set_override(effective)
    try:
        try:
            response = await call_next(request)
        except Neo4jError as exc:
            # 예외 핸들러를 못 거치는 경로(스트리밍 응답이 열린 뒤 등)도 받는다.
            told = _graph_error_response(exc)
            if told is None:
                raise
            return told
        # 같은 프로젝트를 보는 다른 창이 **새로고침 없이** 알아챌 수 있게 판을
        # 올린다. 쓰기 코드마다 호출을 심으면 반드시 하나를 빠뜨리고, 빠뜨린
        # 것은 조용하다 — 그래서 목은 여기 하나다.
        try:
            collab_notify.after_request(
                request.headers, effective, request.method,
                request.url.path, response.status_code,
                # 누가 바꿨는지. 받는 쪽이 자기 변경은 건너뛴다.
                actor_uid=(getattr(request.state, "auth_claims", None) or {}).get("sub"),
                # 핸들러가 이미 변경 목록까지 알렸으면 또 올리지 않는다.
                already_published=getattr(request.state, "collab_published", False),
            )
        except Exception:
            logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)
        return response
    finally:
        set_override(None)

# Feature 031: capture per-request output-language from Accept-Language header.
# Registered after the request_id middleware so the language tag is set
# BEFORE the request_id middleware's start/end logs fire — http_context()
# now includes the resolved language alongside request_id on every log line.
app.middleware("http")(language_middleware)

from api.features.accounts.authority_client import AuthorityProxyMiddleware
app.add_middleware(AuthorityProxyMiddleware)
from api.features.ingestion.server_proxy import IngestionProxyMiddleware  # noqa: E402
app.add_middleware(IngestionProxyMiddleware)

# 사용자가 고른 생성 모델(X-LLM-Model) — 목록에 있는 이름만 ContextVar 에 놓는다.
from api.platform.llm_model_choice import LlmModelChoiceMiddleware  # noqa: E402
app.add_middleware(LlmModelChoiceMiddleware)

# 망마다 끄는 기능(지금은 Figma) — 꺼지면 그 경로를 404 로 막는다. 중앙 위임(authority)보다 바깥이라
# 위임되는 /api/auth/figma-* 도 여기서 막힌다. 화면은 /api/features 를 보고 진입점을 숨긴다.
from api.platform.features import FeatureGateMiddleware, router as features_router  # noqa: E402
app.add_middleware(FeatureGateMiddleware)
app.include_router(features_router)

# Starlette wraps later middleware around earlier ones. CORS must be outermost
# so authentication failures also carry Access-Control-Allow-Origin; otherwise
# the Figma iframe sees an opaque "Failed to fetch" instead of HTTP 401.
#
# 허락하는 Origin(2026-12-07 점검 — 늘 "*" 이던 것을 좁힘). 화면은 nginx 가 같은 주소로 내주므로
# 서버 배포에서는 남의 Origin 이 필요 없다. 목록은 **첫 요청 때** 정한다 — 고객 확장의 기본값
# (예: 포스코 ROBO_FIGMA_ENABLED=false)이 main.py 끝의 load_extensions 에서 들어오기 때문.
def cors_allow_origins() -> list[str]:
    def _split(raw: str | None) -> list[str]:
        return [o.strip().rstrip("/") for o in (raw or "").split(",") if o.strip()]

    explicit = _split(os.getenv("ROBO_CORS_ORIGINS"))
    if explicit:
        return explicit
    from api.platform.features import figma_enabled  # noqa: PLC0415
    if figma_enabled() or not auth_enforced():
        return ["*"]   # Figma 플러그인 iframe · 로컬 데스크톱/개발 서버 — 지금까지와 같음
    return _split(os.getenv("ROBO_PUBLIC_URL"))


class _RoboCORSMiddleware(CORSMiddleware):
    def __init__(self, app, **kwargs):
        super().__init__(app, allow_origins=cors_allow_origins(), **kwargs)


app.add_middleware(
    _RoboCORSMiddleware,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include ingestion router
from api.features.ingestion.router import router as ingestion_router
app.include_router(ingestion_router)

# Include hybrid ingestion router (Document + Code → BPM-first → Event Storming)
from api.features.ingestion.hybrid.router import router as hybrid_ingestion_router
app.include_router(hybrid_ingestion_router)

# Include Confluence integration router
from api.features.ingestion.confluence import router as confluence_router
app.include_router(confluence_router)

# Figma REST API integration + bidirectional sync
from api.features.ingestion.figma_api import router as figma_api_router
from api.features.ingestion.figma_sync import router as figma_sync_router
from api.features.ingestion.figma_plugin_ws import router as figma_plugin_ws_router
app.include_router(figma_api_router)
app.include_router(figma_sync_router)
app.include_router(figma_plugin_ws_router)

# Include change management router (OLD — LangChain-based, grandfathered)
from api.features.change_management.router import router as change_router
app.include_router(change_router)

# Include requirement changes router (038 — Skill-First, new)
from api.features.requirement_changes.router import router as req_changes_router
app.include_router(req_changes_router)

# Include proposal lifecycle router (039 — Proposal-based lifecycle)
from api.features.proposal_lifecycle.router import router as proposal_router
app.include_router(proposal_router)

# Claude Code bridge — OpenAI 호환 /api/llm-bridge/v1 (레거시 분석기가 키 없이 Claude Code 로 돈다)
from api.features.llm_bridge.router import router as llm_bridge_router
app.include_router(llm_bridge_router)

# Include constitution router (041 — Neo4j-backed project + per-BC constitution, Design side)
from api.features.constitution.router import router as constitution_router
app.include_router(constitution_router)

# Include chat-based model modification router
from api.features.model_modifier.router import router as chat_router
app.include_router(chat_router)

# Include PRD generator router
from api.features.prd_generation.router import router as prd_router
app.include_router(prd_router)

# Include user story add/apply router
from api.features.user_stories.authoring_router import router as user_story_router
app.include_router(user_story_router)

# Include session-scoped deliverable router
from api.features.deliverables.router import router as deliverables_router
app.include_router(deliverables_router)

from api.features.code_templates.router import router as code_templates_router

app.include_router(code_templates_router)

# 생성 모델 목록(P-GPT /models) — 환경설정 모달이 부른다.
from api.features.llm_models.router import router as llm_models_router  # noqa: E402
app.include_router(llm_models_router)

# Include enterprise auth (SSO) router
from api.features.auth.router import router as auth_router
app.include_router(auth_router)

# 프로젝트 = graph. 만들기·목록·공유는 전부 신원을 요구한다.
from api.features.projects.router import router as projects_router  # noqa: E402
app.include_router(projects_router)

# 같은 프로젝트를 여럿이 볼 때 — 변경 알림·접속자.
from api.features.collab.router import router as collab_router  # noqa: E402
app.include_router(collab_router)

# 사용자 관리 — 관리자만. 승인 대기 목록이 여기서 나온다.
from api.features.accounts.router import router as accounts_router  # noqa: E402
app.include_router(accounts_router)


"""
Feature routers (business capabilities)
"""
from api.features.health.router import router as health_router
from api.features.contexts.router import router as contexts_router
from api.features.canvas_graph.router import router as canvas_graph_router
from api.features.user_stories.catalog_router import router as user_stories_catalog_router

app.include_router(health_router)
# 서버 배포(posco-web): 브라우저의 `/api/gateway/**` 를 로그인·프로젝트 권한을 본 뒤
# 분석 게이트웨이로 넘긴다. 데스크톱에서는 Electron 이 이 경로를 가로채므로 닿지 않는다.
from api.features.gateway_proxy.router import router as gateway_proxy_router  # noqa: E402

app.include_router(gateway_proxy_router)
app.include_router(contexts_router)
app.include_router(canvas_graph_router)
app.include_router(user_stories_catalog_router)

# ReadModel / CQRS configuration APIs
from api.features.readmodel_cqrs.router import router as readmodel_cqrs_router

app.include_router(readmodel_cqrs_router)

# 표준항목(데이터 사전) 검색 · 확정 — ROBO_STANDARD_MCP_URL 이 비면 404(2026-11-30)
from api.features.standard_items.router import router as standard_items_router  # noqa: E402
app.include_router(standard_items_router)

# Claude Code terminal WebSocket
from api.features.claude_code.router import router as claude_code_router
app.include_router(claude_code_router)

# Figma document binding (feature 016)
from api.features.figma_binding.router import router as figma_binding_router
from api.features.figma_binding.plugin_messages import router as figma_binding_plugin_ack_router
app.include_router(figma_binding_router)
app.include_router(figma_binding_plugin_ack_router)

# AI Design proxy (open-pencil AI → backend LLM runtime)
from api.features.ai_design.router import router as ai_design_router
app.include_router(ai_design_router)

# DDD-for-SDD artifact generation (feature 022)
from api.features.ddd_spec.router import router as ddd_spec_router
app.include_router(ddd_spec_router)

# Requirements tab (feature 026)
from api.features.requirements.router import router as requirements_router
app.include_router(requirements_router)

# Aggregate Invariants (feature 027)
from api.features.invariants.router import router as invariants_router
app.include_router(invariants_router)

# Robo Spec — Claude Code skill MCP bridge (feature 029)
from api.features.robo_spec.router import router as robo_spec_router, mount_mcp as _mount_robo_spec_mcp
app.include_router(robo_spec_router)
_mount_robo_spec_mcp(app)

# 고객 확장 — ROBO_CUSTOMER 가 고른 한 고객의 extensions/<고객>/backend 를 읽는다.
# 기본(default)은 빈 등록부 = 지금 동작 그대로. 없는 고객을 고르면 여기서 기동이 멈춘다.
from api.extensions import load_extensions
load_extensions(app)


if __name__ == "__main__":
    import uvicorn

    HOST = os.getenv("API_HOST", "0.0.0.0")  # nosec B104 # 컨테이너 안에서만 듣는다 · 밖으로는 nginx 프록시만 연다(API_HOST 로 바꿀 수 있음)
    PORT = int(os.getenv("API_PORT", 8000))

    SmartLogger.log("INFO", "Starting API", category="api.main", params={"host": HOST, "port": PORT})
    uvicorn.run(
        "api.main:app",
        host=HOST,
        port=PORT,
        reload=True,
        reload_dirs=["api"],
    )

