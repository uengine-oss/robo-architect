"""분석 graph 에서 루틴 주변(표 읽기/쓰기 · 호출 · 소속)을 **엔진 가리지 않는** 질의로 모은다.

예전에는 패턴 컴프리헨션(대괄호 안에 경로를 쓰고 `| t.name` 으로 뽑는 식)으로 한 질의에
담았다 — OPTIONAL MATCH 를 줄줄이 걸면 행이 곱해져 41초가 걸렸기 때문이다(ISS-62).
그런데 **Apache AGE 게이트웨이는 패턴 컴프리헨션을 받지 않는다**
("a pattern comprehension or COLLECT … is not supported on the AGE backend") —
룰 추출이 통째로 빈 목록이 되어 BPM 탐색이 "매핑 가능한 룰을 찾지 못했습니다" 로 막혔다(2026-11-26).

그래서 **관계 하나에 질의 하나**를 보내 `(루틴 product_id, 이름)` 쌍만 받고 파이썬에서 합친다.
행은 곱해지지 않고(질의마다 한 종류의 경로뿐), Ontological · Neo4j · AGE 가 같은 Cypher 를 받는다.
루틴 51개로 질의마다 0.01초(AGE 실측).
"""

from __future__ import annotations

from typing import Iterable

_ROUTINES = "MATCH (f) WHERE f.product_id IN $ids AND f._owner = 'analyzer' "

# 이름 → (질의, 첫 값 하나만인가)
_NEIGHBOR_QUERIES: dict[str, tuple[str, bool]] = {
    # 루틴 자신 또는 자식 구문이 치는 표(PARENT_OF*0..)
    "reads_tables": (_ROUTINES + "MATCH (f)-[:PARENT_OF*0..]->(n)-[:READS]->(t:TABLE) "
                     "RETURN f.product_id AS fid, t.name AS name", False),
    "writes_tables": (_ROUTINES + "MATCH (f)-[:PARENT_OF*0..]->(n)-[:WRITES]->(t:TABLE) "
                      "RETURN f.product_id AS fid, t.name AS name", False),
    # 한 다리 건너 — SQL 은 DAO 에 있고 규칙은 서비스에 있다(ISS-61). 직접과 섞지 않는다.
    "reads_tables_via_calls": (_ROUTINES + "MATCH (f)-[:CALLS]->(c)-[:PARENT_OF*0..]->(n)-[:READS]->(t:TABLE) "
                               "RETURN f.product_id AS fid, t.name AS name", False),
    "writes_tables_via_calls": (_ROUTINES + "MATCH (f)-[:CALLS]->(c)-[:PARENT_OF*0..]->(n)-[:WRITES]->(t:TABLE) "
                                "RETURN f.product_id AS fid, t.name AS name", False),
    "callers": (_ROUTINES + "MATCH (c)-[:CALLS]->(f) RETURN f.product_id AS fid, c.name AS name", False),
    "callees": (_ROUTINES + "MATCH (f)-[:CALLS]->(c) RETURN f.product_id AS fid, c.name AS name", False),
    "parent_container": (_ROUTINES + "MATCH (c)-[:PARENT_OF]->(f) RETURN f.product_id AS fid, c.name AS name", True),
    "container_parent": (_ROUTINES + "MATCH (p)-[:PARENT_OF]->(c)-[:PARENT_OF]->(f) "
                         "RETURN f.product_id AS fid, p.name AS name", True),
}


def routine_neighbors(session, routine_ids: Iterable[str], kinds: Iterable[str] | None = None) -> dict[str, dict]:
    """`{routine_id: {kind: [이름…] 또는 첫 이름}}` — 없는 루틴 · 종류는 빈 목록 / None.

    목록은 경로 수만큼 이름이 들어간다(패턴 컴프리헨션과 같다). 중복 제거 · 정렬은 쓰는 쪽이 한다.
    """
    ids = sorted({str(i) for i in routine_ids if i})
    wanted = list(kinds) if kinds is not None else list(_NEIGHBOR_QUERIES)
    out: dict[str, dict] = {
        rid: {k: (None if _NEIGHBOR_QUERIES[k][1] else []) for k in wanted} for rid in ids
    }
    if not ids:
        return out
    for kind in wanted:
        query, first_only = _NEIGHBOR_QUERIES[kind]
        for rec in session.run(query, ids=ids):
            fid, name = rec.get("fid"), rec.get("name")
            if fid is None or name is None:
                continue
            slot = out.setdefault(str(fid), {})
            if first_only:
                # 하나만 둘 때는 가장 작은 이름 — 행 순서는 엔진이 정하지 않는다(AGE 는 부를 때마다 바뀐다)
                if slot.get(kind) is None or str(name) < str(slot[kind]):
                    slot[kind] = name
            else:
                slot.setdefault(kind, []).append(name)
    return out
