from __future__ import annotations
import logging

import asyncio
import time
from typing import Any, AsyncGenerator

from langchain_core.messages import HumanMessage
from api.platform.llm_messages import build_system_message

from api.platform.env import (
    AI_AUDIT_LOG_ENABLED,
    AI_AUDIT_LOG_FULL_OUTPUT,
    AI_AUDIT_LOG_FULL_PROMPT,
)
from api.features.ingestion.db_identity import adopt_db_identity
from api.features.ingestion.ingestion_contracts import IngestionPhase, ProgressEvent
from api.features.ingestion.event_storming.structured_outputs import CommandList
from api.features.ingestion.event_storming.prompts import EXTRACT_COMMANDS_PROMPT, SYSTEM_PROMPT
from api.features.ingestion.workflow.ingestion_workflow_context import IngestionWorkflowContext
from api.features.ingestion.workflow.utils.chunking import (
    estimate_tokens,
    should_chunk,
    split_text_with_overlap,
    merge_chunk_results,
)

# Token budget for the <already_created_commands> section injected into each
# per-Aggregate prompt.  Prevents the accumulated command list from causing
# context overflow as more Aggregates are processed.
_CMD_DEDUP_BUDGET_TOKENS = 4000
_CMD_DEDUP_RECENT_COUNT = 50  # always show the last N commands in detail
from api.features.ingestion.workflow.utils.user_story_format import format_us_text
from api.platform.env import get_llm_provider_model
from api.platform.observability.request_logging import summarize_for_log
from api.platform.observability.smart_logger import SmartLogger


