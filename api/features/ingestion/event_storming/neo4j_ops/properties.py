from __future__ import annotations

from typing import Any


class PropertyOps:
    # =========================================================================
    # Property Operations (Phase 1: generation + FK hint)
    # =========================================================================

    def _follow_renamed(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """표준 확정으로 name 이 바뀐 속성(originalName 있음)을 다시 생성할 때 **그 속성으로** 쓰게 한다.

        upsert 의 멱등 키가 (parentType, parentId, name) 이라, 행의 name(LLM 이 지은 이름이나 자동 확정한 ID)이
        지금 노드 name 과 다르면 속성이 하나 더 생긴다(2026-11-30). 같은 요소에서 행의 originalName(없으면 name)이
        노드의 originalName 과 같으면 행 name 을 노드 name 으로 바꾼다.
        """
        pids = sorted({r["parentId"] for r in rows if r.get("parentId")})
        if not pids:
            return rows
        with self.session() as session:
            found = [dict(r) for r in session.run(
                "MATCH (p:Property) WHERE p.parentId IN $pids AND p.originalName IS NOT NULL "
                "RETURN p.parentType AS t, p.parentId AS pid, p.originalName AS o, p.name AS n",
                pids=pids,
            )]
        if not found:
            return rows
        cur = {(f["t"], f["pid"], f["o"]): f["n"] for f in found}
        out = []
        for r in rows:
            n = cur.get((r.get("parentType"), r.get("parentId"), r.get("originalName") or r.get("name")))
            out.append({**r, "name": n, "originalName": r.get("originalName") or r.get("name")} if n and n != r.get("name") else r)
        return out

    def upsert_properties_bulk(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """
        Bulk upsert Property nodes and attach them to their parent via HAS_PROPERTY.

        Idempotency key:
        - (parentType, parentId, name)

        Policy:
        - upsert-only (no deletes)
        - always overwrite on match (latest LLM result wins)
        - fkTargetHint is optional; if null it will be removed (Neo4j semantics)
        """
        rows = [r for r in (rows or []) if isinstance(r, dict)]
        if not rows:
            return {"upserted": 0}

        # 부모 라벨을 붙이지 않는 `MATCH (parent {id: …})` 와
        # `row.parentType IN labels(parent)` 는 백엔드 의존이 크다.
        # parentType 을 이미 알고 있으므로 타입별로 나눠 라벨을 명시한다.
        _PARENT_LABELS = ("Aggregate", "Command", "Event", "ReadModel")

        def _valid(r: dict[str, Any]) -> bool:
            if r.get("parentType") not in _PARENT_LABELS:
                return False
            for k in ("parentId", "name", "type"):
                v = r.get(k)
                if v is None or not str(v).strip():
                    return False
            return True

        valid_rows = [r for r in rows if _valid(r)]
        if not valid_rows:
            return {"upserted": 0}
        valid_rows = self._follow_renamed(valid_rows)

        upsert_query = """
        UNWIND $rows as row
        MERGE (p:Property {parentType: row.parentType, parentId: row.parentId, name: row.name})
        ON CREATE SET p.id = randomUUID(),
                      p.createdAt = datetime()
        SET p.type = CASE WHEN p.standardMatch = 'confirmed' THEN p.type ELSE row.type END,
            p.description = coalesce(row.description, ''),
            p.displayName = CASE WHEN p.standardMatch = 'confirmed' THEN p.displayName
                                 ELSE coalesce(row.displayName, row.name) END,
            p.isKey = coalesce(row.isKey, false),
            p.isForeignKey = coalesce(row.isForeignKey, false),
            p.isRequired = coalesce(row.isRequired, false),
            p.parentType = row.parentType,
            p.parentId = row.parentId,
            p.fkTargetHint = row.fkTargetHint,
            p.updatedAt = datetime()
        RETURN count(p) as upserted
        """

        # 표준항목 칸 — **붙여 본 행만** 쓴다(`standardMatch` 가 있는 행). 공급원이 꺼져 있으면
        # 이 칸은 없고, 예전에 붙은 값도 건드리지 않는다. 그래프 저장소가 bolt 번역기라
        # `SET p += map` 대신 칸마다 적는다.
        # 사람이 확정한 것(`confirmed`)은 다시 생성해도 **덮지 않는다**(2026-11-30) — 기본 upsert 는
        # 표준 칸을 안 건드리고, 여기서 확정된 노드를 건너뛴다.
        # 자동 확정(2026-11-30)이면 확정자 · 되돌릴 자리 · 원래 표시 이름까지 — 행마다 칸을 다 채워 넘긴다
        # (번역기가 빠진 지도 칸을 다르게 볼 수 있어 null 로 둔다).
        _CONFIRM_KEYS = ("standardConfirmedBy", "standardConfirmedAt", "standardPrevJson", "originalDisplayName",
                         "originalName")
        standard_rows = [
            {**{k: None for k in _CONFIRM_KEYS}, **r} for r in valid_rows if r.get("standardMatch")
        ]
        standard_query = """
        UNWIND $rows as row
        MATCH (p:Property {parentType: row.parentType, parentId: row.parentId, name: row.name})
        WHERE p.standardMatch IS NULL OR p.standardMatch <> 'confirmed'
        SET p.standardMatch = row.standardMatch,
            p.standardId = row.standardId,
            p.standardName = row.standardName,
            p.standardValueType = row.standardValueType,
            p.standardDataLength = row.standardDataLength,
            p.standardDecimalLength = row.standardDecimalLength,
            p.standardCodeItem = row.standardCodeItem,
            p.standardCandidates = row.standardCandidates,
            p.standardCandidatesJson = row.standardCandidatesJson,
            p.standardScore = row.standardScore,
            p.standardNote = row.standardNote,
            p.standardSource = row.standardSource,
            p.standardCheckedAt = row.standardCheckedAt,
            p.standardConfirmedBy = row.standardConfirmedBy,
            p.standardConfirmedAt = row.standardConfirmedAt,
            p.standardPrevJson = row.standardPrevJson,
            p.originalDisplayName = coalesce(p.originalDisplayName, row.originalDisplayName),
            p.originalName = coalesce(p.originalName, row.originalName)
        """

        with self.session() as session:
            rec = session.run(upsert_query, rows=valid_rows).single()
            upserted = int((rec or {}).get("upserted") or 0)
            if standard_rows:
                session.run(standard_query, rows=standard_rows)

            for label in _PARENT_LABELS:
                subset = [r for r in valid_rows if r.get("parentType") == label]
                if not subset:
                    continue
                session.run(
                    f"""
                    UNWIND $rows as row
                    MATCH (parent:{label} {{id: row.parentId}})
                    MATCH (p:Property {{parentType: row.parentType,
                                        parentId: row.parentId, name: row.name}})
                    MERGE (parent)-[:HAS_PROPERTY]->(p)
                    """,
                    rows=subset,
                )
            return {"upserted": upserted}


