"""참조 VO 는 부모 Aggregate 의 키를 따른다(2026-12-01 사용자: "참조 객체는 해당 부모 속성이 바뀐게 아니라면 수정은 못하게").

참조 VO = `referencedAggregateName` 이 있는 VO(예: Shipment 의 `OrderReference → Order`). 안의 필드(`orderId`)는
부모 Aggregate 의 키 속성을 가리키므로 따로 표준을 고르면 부모와 어긋난다(11-30 예행: Order 키는 `ORD_NO` 로 바뀌었는데
`OrderReference.orderId` 는 그대로였다). 그래서

- 사람이 참조 VO(이름 · 필드)의 표준을 직접 고르지 못한다 — 화면은 배지를 잠그고, 서버 embedded apply 는 409.
- 생성 단계 자동 확정도 참조 VO 필드는 건너뛴다(`embedded.annotate_embedded`).
- 대신 **부모 키 속성의 표준이 정해지거나 바뀌거나 되돌려지면** 이 모듈이 참조 VO 필드를 따라 바꾼다
  (name = 부모 키 name · 표시 이름 · 표준 칸 복사 · `standardConfirmedBy = "reference"`) — GWT 예시의 중첩 키도.

질의는 AGE 제약을 지킨다(라벨 명시 · OPTIONAL MATCH 없음 · 정렬은 Python).
"""

from __future__ import annotations

import json
from typing import Any

from api.features.standard_items.embedded import EMBED_KEYS, loads
from api.features.standard_items.matching import STD_FIELDS, retyped_for

FOLLOW = "reference"   # standardConfirmedBy — 부모를 따라 붙은 표준
_KEY_COLS = ", ".join(f"p.{f} AS {f}" for f in STD_FIELDS)


def _rows(tx, q: str, **kw) -> list[dict[str, Any]]:
    return [dict(r) for r in tx.run(q, **kw)]


def _family(tx, agg_id: str) -> list[str]:
    ids = {agg_id}
    for q in (
        "MATCH (a:Aggregate {id: $id})-[:HAS_COMMAND]->(c:Command) RETURN c.id AS id",
        "MATCH (a:Aggregate {id: $id})-[:HAS_COMMAND]->(c:Command)-[:EMITS]->(e:Event) RETURN e.id AS id",
    ):
        ids |= {r["id"] for r in _rows(tx, q, id=agg_id) if r.get("id")}
    return sorted(ids)


def is_reference_vo(vo: dict[str, Any] | None) -> bool:
    return bool(vo and str(vo.get("referencedAggregateName") or "").strip())


def _lower_first(s: str) -> str:
    return s[:1].lower() + s[1:] if s else s


def _pick_field(vo: dict[str, Any], key: dict[str, Any], parent_name: str) -> dict[str, Any] | None:
    fields = [f for f in (vo.get("fields") or []) if isinstance(f, dict) and f.get("name")]
    if len(fields) == 1:
        return fields[0]
    names = {key.get("name"), key.get("originalName"), vo.get("referencedAggregateField"),
             f"{_lower_first(parent_name)}Id", "id"}
    names.discard(None)
    return next((f for f in fields if f.get("name") in names or f.get("originalName") in names), None)