async def _create_command_with_links(
    cmd: Any,
    cmd_idx: int,
    total_cmds: int,
    agg: Any,
    ctx: IngestionWorkflowContext,
) -> tuple[dict[str, Any] | None, str]:
    """
    Create a single command with user story links.
    Returns (created_command_dict, error_message)
    """
    # Handle both dict and object formats
    cmd_name = cmd.get("name") if isinstance(cmd, dict) else getattr(cmd, "name", "")
    cmd_display_name = cmd.get("displayName") if isinstance(cmd, dict) else getattr(cmd, "displayName", None)
    if not cmd_display_name:
        cmd_display_name = cmd_name
    cmd_actor = cmd.get("actor") if isinstance(cmd, dict) else getattr(cmd, "actor", "user")
    category = cmd.get("category") if isinstance(cmd, dict) else getattr(cmd, "category", None)
    input_schema = cmd.get("inputSchema") if isinstance(cmd, dict) else getattr(cmd, "inputSchema", None)
    description = cmd.get("description") if isinstance(cmd, dict) else getattr(cmd, "description", None)
    agg_id = agg.get("id") if isinstance(agg, dict) else getattr(agg, "id", None)
    
    try:
        # FR-001 (spec 018): commands are created in batch up front;
        # this lookup replaces the per-row Neo4j round-trip.
        bulk_results: dict[tuple[str, str], dict[str, Any]] = getattr(ctx, "_bulk_cmd_results", None) or {}
        created_cmd = bulk_results.get((agg_id, cmd_name))
        if not created_cmd or not created_cmd.get("id"):
            return None, f"bulk_create_commands returned empty result for {cmd_name}"
        
        # LLM 이 지어낸 id 를 DB 가 돌려준 것으로 덮는다. 못 덮으면 WARN 이 남는다.
        adopt_db_identity(cmd, created_cmd, kind="Command", name=cmd_name)

        # Link user stories (batch processing)
        us_ids = getattr(cmd, "user_story_ids", []) or []
        if us_ids:
            link_tasks = []
            for us_id in us_ids:
                link_task = asyncio.wait_for(
                    asyncio.to_thread(
                        ctx.client.link_user_story_to_command,
                        us_id,
                        created_cmd.get("id")
                    ),
                    timeout=5.0
                )
                link_tasks.append(link_task)
            
            # Process in batches of 10
            BATCH_SIZE = 10
            for batch_start in range(0, len(link_tasks), BATCH_SIZE):
                batch = link_tasks[batch_start:batch_start + BATCH_SIZE]
                try:
                    await asyncio.gather(*batch, return_exceptions=True)
                except Exception:
                    logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)  # Individual failures are ignored

        # Link to existing Events via emits_event_names (EMITS relationship)
        emits_names = getattr(cmd, "emits_event_names", []) or []
        if isinstance(cmd, dict):
            emits_names = cmd.get("emits_event_names", []) or []
        emits_linked = 0
        for evt_name in emits_names:
            evt_name = (evt_name or "").strip()
            if not evt_name:
                continue
            try:
                linked = await asyncio.wait_for(
                    asyncio.to_thread(
                        ctx.client.link_command_to_event_by_name,
                        command_id=created_cmd.get("id"),
                        event_name=evt_name,
                    ),
                    timeout=5.0,
                )
                if linked:
                    emits_linked += 1
            except Exception:
                logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)

        # ── EMITS 0건 재시도: BC 전체 Event에서 substring/fuzzy 재매칭 ──
        if emits_names and emits_linked == 0:
            SmartLogger.log(
                "WARN",
                f"Command '{cmd_name}' declared {len(emits_names)} emits_event_names "
                f"but 0 EMITS links — attempting BC-wide fuzzy retry. "
                f"Attempted: {[n for n in emits_names[:5]]}",
                category="ingestion.workflow.commands.emits_zero_retry",
                params={
                    "session_id": ctx.session.id,
                    "command_id": created_cmd.get("id"),
                    "command_name": cmd_name,
                    "aggregate_id": agg_id,
                    "attempted_events": emits_names[:10],
                },
            )
            # Fetch all events in this BC for broader matching
            try:
                bc_id_for_retry = None
                with ctx.client.session() as _bc_sess:
                    _bc_rec = _bc_sess.run(
                        "MATCH (bc:BoundedContext)-[:HAS_AGGREGATE]->(agg:Aggregate {id: $agg_id}) "
                        "RETURN bc.id AS bcId",
                        agg_id=agg_id,
                    ).single()
                    if _bc_rec:
                        bc_id_for_retry = _bc_rec["bcId"]

                if bc_id_for_retry:
                    bc_events: list[dict] = []
                    with ctx.client.session() as _evt_sess:
                        for _r in _evt_sess.run(
                            "MATCH (bc:BoundedContext {id: $bc_id})-[:HAS_EVENT]->(evt:Event) "
                            "RETURN evt.id AS id, evt.name AS name, evt.displayName AS displayName",
                            bc_id=bc_id_for_retry,
                        ):
                            bc_events.append(dict(_r))

                    # For each declared emits name, try substring match against BC events
                    for declared_name in emits_names:
                        dn = (declared_name or "").strip()
                        if not dn:
                            continue
                        dn_lower = dn.lower()
                        best_match_id = None
                        # 1) exact name/displayName (already tried above — skip)
                        # 2) substring: declared name contained in event name or vice versa
                        for evt in bc_events:
                            en = (evt.get("name") or "").lower()
                            edn = (evt.get("displayName") or "").lower()
                            if dn_lower in en or en in dn_lower:
                                best_match_id = evt["id"]
                                break
                            if edn and (dn_lower in edn or edn in dn_lower):
                                best_match_id = evt["id"]
                                break
                        if best_match_id:
                            try:
                                with ctx.client.session() as _link_sess:
                                    _link_sess.run(
                                        "MATCH (cmd:Command {id: $cmd_id}), (evt:Event {id: $evt_id}) "
                                        "MERGE (cmd)-[r:EMITS]->(evt) "
                                        "ON CREATE SET r.isGuaranteed = true",
                                        cmd_id=created_cmd.get("id"),
                                        evt_id=best_match_id,
                                    )
                                emits_linked += 1
                                SmartLogger.log(
                                    "INFO",
                                    f"EMITS retry succeeded: '{cmd_name}' → event id={best_match_id} "
                                    f"(declared: '{dn}')",
                                    category="ingestion.workflow.commands.emits_retry_success",
                                    params={
                                        "session_id": ctx.session.id,
                                        "command_name": cmd_name,
                                        "declared_name": dn,
                                        "matched_event_id": best_match_id,
                                    },
                                )
                            except Exception:
                                logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)
            except Exception as retry_err:
                SmartLogger.log(
                    "WARN",
                    f"EMITS retry failed for '{cmd_name}': {retry_err}",
                    category="ingestion.workflow.commands.emits_retry_error",
                    params={"session_id": ctx.session.id, "command_name": cmd_name, "error": str(retry_err)},
                )

            # Final log if still 0 after retry
            if emits_linked == 0:
                SmartLogger.log(
                    "WARN",
                    f"Command '{cmd_name}' still has 0 EMITS after BC-wide retry. "
                    f"Declared: {emits_names[:5]}",
                    category="ingestion.workflow.commands.emits_zero_final",
                    params={
                        "session_id": ctx.session.id,
                        "command_id": created_cmd.get("id"),
                        "command_name": cmd_name,
                    },
                )

        # ── EMITS 상한 경고 (3개 초과) ────────────────────────────
        _EMITS_WARN_THRESHOLD = 3
        if emits_linked > _EMITS_WARN_THRESHOLD:
            SmartLogger.log(
                "WARN",
                f"Command '{cmd_name}' has {emits_linked} EMITS links "
                f"(threshold={_EMITS_WARN_THRESHOLD}). "
                f"A single user intent rarely produces this many events — "
                f"consider splitting the Command or consolidating Events.",
                category="ingestion.workflow.commands.emits_excessive",
                params={
                    "session_id": ctx.session.id,
                    "command_id": created_cmd.get("id"),
                    "command_name": cmd_name,
                    "emits_count": emits_linked,
                },
            )

        return {
            "command": created_cmd,
            "cmd": cmd,
            "agg": agg,
        }, None
    except asyncio.TimeoutError:
        return None, "Command creation timeout"
    except Exception as e:
        return None, f"Command creation failed: {e}"


