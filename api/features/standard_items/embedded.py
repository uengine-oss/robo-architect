"""Aggregate 안의 enum · VO 필드에 표준을 붙인다(2026-12-01 사용자: "enum 은 코드 표준 · VO 는 필드마다").

enum 과 VO 는 Property 노드가 아니라 Aggregate 의 JSON 칸(`enumerations` · `valueObjects`)에 산다. 그래서
속성과 같은 규칙(matching · annotate)을 쓰되, 결과를 그 JSON 의 항목 dict 에 붙인다.

- enum 하나 = 표준 하나(보통 코드항목 — 예: 주문 상태 → 주문상태코드 ORD_STAT_CD). 확정하면 enum 이름도 표준 ID 로
  바뀌고, 그 enum 을 타입으로 쓰는 속성(같은 Aggregate · 그 Command · 그 Event)의 type 도 같이 바뀐다.
- VO 는 안의 필드마다 표준 하나(예: Address.zipCode 우편번호 → ZIP_CD). VO 이름은 그대로.
- 한 묶음 안에서 같은 표준은 하나만(enum 들끼리 · 한 VO 의 필드들끼리) — annotate 의 규칙 그대로.
"""

from __future__ import annotations

import json
from typing import Any

from api.features.standard_items.annotate import annotate_property_rows
from api.features.standard_items.matching import STD_FIELDS

# 항목 dict 에 붙는 칸 — 저장 정규화(neo4j_ops/aggregates.py)가 이 칸들을 지운다면 표준이 사라진다.
EMBED_KEYS = STD_FIELDS + (
    "standardCandidates", "standardCandidatesJson", "standardConfirmedBy", "standardConfirmedAt",
    "standardPrevJson", "originalName", "originalDisplayName",
)


def keep_std_keys(src: dict[str, Any], dst: dict[str, Any]) -> dict[str, Any]:
    """`src` 의 표준 칸을 `dst` 로 옮긴다(정규화가 칸을 골라 담을 때 쓴다)."""
    for k in EMBED_KEYS:
        if k in src:
            dst[k] = src[k]
    return dst


def _as_dict(x: Any) -> dict[str, Any]:
    if isinstance(x, dict):
        return dict(x)
    if hasattr(x, "model_dump"):
        return x.model_dump()
    return {k: getattr(x, k) for k in ("name", "displayName", "alias", "items", "type", "fields") if hasattr(x, k)}


async def annotate_embedded(enums: list[Any] | None, vos: list[Any] | None, owner: str) -> tuple[list[dict], list[dict]]:
    """생성 단계에서 부른다 — enum · VO 필드 dict 에 표준 칸을 붙여 돌려준다(공급원이 없으면 그대로).

    `owner` 는 묶음을 가르는 열쇠(Aggregate 이름/키) — 같은 표준은 묶음마다 하나만.
    """
    enum_list = [_as_dict(e) for e in (enums or [])]
    vo_list = []
    for vo in vos or []:
        d = _as_dict(vo)
        d["fields"] = [_as_dict(f) for f in (d.get("fields") or [])]
        vo_list.append(d)

    rows: list[dict[str, Any]] = []
    where: list[tuple] = []
    for i, e in enumerate(enum_list):
        if e.get("name"):
            rows.append({"parentType": "Enum", "parentId": owner, "name": e["name"],
                         "displayName": e.get("displayName") or e["name"], "type": "Enum"})
            where.append(("enum", i, None))
    for vi, vo in enumerate(vo_list):
        if str(vo.get("referencedAggregateName") or "").strip():
            continue   # 참조 VO 필드는 부모 키를 따른다(references.sync_reference_vos) — 따로 고르지 않는다
        for fi, f in enumerate(vo["fields"]):
            if f.get("name"):
                rows.append({"parentType": "ValueObject", "parentId": f"{owner}::{vo.get('name')}", "name": f["name"],
                             "displayName": f.get("displayName") or f["name"], "type": f.get("type") or "String"})
                where.append(("vo", vi, fi))
    if not rows:
        return enum_list, vo_list

    out = await annotate_property_rows(rows)
    if out is rows or not out or "standardMatch" not in out[0]:
        return enum_list, vo_list   # 공급원 없음 — 칸을 만들지 않는다

    for (kind, a, b), r in zip(where, out):
        target = enum_list[a] if kind == "enum" else vo_list[a]["fields"][b]
        for k in EMBED_KEYS:
            if k in r and k not in ("originalName", "originalDisplayName"):
                target[k] = r[k]
        if r.get("standardMatch") == "confirmed":
            target["originalDisplayName"] = target.get("originalDisplayName") or target.get("displayName") or target.get("name")
            target["displayName"] = r.get("displayName")
            if kind != "enum" and r.get("type") and r.get("type") != target.get("type"):
                target["type"] = r["type"]   # VO 필드 타입도 표준 값유형으로(2026-12-03)
            if r.get("originalName"):
                target["originalName"] = r["originalName"]
                target["name"] = r["name"]
    return enum_list, vo_list


def find_embedded(enums: list[dict], vos: list[dict], kind: str, enum_name: str | None,
                  vo_name: str | None, field_name: str | None) -> tuple[dict | None, list[dict]]:
    """(항목 dict, 같은 묶음 목록) — 이름이 바뀐 뒤에도 originalName 으로 찾는다."""
    def hit(d, n):
        return n and (d.get("name") == n or d.get("originalName") == n)
    if kind == "enum":
        return next((e for e in enums if hit(e, enum_name)), None), enums
    if kind == "vo":   # VO 자체(이름) — 2026-12-01 사용자: VO 이름은 인스펙터에서, 하위 필드는 데이터 탭에서
        return next((v for v in vos if hit(v, vo_name)), None), vos
    vo = next((v for v in vos if v.get("name") == vo_name), None)
    if vo is None:
        return None, []
    fields = vo.get("fields") or []
    return next((f for f in fields if hit(f, field_name)), None), fields


def loads(s: Any) -> list[dict]:
    if isinstance(s, list):
        return s
    try:
        v = json.loads(s or "[]")
        return v if isinstance(v, list) else []
    except (TypeError, ValueError):
        return []
