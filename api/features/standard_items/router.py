"""표준항목 검색 · 확정 API — 속성 표의 배지 · 검색 팝업이 쓴다(2026-11-30).

    GET  /api/standard-items/search?q=주문일          공급원 그대로 조회 + 이 이름 기준 점수
    POST /api/standard-items/propagation {propertyId, standardId}   같이 바꿀 속성 미리 보기(propagation.py)
    POST /api/standard-items/apply   {propertyId, standardId, standardName, applyDisplayName, propagateTo[]}
                                     그 속성 + 고른 속성을 **한 트랜잭션**으로 확정(묶음 id 를 남긴다)
    POST /api/standard-items/revert  {propertyId}     확정 전으로 — 묶음이면 묶음째

공급원이 꺼져 있으면(`ROBO_STANDARD_MCP_URL` 비어 있음) 모두 404 — 화면도 `/api/features` 의
`standardItems: false` 를 보고 배지 · 팝업을 숨긴다(안 정한 기능은 숨김 원칙).

확정은 **조회된 표준만** 받는다. 화면이 보낸 이름 · ID 로 공급원을 다시 물어 같은 ID 가 있을 때만
쓴다(지어내지 않는다 — matching.py 와 같은 원칙). 그 속성을 참조하거나 같은 값을 담는 속성은 미리 보기로
보여 주고, 사람이 고른 것만 같이 바꾼다(전파 — propagation.py). 확정하면 영문 name 도 표준 ID 로 바꾸고
(ROBO_STANDARD_RENAME=0 이면 안 바꿈) FK 힌트 · GWT 예시 키를 같이 고친다. 같은 요소에 그 name 이 있으면 409.

Property 노드 칸(그래프 쿼리는 AGE 게이트웨이에서도 도는 꼴로만):
  standardMatch='confirmed' · 표준 칸 · standardConfirmedBy(사번 · 자동이면 'auto') · standardConfirmedAt
  standardPrevJson    확정 직전 칸 전부(앞 확정의 되돌릴 자리까지) — revert 가 쓴다, 겹겹이 되돌릴 수 있다
  standardBatchId     전파로 같이 바뀐 묶음 · standardPropagatedFrom  그 묶음을 일으킨 속성
  originalDisplayName 처음 확정할 때의 표시 이름(한 번만 적는다)
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from api.features.accounts.guard import current_uid
from api.features.standard_items.annotate import get_standard_provider, lookup_keywords
from api.features.standard_items.contracts import StandardItem, now_iso
from api.features.standard_items.matching import CONFIRMED, STD_FIELDS, item_json, rank, rename_enabled, retyped_for
from api.features.standard_items.propagation import (
    NameConflict,
    find_targets,
    preselect,
    rename_gwt_in_family,
    rename_property,
)
from api.platform.neo4j import get_session
from api.platform.observability.smart_logger import SmartLogger

router = APIRouter(tags=["standard-items"])

_STD_FIELDS = STD_FIELDS
# 되돌릴 자리에 같이 남기는 칸 — 앞 확정(자동 확정 · 앞 묶음)까지 겹겹이 되돌릴 수 있게
_PREV_EXTRA = ("standardConfirmedBy", "standardConfirmedAt", "standardPrevJson", "standardBatchId",
               "standardPropagatedFrom")
_ALL = _STD_FIELDS + _PREV_EXTRA


def _provider_or_404():
    p = get_standard_provider()
    if p is None:
        raise HTTPException(status_code=404, detail="이 서버에서는 표준항목 기능을 쓰지 않습니다.")
    return p


async def _lookup(provider, q: str):
    """(항목들, 오류, 넓혀 물은 말들) — 자동 붙이기와 같은 길(lookup_keywords)로 묻는다."""
    lk, widened = (await lookup_keywords(provider, [q]))[q]
    return lk.items, (None if lk.items else lk.error), widened


@router.get("/api/standard-items/search")
async def search_standard_items(q: str, request: Request) -> dict[str, Any]:
    current_uid(request)
    provider = _provider_or_404()
    q = (q or "").strip()
    if not q:
        raise HTTPException(status_code=400, detail="검색어가 필요합니다.")
    items, error, widened = await _lookup(provider, q)
    return {
        "query": q,
        "source": provider.source,
        "error": error,
        "widened": widened,
        "items": [item_json(it, sc) for it, sc in rank(q, items)],
    }


class ApplyBody(BaseModel):
    propertyId: str
    standardId: str
    standardName: str
    applyDisplayName: bool = True
    propagateTo: list[str] = []


class RevertBody(BaseModel):
    propertyId: str


class PreviewBody(BaseModel):
    propertyId: str
    standardId: str | None = None


_READ_COLS = (
    "p.id AS id, p.displayName AS displayName, p.name AS name, p.type AS type, p.parentType AS parentType, "
    "p.parentId AS parentId, p.originalDisplayName AS originalDisplayName, p.originalName AS originalName, "
    "p.standardPrevJson AS prev, "
    + ", ".join(f"p.{f} AS {f}" for f in _ALL if f != "standardPrevJson")
)


def _read_property(session, pid: str) -> dict[str, Any]:
    rec = session.run(f"MATCH (p:Property {{id: $id}}) RETURN {_READ_COLS}", id=pid).single()
    if rec is None:
        raise HTTPException(status_code=404, detail="속성을 찾지 못했습니다.")
    return dict(rec)


def _public(cur: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in cur.items() if k != "prev"}


# 그래프 저장소가 bolt 번역기라 `$v.칸` 지도 접근 · `SET p += map` 대신 칸마다 매개변수로 넘긴다.
_SET_ALL = ", ".join(f"p.{f} = ${f}" for f in _ALL)


def _confirm_one(tx, pid: str, chosen: StandardItem, *, uid: str, source: str, at: str, apply_display: bool,
                 batch: str | None, from_id: str | None, note: str) -> dict[str, Any]:
    cur = _read_property(tx, pid)
    prev = {k: cur.get(k) for k in _ALL if k != "standardPrevJson"}
    prev["standardPrevJson"] = cur.get("prev")
    prev["displayName"] = cur.get("displayName")
    prev["name"] = cur.get("name")
    prev["type"] = cur.get("type")
    v = {
        "standardMatch": CONFIRMED,
        "standardId": chosen.standard_english_id,
        "standardName": chosen.standard_korean_name,
        "standardValueType": chosen.value_type,
        "standardDataLength": chosen.data_length,
        "standardDecimalLength": chosen.decimal_length,
        "standardCodeItem": chosen.code_item,
        "standardScore": None,
        "standardNote": note,
        "standardSource": source,
        "standardCheckedAt": at,
        "standardConfirmedBy": uid,
        "standardConfirmedAt": at,
        "standardPrevJson": json.dumps(prev, ensure_ascii=False),
        "standardBatchId": batch,
        "standardPropagatedFrom": from_id,
    }
    display = chosen.standard_korean_name if apply_display else cur.get("displayName")
    # 타입도 표준 값유형으로(2026-12-03 · 단순 매핑) — 기본 값 타입일 때만. 되돌리면 prev.type 으로.
    new_type = retyped_for(cur.get("type"), chosen.value_type, chosen.decimal_length, chosen.data_length, chosen.standard_korean_name)
    if new_type:
        tx.run("MATCH (p:Property {id: $id}) SET p.type = $t", id=pid, t=new_type)
    tx.run(
        "MATCH (p:Property {id: $id}) SET " + _SET_ALL + ", "
        "p.originalDisplayName = coalesce(p.originalDisplayName, p.displayName), "
        "p.displayName = $display, p.updatedAt = datetime()",
        id=pid, **v, display=display,
    )
    renamed = rename_property(tx, cur, chosen.standard_english_id) if rename_enabled() else None
    return {"before": cur.get("displayName"), "after": display, "rename": renamed,
            "typeBefore": cur.get("type"), "typeAfter": new_type or cur.get("type")}


def _revert_one(tx, pid: str) -> bool:
    cur = _read_property(tx, pid)
    if cur.get("standardMatch") != CONFIRMED or not cur.get("prev"):
        return False
    prev = json.loads(cur["prev"])
    if prev.get("name"):
        rename_property(tx, cur, prev["name"])
    v = {k: prev.get(k) for k in _ALL}
    if prev.get("type") and prev["type"] != cur.get("type"):   # 확정이 바꾼 타입을 되돌린다
        tx.run("MATCH (p:Property {id: $id}) SET p.type = $t", id=pid, t=prev["type"])
    tx.run(
        "MATCH (p:Property {id: $id}) SET " + _SET_ALL + ", p.displayName = $display, p.updatedAt = datetime()",
        id=pid, **v, display=prev.get("displayName"),
    )
    return True


def _sync_refs(tx, property_ids: list[str]) -> int:
    """바뀐 속성이 Aggregate 의 키면 그 Aggregate 를 가리키는 참조 VO 필드도 따라 바꾼다(references)."""
    from api.features.standard_items.references import sync_reference_vos

    rows = [dict(r) for r in tx.run(
        "MATCH (p:Property) WHERE p.id IN $ids AND p.parentType = 'Aggregate' AND p.isKey = true "
        "RETURN p.parentId AS pid", ids=list(property_ids))]
    parents = sorted({r["pid"] for r in rows if r.get("pid")})
    return sync_reference_vos(tx, parents) if parents else 0


def _in_tx(session, work):
    """한 트랜잭션 — 중간에 실패하면 아무것도 남기지 않는다."""
    tx = session.begin_transaction()
    try:
        result = work(tx)
        tx.commit()
        return result
    except NameConflict as e:
        tx.rollback()
        raise HTTPException(status_code=409, detail=str(e))
    except Exception:
        tx.rollback()
        raise
    finally:
        tx.close()


async def _resolve(provider, standard_id: str, standard_name: str) -> StandardItem:
    # 이름과 ID 둘 다로 다시 묻는다 — 도구가 "표준항목명 또는 표준항목ID" 로 찾는다.
    sid = standard_id.strip()
    items, error, _ = await _lookup(provider, standard_name)
    chosen = next((it for it in items if (it.standard_english_id or "") == sid), None)
    if chosen is None and sid:
        items2, error2, _ = await _lookup(provider, sid)
        chosen = next((it for it in items2 if (it.standard_english_id or "") == sid), None)
        error = error or error2
    if chosen is None:
        raise HTTPException(
            status_code=409 if error else 400,
            detail=f"표준을 다시 찾지 못했습니다({error})" if error else "그 표준이 조회되지 않습니다 — 다시 검색해 고르세요.",
        )
    return chosen


_TARGET_KEYS = ("id", "name", "displayName", "parentType", "parentId", "parentName", "reason",
                "standardMatch", "standardId", "standardConfirmedBy")


@router.post("/api/standard-items/propagation")
async def preview_propagation(body: PreviewBody, request: Request) -> dict[str, Any]:
    """확정하면 같이 바꿀 속성 — 찾기만 하고 아무것도 쓰지 않는다."""
    current_uid(request)
    _provider_or_404()
    with get_session() as session:
        prop = _read_property(session, body.propertyId)
        targets = find_targets(session, prop)
    return {
        "propertyId": body.propertyId,
        "targets": [{**{k: t.get(k) for k in _TARGET_KEYS}, "selected": preselect(t, body.standardId)} for t in targets],
    }


@router.post("/api/standard-items/apply")
async def apply_standard_item(body: ApplyBody, request: Request) -> dict[str, Any]:
    uid = current_uid(request)
    provider = _provider_or_404()
    chosen = await _resolve(provider, body.standardId, body.standardName)
    at = now_iso()
    wanted = list(dict.fromkeys(t for t in body.propagateTo if t and t != body.propertyId))
    batch = f"stdb_{uuid.uuid4().hex[:12]}" if wanted else None

    with get_session() as session:
        prop = _read_property(session, body.propertyId)
        if wanted:
            allowed = {t["id"] for t in find_targets(session, prop)}
            bad = [t for t in wanted if t not in allowed]
            if bad:
                raise HTTPException(status_code=400, detail=f"전파 대상이 아닌 속성이 {len(bad)}건 있습니다 — 미리 보기를 다시 여세요.")
        src_name = prop.get("displayName") or prop.get("name")

        def work(tx):
            changes = {body.propertyId: _confirm_one(
                tx, body.propertyId, chosen, uid=uid, source=provider.source, at=at,
                apply_display=body.applyDisplayName, batch=batch, from_id=None, note=f"사람이 확정({uid})",
            )}
            for t in wanted:
                changes[t] = _confirm_one(
                    tx, t, chosen, uid=uid, source=provider.source, at=at, apply_display=body.applyDisplayName,
                    batch=batch, from_id=body.propertyId, note=f"전파 — ‘{src_name}’ 확정을 따라({uid})",
                )
            changes["referenceFields"] = _sync_refs(tx, [body.propertyId, *wanted])
            return changes

        changes = _in_tx(session, work)
        out = _read_property(session, body.propertyId)
        others = [_public(_read_property(session, t)) for t in wanted]
    SmartLogger.log(
        "INFO", "Standard item confirmed", category="standard_items.apply",
        params={"property": body.propertyId, "standardId": chosen.standard_english_id, "by": uid,
                "batch": batch, "propagated": len(wanted), "changes": changes},
    )
    return {"property": _public(out), "propagated": others, "batchId": batch}


@router.post("/api/standard-items/revert")
async def revert_standard_item(body: RevertBody, request: Request) -> dict[str, Any]:
    uid = current_uid(request)
    _provider_or_404()
    with get_session() as session:
        cur = _read_property(session, body.propertyId)
        if cur.get("standardMatch") != CONFIRMED or not cur.get("prev"):
            raise HTTPException(status_code=409, detail="확정한 표준이 아니라 되돌릴 것이 없습니다.")
        batch = cur.get("standardBatchId")
        ids = [body.propertyId]
        if batch:
            ids += sorted(
                r["id"] for r in session.run("MATCH (p:Property {standardBatchId: $b}) RETURN p.id AS id", b=batch)
                if r["id"] != body.propertyId
            )
        def work(tx):
            got = [pid for pid in ids if _revert_one(tx, pid)]
            _sync_refs(tx, got)
            return got

        done = _in_tx(session, work)
        out = _read_property(session, body.propertyId)
        others = [_public(_read_property(session, t)) for t in done if t != body.propertyId]
    SmartLogger.log("INFO", "Standard item reverted", category="standard_items.revert",
                    params={"property": body.propertyId, "by": uid, "batch": batch, "reverted": len(done)})
    return {"property": _public(out), "propagated": others, "batchId": batch}


# ── enum · VO 필드(Aggregate 안 JSON) — 2026-12-01 ─────────────────────────────────────────────
class EmbeddedBody(BaseModel):
    aggregateId: str
    kind: str                      # "enum" | "vo" | "voField"
    enumName: str | None = None
    voName: str | None = None
    fieldName: str | None = None
    standardId: str | None = None
    standardName: str | None = None
    applyDisplayName: bool = True


def _agg_family(tx, agg_id: str) -> list[str]:
    ids = {agg_id}
    for q in (
        "MATCH (a:Aggregate {id: $id})-[:HAS_COMMAND]->(c:Command) RETURN c.id AS id",
        "MATCH (a:Aggregate {id: $id})-[:HAS_COMMAND]->(c:Command)-[:EMITS]->(e:Event) RETURN e.id AS id",
    ):
        ids |= {r["id"] for r in tx.run(q, id=agg_id) if r["id"]}
    return sorted(ids)


def _retype(tx, agg_id: str, old: str, new: str) -> int:
    """enum · VO 이름이 바뀌면 그것을 타입으로 쓰는 속성(같은 Aggregate · 그 Command · 그 Event)도.

    `X` 그대로와 목록 꼴(`List<X>` · `X[]`)까지 — VO 는 목록으로 자주 쓴다(주문 상품 목록).
    """
    if not old or not new or old == new:
        return 0
    forms = {old: new, f"List<{old}>": f"List<{new}>", f"{old}[]": f"{new}[]"}
    rows = [(r["id"], r["t"]) for r in tx.run(
        "MATCH (q:Property) WHERE q.parentId IN $ids AND q.type IN $olds RETURN q.id AS id, q.type AS t",
        ids=_agg_family(tx, agg_id), olds=sorted(forms))]
    for pid, t in rows:
        tx.run("MATCH (q:Property {id: $id}) SET q.type = $new", id=pid, new=forms[t])
    return len(rows)


def _embedded_work(body: EmbeddedBody, uid: str, chosen: StandardItem | None, source: str | None):
    from api.features.standard_items.embedded import EMBED_KEYS, find_embedded, loads

    def work(tx):
        rec = tx.run("MATCH (a:Aggregate {id: $id}) RETURN a.enumerations AS e, a.valueObjects AS v",
                     id=body.aggregateId).single()
        if rec is None:
            raise HTTPException(status_code=404, detail="Aggregate 를 찾지 못했습니다.")
        enums, vos = loads(rec["e"]), loads(rec["v"])
        target, group = find_embedded(enums, vos, body.kind, body.enumName, body.voName, body.fieldName)
        if target is None:
            raise HTTPException(status_code=404, detail="그 enum · VO · VO 필드를 찾지 못했습니다.")
        if body.kind in ("vo", "voField"):
            from api.features.standard_items.references import is_reference_vo
            vo = target if body.kind == "vo" else next((v for v in vos if v.get("name") == body.voName), None)
            if is_reference_vo(vo):
                raise HTTPException(status_code=409, detail=(
                    f"참조 VO({vo.get('name')} → {vo.get('referencedAggregateName')})는 원본 Aggregate 의 키를 따릅니다 — "
                    "원본 키 속성의 표준을 바꾸면 같이 바뀝니다."))
        old_name = target.get("name")
        retyped = 0
        gwt = 0
        if chosen is not None:   # 확정
            prev = {k: target.get(k) for k in EMBED_KEYS}
            prev.update(name=old_name, displayName=target.get("displayName"), type=target.get("type"))
            at = now_iso()
            target.update({
                "standardMatch": CONFIRMED, "standardId": chosen.standard_english_id,
                "standardName": chosen.standard_korean_name, "standardValueType": chosen.value_type,
                "standardDataLength": chosen.data_length, "standardDecimalLength": chosen.decimal_length,
                "standardCodeItem": chosen.code_item, "standardScore": None, "standardNote": f"사람이 확정({uid})",
                "standardSource": source, "standardCheckedAt": at, "standardConfirmedBy": uid,
                "standardConfirmedAt": at, "standardPrevJson": json.dumps(prev, ensure_ascii=False),
            })
            target.setdefault("originalDisplayName", prev["displayName"])
            if body.kind == "voField":   # VO 필드 타입도 표준 값유형으로(enum · VO 이름은 타입이 아니다)
                nt = retyped_for(target.get("type"), chosen.value_type, chosen.decimal_length, chosen.data_length, chosen.standard_korean_name)
                if nt:
                    target["type"] = nt
            if body.applyDisplayName:
                target["displayName"] = chosen.standard_korean_name
            new_name = chosen.standard_english_id if rename_enabled() else old_name
            if new_name and new_name != old_name:
                if any(d is not target and d.get("name") == new_name for d in group):
                    raise HTTPException(status_code=409, detail=f"같은 묶음에 이름 `{new_name}` 이 이미 있습니다.")
                target.setdefault("originalName", old_name)
                target["name"] = new_name
                if body.kind in ("enum", "vo"):
                    retyped = _retype(tx, body.aggregateId, old_name, new_name)
                if body.kind != "vo":   # VO 이름은 GWT 예시의 키가 아니다(키는 속성 이름)
                    gwt = rename_gwt_in_family(tx, _agg_family(tx, body.aggregateId), old_name, new_name,
                                               nested=(body.kind != "enum"))
        else:                    # 되돌리기
            if target.get("standardMatch") != CONFIRMED or not target.get("standardPrevJson"):
                raise HTTPException(status_code=409, detail="확정한 표준이 아니라 되돌릴 것이 없습니다.")
            prev = json.loads(target["standardPrevJson"])
            for k in EMBED_KEYS:
                if k in prev:
                    target[k] = prev[k]
            target["displayName"] = prev.get("displayName")
            if body.kind == "voField" and prev.get("type"):
                target["type"] = prev["type"]
            if prev.get("name") and prev["name"] != old_name:
                target["name"] = prev["name"]
                if body.kind in ("enum", "vo"):
                    retyped = _retype(tx, body.aggregateId, old_name, prev["name"])
                if body.kind != "vo":
                    gwt = rename_gwt_in_family(tx, _agg_family(tx, body.aggregateId), old_name, prev["name"],
                                               nested=(body.kind != "enum"))
        tx.run("MATCH (a:Aggregate {id: $id}) SET a.enumerations = $e, a.valueObjects = $v, a.updatedAt = datetime()",
               id=body.aggregateId, e=json.dumps(enums, ensure_ascii=False), v=json.dumps(vos, ensure_ascii=False))
        return {"aggregateId": body.aggregateId, "enumerations": enums, "valueObjects": vos,
                "item": target, "retypedProperties": retyped, "gwtUpdated": gwt}

    return work


@router.post("/api/standard-items/embedded/apply")
async def apply_embedded(body: EmbeddedBody, request: Request) -> dict[str, Any]:
    uid = current_uid(request)
    provider = _provider_or_404()
    chosen = await _resolve(provider, body.standardId or "", body.standardName or "")
    with get_session() as session:
        out = _in_tx(session, _embedded_work(body, uid, chosen, provider.source))
    SmartLogger.log("INFO", "Standard item confirmed (embedded)", category="standard_items.apply",
                    params={"aggregate": body.aggregateId, "kind": body.kind, "standardId": chosen.standard_english_id,
                            "by": uid, "retyped": out["retypedProperties"]})
    return out


@router.post("/api/standard-items/embedded/revert")
async def revert_embedded(body: EmbeddedBody, request: Request) -> dict[str, Any]:
    uid = current_uid(request)
    _provider_or_404()
    with get_session() as session:
        out = _in_tx(session, _embedded_work(body, uid, None, None))
    SmartLogger.log("INFO", "Standard item reverted (embedded)", category="standard_items.revert",
                    params={"aggregate": body.aggregateId, "kind": body.kind, "by": uid})
    return out