def _format_existing_commands(
    names: list[str],
    display_names: dict[str, str],
) -> str:
    """Format already-created command names for prompt injection with token budget.

    Shows recent commands in detail, older ones as a count summary.
    """
    if not names:
        return ""

    header = (
        "\n\n<already_created_commands>\n"
        "The following Commands have already been created in OTHER Aggregates. "
        "Do NOT create Commands with the same or very similar names/intent "
        "(including semantic duplicates like 'NotifyX' vs 'SendXNotification'):\n"
    )
    footer = "\n</already_created_commands>"

    total = len(names)

    # Build full detail lines for recent commands
    recent = names[-_CMD_DEDUP_RECENT_COUNT:]
    older_count = total - len(recent)

    lines: list[str] = []
    if older_count > 0:
        lines.append(f"({older_count} earlier commands omitted — names already taken)")
    for cn in recent:
        dn = display_names.get(cn)
        lines.append(f"- {cn}" + (f" ({dn})" if dn and dn != cn else ""))

    body = "\n".join(lines)

    # Check budget; compress if needed
    if estimate_tokens(header + body + footer) > _CMD_DEDUP_BUDGET_TOKENS:
        # Ultra-compact: just names, no displayNames
        half = _CMD_DEDUP_RECENT_COUNT // 2
        recent = names[-half:]
        older_count = total - len(recent)
        lines = [f"({older_count} earlier commands omitted)"]
        lines.extend(f"- {cn}" for cn in recent)
        body = "\n".join(lines)

    return header + body + footer