def sync_reference_vos(tx, parent_ids: list[str] | None = None) -> int:
    """`parent_ids`(없으면 전부)를 가리키는 참조 VO 필드를 그 Aggregate 의 키에 맞춘다. 바꾼 필드 수."""
    aggs = _rows(tx, "MATCH (a:Aggregate) RETURN a.id AS id, a.name AS name, a.valueObjects AS v")
    by_name: dict[str, list[dict]] = {}
    for a in aggs:
        if a.get("name"):
            by_name.setdefault(a["name"], []).append(a)
    wanted = set(parent_ids) if parent_ids is not None else None

    # 참조 VO 가 있는 Aggregate 만 — (그 Aggregate, VO 목록, 부모)
    work: list[tuple[dict, list[dict], dict]] = []
    for a in sorted(aggs, key=lambda x: str(x.get("id"))):
        vos = loads(a.get("v"))
        for vo in vos:
            if not is_reference_vo(vo):
                continue
            parents = by_name.get(str(vo["referencedAggregateName"]).strip()) or []
            if len(parents) != 1:   # 없거나 같은 이름이 여럿이면 어느 쪽인지 모른다 — 건드리지 않는다
                continue
            parent = parents[0]
            if wanted is not None and parent["id"] not in wanted:
                continue
            work.append((a, vos, parent))
    if not work:
        return 0

    pids = sorted({p["id"] for _, _, p in work})
    keys: dict[str, dict] = {}
    for r in sorted(_rows(
        tx,
        "MATCH (p:Property) WHERE p.parentType = 'Aggregate' AND p.parentId IN $ids AND p.isKey = true "
        f"RETURN p.parentId AS pid, p.name AS name, p.displayName AS displayName, p.originalName AS originalName, {_KEY_COLS}",
        ids=pids,
    ), key=lambda r: (str(r.get("pid")), str(r.get("name")))):
        keys.setdefault(r["pid"], r)

    from api.features.standard_items.propagation import rename_gwt_in_family

    changed = 0
    dirty: dict[str, list[dict]] = {}
    renames: list[tuple[str, str, str]] = []
    for a, vos, parent in work:
        key = keys.get(parent["id"])
        if key is None:
            continue
        for vo in vos:
            if not is_reference_vo(vo) or str(vo["referencedAggregateName"]).strip() != parent["name"]:
                continue
            f = _pick_field(vo, key, parent["name"])
            if f is None:
                continue
            before = json.dumps(f, sort_keys=True, ensure_ascii=False)
            old_name = f.get("name")
            if key.get("standardMatch") == "confirmed" and key.get("standardId"):
                f.setdefault("originalName", old_name)
                f.setdefault("originalDisplayName", f.get("displayName") or old_name)
                f["name"] = key["name"]
                if key.get("displayName"):
                    f["displayName"] = key["displayName"]
                for k in STD_FIELDS:
                    if key.get(k) is not None:
                        f[k] = key[k]
                nt = retyped_for(
                    f.get("type"), key.get("standardValueType"), key.get("standardDecimalLength"),
                    key.get("standardDataLength"), key.get("standardName"),
                )
                if nt:
                    f.setdefault("originalType", f.get("type"))
                    f["type"] = nt
                f["standardConfirmedBy"] = FOLLOW
                f["standardNote"] = f"참조 — {parent['name']}.{key['name']} 를 따른다"
            elif f.get("standardConfirmedBy") == FOLLOW:   # 부모 표준이 되돌려졌다 — 따라 붙인 것을 걷는다
                f["name"] = f.get("originalName") or old_name
                f["displayName"] = f.get("originalDisplayName") or f.get("displayName")
                if f.get("originalType"):
                    f["type"] = f.pop("originalType")
                for k in EMBED_KEYS:
                    if k not in ("originalName", "originalDisplayName"):
                        f.pop(k, None)
                f["standardMatch"] = key.get("standardMatch") or "not_found"
            if json.dumps(f, sort_keys=True, ensure_ascii=False) != before:
                changed += 1
                dirty[a["id"]] = vos
                if old_name and f.get("name") and old_name != f["name"]:
                    renames.append((a["id"], old_name, f["name"]))

    for agg_id, vos in sorted(dirty.items()):
        tx.run("MATCH (a:Aggregate {id: $id}) SET a.valueObjects = $v, a.updatedAt = datetime()",
               id=agg_id, v=json.dumps(vos, ensure_ascii=False))
    for agg_id, old, new in renames:
        rename_gwt_in_family(tx, _family(tx, agg_id), old, new, nested=True)
    return changed
