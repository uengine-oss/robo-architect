"""마법사 단계 엔진 — 단계 산출물(마크다운 + 그래프 변경안) 생성 (035 — US1/US2/US4).

신규 생성기가 아니라 단계 진행·HITL 제안 생성기다. in-process는 get_llm,
claude-ide는 로컬 claude CLI(child_story_generation 패턴, 실패 시 in-process 폴백).
LLM/키가 없어도 답변 기반의 결정적 폴백 제안을 만들어 마법사가 끊기지 않게 한다.
"""

from __future__ import annotations

import json
import uuid

from api.features.requirements.ddd_wizard.step_prompts import STEP_QUESTIONS
from api.features.requirements.requirements_contracts import (
    GraphChangePreview,
    WizardProposal,
)
from api.platform.observability.smart_logger import SmartLogger
from api.platform.llm_messages import build_system_message

_SYSTEM = (
    "You are a DDD facilitator running the ddd-crew 8-step modelling process. "
    "Given a step and the user's answers/document, produce (1) a concise Korean "
    "markdown artifact for that step, and (2) a list of proposed graph changes. "
    "Graph mapping: Epic=BoundedContext, Feature=Feature, UserStory=UserStory, "
    "domain events=Event, aggregates=Aggregate, commands=Command. Only propose "
    "changes that map to these node types — never invent node labels. Return ONLY "
    'JSON: {"artifact":"<markdown>","changes":[{"action":"create|update",'
    '"targetType":"BoundedContext|Feature|UserStory|Aggregate|Event","label":"...",'
    '"after":{...}}]}.\n'
    "Linking rules (use the [기존 BoundedContext] list given below to fill ids):\n"
    "- BoundedContext create: after.name = subdomain name (non-empty).\n"
    "- Feature create: after.name + after.boundedContextId (or after.boundedContextName).\n"
    "- UserStory create: after.action filled + after.boundedContextId/Name.\n"
    "- Aggregate create: after.name + after.boundedContextId/Name.\n"
    "- Command create: after.name + after.boundedContextId/Name + after.aggregateName "
    "(the aggregate that handles it).\n"
    "- Event create: after.name + after.boundedContextId/Name + after.aggregateName "
    "(the aggregate it belongs to); optional after.commandName. An Event is always "
    "emitted by a Command of an Aggregate, so name that aggregate.\n"
    "- Strategize step (Core/Supporting/Generic): for EACH bounded context you "
    "classify you MUST emit a BoundedContext UPDATE change. Put the classification "
    'in after.classification EXACTLY as one of "Core" | "Supporting" | "Generic" — '
    "NOT only in the markdown artifact. Set targetId to the BC id from the [기존 "
    "BoundedContext] list (or after.boundedContextName to its name) so it resolves. "
    'Example: {"action":"update","targetType":"BoundedContext","targetId":"<bc-id>",'
    '"label":"배달관리 → Core","after":{"classification":"Core"}}. Do NOT create a '
    "new BoundedContext for classification.\n"
    "Reference EXISTING bounded contexts by their real id when linking or updating."
)


def _existing_bcs() -> list[dict]:
    """신규 요소를 실제 BC에 연결할 수 있도록 기존 BC(id,name)를 LLM에 제공."""
    try:
        from api.platform.neo4j import get_session

        with get_session() as session:
            return [
                {"id": r["id"], "name": r["name"]}
                for r in session.run(
                    "MATCH (bc:BoundedContext) RETURN bc.id AS id, bc.name AS name"
                )
            ]
    except Exception:  # noqa: BLE001 — context is best-effort
        return []


def _user_prompt(step_key: str, answers: dict, document: str | None) -> str:
    qs = STEP_QUESTIONS.get(step_key, [])
    lines = [f"단계: {step_key}", "질문:"]
    lines += [f"- {q}" for q in qs]
    bcs = _existing_bcs()
    if bcs:
        lines.append("\n[기존 BoundedContext] (연결 시 이 id 사용)")
        lines += [f"- id={b['id']} | {b['name']}" for b in bcs]
    if answers:
        lines.append("\n사용자 답변:")
        for k, v in answers.items():
            lines.append(f"- {k}: {v}")
    if document:
        lines.append(f"\n붙여넣은 문서:\n{document[:4000]}")
    lines.append("\n이 단계의 산출물과 그래프 변경안을 만들어 주세요.")
    return "\n".join(lines)


def _parse(raw: str) -> tuple[str, list[dict]]:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        txt = txt.strip("`")
        nl = txt.find("\n")
        if nl != -1:
            txt = txt[nl + 1 :]
    data = json.loads(txt)
    return data.get("artifact", ""), list(data.get("changes") or [])