async def extract_commands_phase(ctx: IngestionWorkflowContext) -> AsyncGenerator[ProgressEvent, None]:
    """
    Phase 5: extract commands per aggregate and persist them.
    """
    yield ProgressEvent(phase=IngestionPhase.EXTRACTING_COMMANDS, message="Command 추출 중...", progress=60)

    all_commands: dict[str, Any] = {}
    # Track already-created command names (with displayName) to prevent cross-aggregate duplication
    _existing_command_names: list[str] = []
    _existing_command_display_names: dict[str, str] = {}  # name → displayName

    for bc in ctx.bounded_contexts:
        # Handle both dict and object formats
        bc_id = bc.get("id") if isinstance(bc, dict) else getattr(bc, "id", None)
        bc_name = bc.get("name") if isinstance(bc, dict) else getattr(bc, "name", "")
        bc_id_short = bc_name.strip()
        bc_aggregates = ctx.aggregates_by_bc.get(bc_id, [])

        for agg in bc_aggregates:
            # Handle both dict and object formats
            agg_id = agg.get("id") if isinstance(agg, dict) else getattr(agg, "id", None)
            agg_name = agg.get("name") if isinstance(agg, dict) else getattr(agg, "name", "")
            
            # BC 객체에서 user_story_ids를 안전하게 읽어오기
            bc_us_ids = []
            try:
                if hasattr(bc, "model_dump"):
                    bc_dict = bc.model_dump()
                    bc_us_ids = bc_dict.get("user_story_ids", [])
                elif hasattr(bc, "dict"):
                    bc_dict = bc.dict()
                    bc_us_ids = bc_dict.get("user_story_ids", [])
                elif isinstance(bc, dict):
                    bc_us_ids = bc.get("user_story_ids", [])
                else:
                    bc_us_ids = getattr(bc, "user_story_ids", None) or []
            except Exception:
                bc_us_ids = getattr(bc, "user_story_ids", None) or []
            
            if not isinstance(bc_us_ids, list):
                bc_us_ids = []
            bc_us_ids = [us_id for us_id in bc_us_ids if us_id]  # None이나 빈 문자열 제거
            
            stories_context = "\n".join(
                [format_us_text(us, include_benefit=False) for us in ctx.user_stories if us.id in bc_us_ids]
            )

            # ─── Hybrid input boost — append BL info per US to LLM input ────
            # BL.guard_rule_id chain (preconditions) / branch_from (split commands) /
            # Direct Analyzer Rule.WRITES facts drive Command name, preconditions, and emits.
            # See Phase5_EventStorming_Promotion_PRD §12 (v3 input boost).
            if getattr(ctx, "source_type", "") == "hybrid" and getattr(ctx, "hybrid_us_rules", None):
                try:
                    from api.features.ingestion.hybrid.bpm_context_builder import (
                        render_hybrid_bl_block,
                    )
                    _bl_block = render_hybrid_bl_block(ctx.hybrid_us_rules, set(bc_us_ids))
                    if _bl_block:
                        stories_context = (stories_context or "") + _bl_block
                except Exception:
                    logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)  # fall back to US-text-only prompt

            # Aggregate에 속한 Event 목록 (SCOPE_EVENT 또는 BC의 HAS_EVENT)
            # name + displayName을 함께 가져와 LLM이 정확한 name을 복사하기 쉽게 함
            agg_event_entries: list[tuple[str, str]] = []  # (name, displayName)
            try:
                with ctx.client.session() as _sess:
                    _evt_result = _sess.run(
                        """
                        MATCH (agg:Aggregate {id: $agg_id})-[:SCOPE_EVENT]->(evt:Event)
                        RETURN evt.name AS name, evt.displayName AS displayName
                        UNION
                        MATCH (bc:BoundedContext {id: $bc_id})-[:HAS_EVENT]->(evt:Event)
                        RETURN evt.name AS name, evt.displayName AS displayName
                        """,
                        agg_id=agg_id, bc_id=bc_id,
                    )
                    seen_names: set[str] = set()
                    for r in _evt_result:
                        n = r["name"]
                        if n and n not in seen_names:
                            seen_names.add(n)
                            dn = r.get("displayName") or ""
                            agg_event_entries.append((n, dn))
            except Exception:
                logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)
            agg_event_names = [n for n, _ in agg_event_entries]
            if agg_event_entries:
                events_text = "\n".join(
                    f"- {n}" + (f"  (displayName: {dn})" if dn and dn != n else "")
                    for n, dn in sorted(agg_event_entries)
                )
            else:
                events_text = "(no events)"

            display_lang = getattr(ctx, "display_language", "ko") or "ko"
            display_name_tail = (
                "\n\nFor each Command output displayName: a short UI label in Korean (e.g. '주문하기', '취소')."
                if display_lang == "ko"
                else "\n\nFor each Command output displayName: a short UI label in English (e.g. 'Place Order', 'Cancel')."
            )
            # 전체 프롬프트 텍스트 구성 (청킹 판단용)
            full_prompt_text = EXTRACT_COMMANDS_PROMPT.format(
                aggregate_name=agg_name,
                aggregate_id=agg_id,
                bc_name=bc_name,
                bc_short=bc_id_short,
                user_story_context=stories_context,
                available_events=events_text,
            ) + display_name_tail
            # Inject already-created commands to prevent cross-aggregate duplication
            # (with token budget to prevent accumulated context overflow)
            if _existing_command_names:
                _dedup_section = _format_existing_commands(
                    _existing_command_names, _existing_command_display_names,
                )
                full_prompt_text += _dedup_section

            # 청킹 필요 여부 판단
            if should_chunk(full_prompt_text):
                # user_story_context를 청킹
                chunks = split_text_with_overlap(stories_context)
                total_chunks = len(chunks)
                
                chunk_results = []
                
                for i, (chunk_stories_context, start_char, end_char) in enumerate(chunks):
                    # Check cancellation before processing chunk
                    if getattr(ctx.session, "is_cancelled", False):
                        yield ProgressEvent(
                            phase=IngestionPhase.ERROR,
                            message="❌ 생성이 중단되었습니다",
                            progress=getattr(ctx.session, "progress", 0) or 0,
                            data={"error": "Cancelled by user", "cancelled": True},
                        )
                        return
                    
                    chunk_prompt = EXTRACT_COMMANDS_PROMPT.format(
                        aggregate_name=agg_name,
                        aggregate_id=agg_id,
                        bc_name=bc_name,
                        bc_short=bc_id_short,
                        user_story_context=chunk_stories_context,
                        available_events=events_text,
                    ) + display_name_tail
                    structured_llm = ctx.llm.with_structured_output(CommandList)
                    
                    t_llm0 = time.perf_counter()
                    try:
                        cmd_response = await asyncio.wait_for(
                            asyncio.to_thread(
                                structured_llm.invoke,
                                [build_system_message(SYSTEM_PROMPT), HumanMessage(content=chunk_prompt)]
                            ),
                            timeout=300.0  # 5분 타임아웃
                        )
                        llm_ms = int((time.perf_counter() - t_llm0) * 1000)
                    except asyncio.TimeoutError:
                        llm_ms = int((time.perf_counter() - t_llm0) * 1000)
                        SmartLogger.log(
                            "ERROR",
                            f"Command extraction LLM timeout for chunk {i+1}/{total_chunks} (aggregate: {agg_name})",
                            category="ingestion.llm.extract_commands.timeout",
                            params={
                                "session_id": ctx.session.id,
                                "bc_id": bc_id,
                                "agg_id": agg_id,
                                "agg_name": agg_name,
                                "chunk_index": i + 1,
                                "total_chunks": total_chunks,
                                "elapsed_ms": llm_ms,
                            },
                        )
                        chunk_commands = []
                        chunk_results.append(chunk_commands)
                        continue
                    except Exception as llm_error:
                        llm_ms = int((time.perf_counter() - t_llm0) * 1000)
                        SmartLogger.log(
                            "ERROR",
                            f"Command extraction LLM error for chunk {i+1}/{total_chunks} (aggregate: {agg_name})",
                            category="ingestion.llm.extract_commands.error",
                            params={
                                "session_id": ctx.session.id,
                                "bc_id": bc_id,
                                "agg_id": agg_id,
                                "agg_name": agg_name,
                                "chunk_index": i + 1,
                                "total_chunks": total_chunks,
                                "error": str(llm_error),
                                "error_type": type(llm_error).__name__,
                                "elapsed_ms": llm_ms,
                            },
                        )
                        chunk_commands = []
                        chunk_results.append(chunk_commands)
                        continue
                    
                    # Check cancellation after chunk processing
                    if getattr(ctx.session, "is_cancelled", False):
                        yield ProgressEvent(
                            phase=IngestionPhase.ERROR,
                            message="❌ 생성이 중단되었습니다",
                            progress=getattr(ctx.session, "progress", 0) or 0,
                            data={"error": "Cancelled by user", "cancelled": True},
                        )
                        return
                    
                    chunk_commands = getattr(cmd_response, "commands", []) or []
                    chunk_results.append(chunk_commands)
                
                # 결과 병합 (중복 제거: name 우선)
                commands = merge_chunk_results(
                    chunk_results,
                    dedupe_key=lambda cmd: getattr(cmd, "name", None) or getattr(cmd, "id", None) or f"__fallback_{id(cmd)}"
                )
            else:
                # 청킹 불필요한 경우
                prompt = full_prompt_text

                structured_llm = ctx.llm.with_structured_output(CommandList)

                try:
                    t_llm0 = time.perf_counter()
                    try:
                        cmd_response = await asyncio.wait_for(
                            asyncio.to_thread(
                                structured_llm.invoke,
                                [build_system_message(SYSTEM_PROMPT), HumanMessage(content=prompt)]
                            ),
                            timeout=300.0  # 5분 타임아웃
                        )
                        llm_ms = int((time.perf_counter() - t_llm0) * 1000)
                        commands = getattr(cmd_response, "commands", []) or []
                    except asyncio.TimeoutError:
                        llm_ms = int((time.perf_counter() - t_llm0) * 1000)
                        SmartLogger.log(
                            "ERROR",
                            f"Command extraction LLM timeout (aggregate: {agg_name})",
                            category="ingestion.llm.extract_commands.timeout",
                            params={
                                "session_id": ctx.session.id,
                                "bc_id": bc_id,
                                "agg_id": agg_id,
                                "agg_name": agg_name,
                                "elapsed_ms": llm_ms,
                            },
                        )
                        commands = []
                    except Exception as llm_error:
                        llm_ms = int((time.perf_counter() - t_llm0) * 1000)
                        SmartLogger.log(
                            "ERROR",
                            f"Command extraction LLM error (aggregate: {agg_name})",
                            category="ingestion.llm.extract_commands.error",
                            params={
                                "session_id": ctx.session.id,
                                "bc_id": bc_id,
                                "agg_id": agg_id,
                                "agg_name": agg_name,
                                "error": str(llm_error),
                                "error_type": type(llm_error).__name__,
                                "elapsed_ms": llm_ms,
                            },
                        )
                        commands = []
                except Exception as e:
                    SmartLogger.log(
                        "ERROR",
                        "Command extraction failed (LLM)",
                        category="ingestion.workflow.commands",
                        params={"session_id": ctx.session.id, "bc_id": bc_id, "agg_id": agg_id, "error": str(e)},
                    )
                    commands = []

            all_commands[agg_id] = commands

            # ── 커맨드 0개는 **조용하지 않아야 한다** ─────────────────────
            # 여기가 비어도 아래 `if commands:` 를 그냥 지나가, 로그도 진행
            # 메시지도 안 남았다. 22개 애그리거트 중 21개가 0개로 끝난 실행이
            # 있었는데 화면에는 "완료"로 보였고, 세션은 메모리에만 있어
            # 끝난 뒤에는 왜 그랬는지 알 길이 없었다.
            #
            # **원인을 갈라서** 적는다 — 붙은 US 가 없어서 LLM 이 아무 입력도
            # 못 받은 것과, 입력은 줬는데 LLM 이 0개를 낸 것은 고칠 곳이 다르다.
            if not commands:
                _why = (
                    "BC 에 붙은 User Story 가 없다" if not bc_us_ids
                    else "User Story 본문을 못 찾았다(ctx.user_stories 와 id 불일치)"
                    if not stories_context.strip()
                    else "LLM 이 0개를 냈다"
                )
                SmartLogger.log(
                    "WARNING",
                    f"Command 0개: {agg_name} — {_why}",
                    category="ingestion.workflow.commands.empty",
                    params={
                        "session_id": ctx.session.id,
                        "bc_id": bc_id,
                        "bc_name": bc_name,
                        "agg_id": agg_id,
                        "agg_name": agg_name,
                        "bc_user_story_count": len(bc_us_ids),
                        "stories_context_chars": len(stories_context),
                        "reason": _why,
                    },
                )
                yield ProgressEvent(
                    phase=IngestionPhase.EXTRACTING_COMMANDS,
                    message=f"⚠️ Command 0개: {agg_name} — {_why}",
                    progress=65,
                    data={
                        "type": "CommandEmpty",
                        "aggregateId": agg_id,
                        "aggregateName": agg_name,
                        "bcName": bc_name,
                        "reason": _why,
                    },
                )

            # Collect command names (+ displayName) for cross-aggregate dedup
            for cmd in commands:
                cmd_n = cmd.get("name") if isinstance(cmd, dict) else getattr(cmd, "name", "")
                if cmd_n:
                    _existing_command_names.append(cmd_n)
                    cmd_dn = cmd.get("displayName") if isinstance(cmd, dict) else getattr(cmd, "displayName", None)
                    if cmd_dn:
                        _existing_command_display_names[cmd_n] = cmd_dn

            # Process all commands in parallel
            if commands:
                # Check cancellation before parallel processing
                if getattr(ctx.session, "is_cancelled", False):
                    yield ProgressEvent(
                        phase=IngestionPhase.ERROR,
                        message="❌ 생성이 중단되었습니다",
                        progress=getattr(ctx.session, "progress", 0) or 0,
                        data={"error": "Cancelled by user", "cancelled": True},
                    )
                    return
                
                total_cmds = len(commands)

                # ── Pre-build bulk rows + run ONE bulk_create_commands per Agg ──
                # FR-001 (spec 018): per-Aggregate batching; same trade-off as
                # events phase — preserves streaming UX while still dropping
                # N→1 Neo4j round-trips within an Aggregate's commands.
                bulk_rows: list[dict[str, Any]] = []
                for cmd in commands:
                    cn = cmd.get("name") if isinstance(cmd, dict) else getattr(cmd, "name", "")
                    if not cn:
                        continue
                    cdn = cmd.get("displayName") if isinstance(cmd, dict) else getattr(cmd, "displayName", None)
                    bulk_rows.append(
                        {
                            "name": cn,
                            "aggregate_id": agg.get("id") if isinstance(agg, dict) else getattr(agg, "id", None),
                            "actor": cmd.get("actor") if isinstance(cmd, dict) else getattr(cmd, "actor", "user"),
                            "category": cmd.get("category") if isinstance(cmd, dict) else getattr(cmd, "category", None),
                            "input_schema": cmd.get("inputSchema") if isinstance(cmd, dict) else getattr(cmd, "inputSchema", None),
                            "display_name": cdn or cn,
                            "description": cmd.get("description") if isinstance(cmd, dict) else getattr(cmd, "description", None),
                            "user_story_ids": (cmd.get("user_story_ids") if isinstance(cmd, dict) else getattr(cmd, "user_story_ids", [])) or [],
                        }
                    )
                from api.features.ingestion.suspend_gate import session_call_slot
                try:
                    async with session_call_slot(ctx.session):
                        bulk_results_list = await asyncio.to_thread(
                            ctx.client.bulk_create_commands,
                            bulk_rows,
                            session_id=ctx.session.id,
                            phase="extracting_commands",
                        )
                except Exception as exc:  # noqa: BLE001
                    SmartLogger.log(
                        "ERROR",
                        f"bulk_create_commands failed: {exc}",
                        category="ingestion.batch.command.flush_failed",
                        params={"session_id": ctx.session.id, "rowCount": len(bulk_rows), "error": str(exc)},
                    )
                    bulk_results_list = []
                ctx._bulk_cmd_results = {  # type: ignore[attr-defined]
                    (row["aggregate_id"], row["name"]): dict(res)
                    for row, res in zip(bulk_rows, bulk_results_list)
                    if res.get("ok") and res.get("id")
                }

                tasks = []
                for cmd_idx, cmd in enumerate(commands):
                    tasks.append(_create_command_with_links(cmd, cmd_idx, total_cmds, agg, ctx))

                results = await asyncio.gather(*tasks, return_exceptions=True)
                
                # Process results and yield progress events
                created_count = 0
                for cmd_idx, result in enumerate(results):
                    # Check cancellation during result processing
                    if getattr(ctx.session, "is_cancelled", False):
                        yield ProgressEvent(
                            phase=IngestionPhase.ERROR,
                            message="❌ 생성이 중단되었습니다",
                            progress=getattr(ctx.session, "progress", 0) or 0,
                            data={"error": "Cancelled by user", "cancelled": True},
                        )
                        return
                    
                    if isinstance(result, Exception):
                        SmartLogger.log(
                            "ERROR",
                            f"Command creation exception: {result}",
                            category="ingestion.neo4j.command.create.error",
                            params={"session_id": ctx.session.id, "command_index": cmd_idx + 1, "error": str(result)}
                        )
                        continue
                    
                    created_cmd_data, error = result
                    if error:
                        SmartLogger.log(
                            "ERROR",
                            f"Command creation failed: {error}",
                            category="ingestion.workflow.commands.skip",
                            params={"session_id": ctx.session.id, "command_index": cmd_idx + 1, "error": error}
                        )
                        continue
                    
                    if created_cmd_data:
                        created_count += 1
                        created_cmd = created_cmd_data["command"]
                        cmd = created_cmd_data["cmd"]

                        # Handle both dict and object formats
                        cmd_name = cmd.get("name") if isinstance(cmd, dict) else getattr(cmd, "name", "")
                        cmd_actor = cmd.get("actor") if isinstance(cmd, dict) else getattr(cmd, "actor", "user")
                        cmd_emits = cmd.get("emits_event_names") if isinstance(cmd, dict) else getattr(cmd, "emits_event_names", [])
                        cmd_display = cmd.get("displayName") if isinstance(cmd, dict) else getattr(cmd, "displayName", cmd_name)

                        # EMITS된 Event의 sequence를 가져와서 Command 배치에 사용
                        cmd_sequence = None
                        if cmd_emits:
                            try:
                                with ctx.client.session() as _s:
                                    _r = _s.run(
                                        "MATCH (evt:Event {name: $name}) RETURN evt.sequence AS seq LIMIT 1",
                                        name=cmd_emits[0],
                                    ).single()
                                    if _r and _r["seq"] is not None:
                                        cmd_sequence = int(_r["seq"])
                            except Exception:
                                logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)

                        yield ProgressEvent(
                            phase=IngestionPhase.EXTRACTING_COMMANDS,
                            message=f"Command 생성: {cmd_name} ({created_count}/{total_cmds})",
                            progress=65,
                            data={
                                "type": "Command",
                                "object": {
                                    "id": created_cmd.get("id"),
                                    "name": cmd_name,
                                    "displayName": cmd_display,
                                    "type": "Command",
                                    "parentId": agg_id,
                                    "bcId": bc_id,
                                    "actor": cmd_actor,
                                    "sequence": cmd_sequence,
                                    "emitsEventNames": cmd_emits or [],
                                },
                            },
                        )

    # ── Cross-Aggregate Command 중복 병합 (Hard Defense) ────────────────
    # 동일 이름의 Command가 여러 Aggregate에 존재하면,
    # US가 더 많이 연결된 쪽을 유지하고, 나머지의 US를 유지 쪽으로 이관 후 삭제.
    cmd_name_to_aggs: dict[str, list[tuple[str, dict]]] = {}  # cmd_name → [(agg_id, cmd_dict)]
    for agg_id, cmds in all_commands.items():
        for cmd in cmds:
            cmd_name = cmd.get("name") if isinstance(cmd, dict) else getattr(cmd, "name", "")
            if cmd_name:
                if cmd_name not in cmd_name_to_aggs:
                    cmd_name_to_aggs[cmd_name] = []
                cmd_name_to_aggs[cmd_name].append((agg_id, cmd))

    merged_cmds: list[str] = []
    for cmd_name, agg_entries in cmd_name_to_aggs.items():
        if len(agg_entries) <= 1:
            continue
        def _us_count(entry: tuple[str, dict]) -> int:
            _agg_id, cmd = entry
            us_ids = cmd.get("user_story_ids") if isinstance(cmd, dict) else getattr(cmd, "user_story_ids", None)
            return len(us_ids) if us_ids else 0

        sorted_entries = sorted(agg_entries, key=_us_count, reverse=True)
        keep_agg_id, keep_cmd = sorted_entries[0]
        keep_cmd_id = keep_cmd.get("id") if isinstance(keep_cmd, dict) else getattr(keep_cmd, "id", None)

        for agg_id, cmd in sorted_entries[1:]:
            cmd_id = cmd.get("id") if isinstance(cmd, dict) else getattr(cmd, "id", None)
            if not cmd_id:
                continue
            # 1) 흡수 Command의 US를 유지 Command로 이관 (Neo4j)
            try:
                with ctx.client.session() as merge_session:
                    merge_session.run(
                        """
                        MATCH (us:UserStory)-[r:IMPLEMENTS]->(old_cmd:Command {id: $old_id})
                        MATCH (new_cmd:Command {id: $new_id})
                        MERGE (us)-[:IMPLEMENTS]->(new_cmd)
                        DELETE r
                        """,
                        old_id=cmd_id,
                        new_id=keep_cmd_id,
                    )
                    # 흡수 Command + 하위 Event/Property 삭제
                    merge_session.run(
                        """
                        MATCH (cmd:Command {id: $id})
                        OPTIONAL MATCH (cmd)-[:EMITS]->(evt:Event)
                        OPTIONAL MATCH (cmd)-[:HAS_PROPERTY]->(cmd_prop:Property)
                        OPTIONAL MATCH (evt)-[:HAS_PROPERTY]->(evt_prop:Property)
                        DETACH DELETE evt_prop, cmd_prop, evt, cmd
                        """,
                        id=cmd_id,
                    )
            except Exception as e:
                SmartLogger.log(
                    "WARN",
                    f"Failed to merge duplicate Command {cmd_name} (id={cmd_id}): {e}",
                    category="ingestion.workflow.commands.dedup_merge_error",
                    params={"session_id": ctx.session.id, "cmd_name": cmd_name, "cmd_id": cmd_id, "error": str(e)},
                )
                continue

            # 2) ctx에서 제거
            if agg_id in all_commands:
                all_commands[agg_id] = [
                    c for c in all_commands[agg_id]
                    if (c.get("id") if isinstance(c, dict) else getattr(c, "id", None)) != cmd_id
                ]
            merged_cmds.append(f"{cmd_name}(agg={agg_id} → agg={keep_agg_id})")

            SmartLogger.log(
                "INFO",
                f"Merged duplicate Command: {cmd_name} from agg={agg_id} into agg={keep_agg_id}",
                category="ingestion.workflow.commands.cross_agg_merge",
                params={
                    "session_id": ctx.session.id,
                    "cmd_name": cmd_name,
                    "absorbed_agg_id": agg_id,
                    "kept_agg_id": keep_agg_id,
                },
            )

    if merged_cmds:
        SmartLogger.log(
            "INFO",
            f"Cross-aggregate Command merge: merged {len(merged_cmds)} duplicates",
            category="ingestion.workflow.commands.cross_agg_merge_summary",
            params={"session_id": ctx.session.id, "merged": merged_cmds},
        )
    # ── End Cross-Aggregate Command 중복 병합 ─────────────────────────

    ctx.commands_by_agg = all_commands

    # Build events_by_agg from Aggregate-HAS_COMMAND-Command-EMITS-Event chain.
    # Properties phase needs evt.key to MERGE (Event)-[:HAS_PROPERTY]->(Property);
    # without this populate the Event side stays empty and downstream GWT then-
    # FieldValues end up {} (LLM gets "No properties available").
    events_by_agg: dict[str, list[dict[str, Any]]] = {}
    try:
        with ctx.client.session() as _sess:
            for agg_id in all_commands.keys():
                rows = _sess.run(
                    """
                    MATCH (a:Aggregate {id: $agg_id})-[:HAS_COMMAND]->(:Command)-[:EMITS]->(e:Event)
                    WITH DISTINCT e
                    RETURN e {.id, .key, .name, .displayName, .version, .schema, .payload, .description, .sequence} AS evt
                    ORDER BY e.name
                    """,
                    agg_id=agg_id,
                ).data()
                merged: list[dict[str, Any]] = []
                seen: set[str] = set()
                for row in rows:
                    evt = row["evt"]
                    eid = evt.get("id") if isinstance(evt, dict) else None
                    if eid and eid not in seen:
                        seen.add(eid)
                        merged.append(dict(evt))
                if merged:
                    events_by_agg[agg_id] = merged
    except Exception as _e:
        SmartLogger.log(
            "WARNING",
            f"Failed to build events_by_agg from Neo4j: {_e}",
            category="ingestion.workflow.commands.events_by_agg",
            params={"session_id": ctx.session.id},
        )
    ctx.events_by_agg = events_by_agg
    SmartLogger.log(
        "INFO",
        f"events_by_agg built: {len(events_by_agg)} aggs / "
        f"{sum(len(v) for v in events_by_agg.values())} events",
        category="ingestion.workflow.commands.events_by_agg",
        params={
            "session_id": ctx.session.id,
            "aggs_with_events": len(events_by_agg),
            "total_events": sum(len(v) for v in events_by_agg.values()),
        },
    )


