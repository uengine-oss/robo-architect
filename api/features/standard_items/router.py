"""표준항목 검색 · 확정 API — 속성 표의 배지 · 검색 팝업이 쓴다(2026-11-30).

    GET  /api/standard-items/search?q=주문일          공급원 그대로 조회 + 이 이름 기준 점수
    POST /api/standard-items/apply   {propertyId, standardId, standardName, applyDisplayName}
    POST /api/standard-items/revert  {propertyId}     확정 전 표준 칸 · 표시 이름으로 되돌린다

공급원이 꺼져 있으면(`ROBO_STANDARD_MCP_URL` 비어 있음) 셋 다 404 — 화면도 `/api/features` 의
`standardItems: false` 를 보고 배지 · 팝업을 숨긴다(안 정한 기능은 숨김 원칙).

확정은 **조회된 표준만** 받는다. 화면이 보낸 이름 · ID 로 공급원을 다시 물어 같은 ID 가 있을 때만
쓴다(지어내지 않는다 — matching.py 와 같은 원칙). 이번 판은 그 속성 하나만 바꾼다. 그 속성을 쓰거나
참조하는 곳까지 따라 바꾸는 것(전파)은 다음 단계 — `2026-11-27/다음-작업-표준항목-매핑.md` C.

Property 노드 칸(그래프 쿼리는 AGE 게이트웨이에서도 도는 꼴로만):
  standardMatch='confirmed' · 표준 칸 · standardConfirmedBy · standardConfirmedAt
  standardPrevJson    확정 직전 표준 칸 · displayName — revert 가 쓴다
  originalDisplayName 처음 확정할 때의 표시 이름(한 번만 적는다)
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from api.features.accounts.guard import current_uid
from api.features.standard_items.annotate import _search_forms, get_standard_provider
from api.features.standard_items.contracts import StandardItem, now_iso
from api.features.standard_items.matching import CONFIRMED, item_json, rank
from api.platform.neo4j import get_session
from api.platform.observability.smart_logger import SmartLogger

router = APIRouter(tags=["standard-items"])

_STD_FIELDS = (
    "standardMatch", "standardId", "standardName", "standardValueType", "standardDataLength",
    "standardDecimalLength", "standardCodeItem", "standardScore", "standardNote", "standardSource",
    "standardCheckedAt",
)


def _provider_or_404():
    p = get_standard_provider()
    if p is None:
        raise HTTPException(status_code=404, detail="이 서버에서는 표준항목 기능을 쓰지 않습니다.")
    return p


async def _lookup(provider, q: str):
    forms = _search_forms(q)
    search_many = getattr(provider, "search_many", None)
    raw = await search_many(forms) if search_many else {f: await provider.search(f) for f in forms}
    items: list[StandardItem] = []
    seen: set[tuple] = set()
    error = None
    for f in forms:
        lk = raw.get(f)
        if lk is None:
            continue
        if lk.error:
            error = error or lk.error
            continue
        for it in lk.items:
            key = (it.standard_korean_name, it.standard_english_id)
            if key not in seen:
                seen.add(key)
                items.append(it)
    return tuple(items), (None if items else error)


@router.get("/api/standard-items/search")
async def search_standard_items(q: str, request: Request) -> dict[str, Any]:
    current_uid(request)
    provider = _provider_or_404()
    q = (q or "").strip()
    if not q:
        raise HTTPException(status_code=400, detail="검색어가 필요합니다.")
    items, error = await _lookup(provider, q)
    return {
        "query": q,
        "source": provider.source,
        "error": error,
        "items": [item_json(it, sc) for it, sc in rank(q, items)],
    }


class ApplyBody(BaseModel):
    propertyId: str
    standardId: str
    standardName: str
    applyDisplayName: bool = True


class RevertBody(BaseModel):
    propertyId: str


def _read_property(session, pid: str) -> dict[str, Any]:
    rec = session.run(
        "MATCH (p:Property {id: $id}) RETURN p.displayName AS displayName, p.name AS name, "
        "p.originalDisplayName AS originalDisplayName, p.standardPrevJson AS prev, "
        + ", ".join(f"p.{f} AS {f}" for f in _STD_FIELDS),
        id=pid,
    ).single()
    if rec is None:
        raise HTTPException(status_code=404, detail="속성을 찾지 못했습니다.")
    return dict(rec)


# 그래프 저장소가 bolt 번역기라 `$v.칸` 지도 접근 · `SET p += map` 대신 칸마다 매개변수로 넘긴다.
_SET_STD = ", ".join(f"p.{f} = ${f}" for f in _STD_FIELDS)


@router.post("/api/standard-items/apply")
async def apply_standard_item(body: ApplyBody, request: Request) -> dict[str, Any]:
    uid = current_uid(request)
    provider = _provider_or_404()
    # 이름과 ID 둘 다로 다시 묻는다 — 도구가 "표준항목명 또는 표준항목ID" 로 찾는다.
    items, error = await _lookup(provider, body.standardName)
    chosen = next((it for it in items if (it.standard_english_id or "") == body.standardId.strip()), None)
    if chosen is None and body.standardId.strip():
        items2, error2 = await _lookup(provider, body.standardId.strip())
        chosen = next((it for it in items2 if (it.standard_english_id or "") == body.standardId.strip()), None)
        error = error or error2
    if chosen is None:
        raise HTTPException(
            status_code=409 if error else 400,
            detail=f"표준을 다시 찾지 못했습니다({error})" if error else "그 표준이 조회되지 않습니다 — 다시 검색해 고르세요.",
        )

    with get_session() as session:
        cur = _read_property(session, body.propertyId)
        prev = {k: cur.get(k) for k in _STD_FIELDS}
        prev["displayName"] = cur.get("displayName")
        new_display = chosen.standard_korean_name if body.applyDisplayName else cur.get("displayName")
        v = {
            "standardMatch": CONFIRMED,
            "standardId": chosen.standard_english_id,
            "standardName": chosen.standard_korean_name,
            "standardValueType": chosen.value_type,
            "standardDataLength": chosen.data_length,
            "standardDecimalLength": chosen.decimal_length,
            "standardCodeItem": chosen.code_item,
            "standardScore": None,
            "standardNote": f"사람이 확정({uid})",
            "standardSource": provider.source,
            "standardCheckedAt": now_iso(),
        }
        session.run(
            "MATCH (p:Property {id: $id}) SET " + _SET_STD + ", "
            "p.standardConfirmedBy = $uid, p.standardConfirmedAt = $at, p.standardPrevJson = $prev, "
            "p.originalDisplayName = coalesce(p.originalDisplayName, p.displayName), "
            "p.displayName = $display, p.updatedAt = datetime()",
            id=body.propertyId, **v, uid=uid, at=v["standardCheckedAt"],
            prev=json.dumps(prev, ensure_ascii=False), display=new_display,
        )
        out = _read_property(session, body.propertyId)
    SmartLogger.log(
        "INFO", "Standard item confirmed", category="standard_items.apply",
        params={"property": body.propertyId, "standardId": chosen.standard_english_id, "by": uid,
                "displayName": {"before": cur.get("displayName"), "after": new_display}},
    )
    return {"property": {"id": body.propertyId, **out}}


@router.post("/api/standard-items/revert")
async def revert_standard_item(body: RevertBody, request: Request) -> dict[str, Any]:
    uid = current_uid(request)
    _provider_or_404()
    with get_session() as session:
        cur = _read_property(session, body.propertyId)
        if cur.get("standardMatch") != CONFIRMED or not cur.get("prev"):
            raise HTTPException(status_code=409, detail="확정한 표준이 아니라 되돌릴 것이 없습니다.")
        prev = json.loads(cur["prev"])
        v = {k: prev.get(k) for k in _STD_FIELDS}
        session.run(
            "MATCH (p:Property {id: $id}) SET " + _SET_STD + ", "
            "p.standardConfirmedBy = null, p.standardConfirmedAt = null, p.standardPrevJson = null, "
            "p.displayName = $display, p.updatedAt = datetime()",
            id=body.propertyId, **v, display=prev.get("displayName"),
        )
        out = _read_property(session, body.propertyId)
    SmartLogger.log("INFO", "Standard item reverted", category="standard_items.revert",
                    params={"property": body.propertyId, "by": uid})
    return {"property": {"id": body.propertyId, **out}}