def _via_claude(step_key: str, answers: dict, document: str | None) -> tuple[str, list[dict]]:
    import shutil
    import subprocess  # nosec B404 # 인자 목록 실행만 쓴다(shell=True 없음)

    full = _SYSTEM + "\n\n" + _user_prompt(step_key, answers, document)
    proc = subprocess.run(
        [shutil.which("claude") or "claude", "--print", "--output-format", "json", full],
        capture_output=True,
        text=True,
        timeout=180,
    )  # nosec B603 # 인자 목록 실행(shell 미사용) · 실행 파일은 절대 경로 · 사용자 값은 인자 하나로만 전달
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "claude failed")[:200])
    envelope = json.loads(proc.stdout)
    return _parse(envelope.get("result", ""))


def _fallback(step_key: str, answers: dict, document: str | None) -> tuple[str, list[dict]]:
    """LLM 불가 시 답변을 그대로 정리한 결정적 산출물."""
    qs = STEP_QUESTIONS.get(step_key, [])
    body = [f"# {step_key} 산출물 (초안)", ""]
    for q in qs:
        body.append(f"- **{q}**")
    if answers:
        body.append("\n## 답변 요약")
        for k, v in answers.items():
            body.append(f"- {k}: {v}")
    if document:
        body.append("\n## 입력 문서 발췌")
        body.append(document[:1000])
    changes: list[dict] = []
    # decompose 단계: 답변에서 서브도메인 이름이 오면 BC create 제안.
    if step_key == "decompose":
        for name in (answers.get("subdomains") or "").split(","):
            name = name.strip()
            if name:
                changes.append(
                    {"action": "create", "targetType": "BoundedContext",
                     "label": f"BoundedContext '{name}' 생성", "after": {"name": name}}
                )
    return "\n".join(body), changes


def generate_step(
    step_key: str, answers: dict, document: str | None, *, engine: str = "in-process"
) -> WizardProposal:
    """단계 산출물 + 그래프 변경안을 만든다."""
    artifact, changes = "", []
    engine_used = "claude-ide"
    reason: str | None = None
    if engine == "claude-ide":
        try:
            artifact, changes = _via_claude(step_key, answers, document)
            if not artifact:
                reason = "로컬 claude 가 산출물을 내지 않았습니다"
        except Exception as exc:  # noqa: BLE001
            reason = f"로컬 claude 실행 실패: {str(exc)[:160]}"
            SmartLogger.log(
                "WARN", "Claude IDE step generation failed; falling back.",
                category="requirements.ddd_wizard.generate",
                params={"error": str(exc), "step": step_key},
            )
    if not artifact:
        engine_used = "in-process"
        try:
            from langchain_core.messages import HumanMessage

            from api.features.ingestion.ingestion_llm_runtime import get_llm

            resp = get_llm().invoke(
                [build_system_message(_SYSTEM),
                 HumanMessage(content=_user_prompt(step_key, answers, document))]
            )
            artifact, changes = _parse(getattr(resp, "content", "") or "")
        except Exception as exc:  # noqa: BLE001 — degrade to deterministic fallback
            SmartLogger.log(
                "WARN", "In-process step generation failed; using deterministic fallback.",
                category="requirements.ddd_wizard.generate",
                params={"error": str(exc), "step": step_key},
            )
            engine_used = "deterministic"
            tail = f"in-process LLM 실패: {str(exc)[:160]}"
            reason = f"{reason} → {tail}" if reason else tail
            artifact, changes = _fallback(step_key, answers, document)

    previews = []
    for c in changes:
        target_type = c.get("targetType") or "BoundedContext"
        after = c.get("after") or {}
        # LLM이 name을 다른 키(displayName/title/name 누락)로 줄 수 있어 정규화한다.
        if target_type == "BoundedContext" and not (after.get("name") or "").strip():
            derived = (after.get("displayName") or after.get("title")
                       or after.get("boundedContext") or after.get("subdomain") or "").strip()
            if not derived:
                # label "… 'X' …" 또는 label 자체에서 이름을 추출(따옴표 안 우선).
                label = c.get("label") or ""
                import re as _re

                m = _re.search(r"['\"“”]([^'\"“”]+)['\"“”]", label)
                derived = (m.group(1).strip() if m else label.strip())
            if not derived:
                continue  # 이름을 끝내 못 얻으면 변경안에서 제외(빈 BC 생성 방지)
            after = {**after, "name": derived}
        previews.append(
            GraphChangePreview(
                changeId=str(uuid.uuid4()),
                action=(c.get("action") or "create"),
                targetType=target_type,
                targetId=c.get("targetId"),
                label=c.get("label") or "",
                before=c.get("before") or {},
                after=after,
            )
        )
    return WizardProposal(
        stepKey=step_key, artifactMarkdown=artifact, graphChanges=previews,
        engineRequested=engine, engineUsed=engine_used, engineFallbackReason=reason,
    )
