"""표준 확정의 전파 — 한 속성을 표준으로 확정할 때 **같은 값을 가리키는 다른 속성**도 같이 바꾼다(2026-11-30).

설계: `2026-11-27/다음-작업-표준항목-매핑.md` "C 조사 결과". 이번 판이 하는 것:
  - 찾기는 **결정적**이다(LLM 없음) — 아래 네 줄만. 화면에 미리 보여 주고 사람이 뺄 줄을 뺀다.
      1 FK        (:Property)-[:REFERENCES]->(:Property)  양쪽
      2 CQRS      (:CQRSMapping)-[:SOURCE]->원본 · -[:TARGET]->ReadModel 속성   반대편
      3 같은 이름  같은 Aggregate 의 속성 · 그 Command 입력 · 그 Command 가 내는 Event 페이로드
                   (관계가 없어 **이름으로만** 짝 — 영문 name 또는 표시 이름이 같으면)
  - 바꾸는 칸은 **표시 이름 · 표준 칸뿐**. 영문 `name` 은 그대로 — upsert 멱등 키가 (parentType,
    parentId, name) 이라 바꾸면 다시 생성할 때 속성이 둘이 된다(C 위험 1).
  - 한 트랜잭션으로 적용하고, 바꾼 속성마다 `standardBatchId` · `standardPrevJson` 을 남긴다 —
    되돌리기는 그 묶음을 통째로 되돌린다. 감사용 새 라벨은 만들지 않는다(로그 + 속성 칸).
  - 와이어프레임(ui.template) · GWT 설명 글은 건드리지 않는다(표시 이름만 바뀌어 키는 그대로).

그래프 질의는 AGE 게이트웨이에서도 도는 꼴만: 라벨 명시 · OPTIONAL MATCH 없음 · 패턴 컴프리헨션 없음 ·
행 순서에 기대지 않음(정렬은 Python).
"""

from __future__ import annotations

from typing import Any

from api.features.standard_items.matching import normalize_name

_PARENT_LABELS = ("Aggregate", "Command", "Event", "ReadModel")
_PROP_COLS = (
    "q.id AS id, q.name AS name, q.displayName AS displayName, q.parentType AS parentType, "
    "q.parentId AS parentId, q.standardMatch AS standardMatch, q.standardId AS standardId, "
    "q.standardConfirmedBy AS standardConfirmedBy"
)

REASON_FK_OUT = "FK 가 가리키는 속성"
REASON_FK_IN = "이 속성을 FK 로 가리키는 속성"
REASON_CQRS = "CQRS 매핑의 반대편"
REASON_SAME_AGG = "같은 Aggregate · 같은 이름"
REASON_SAME_CMD = "이 Aggregate 의 Command 입력 · 같은 이름"
REASON_SAME_EVT = "이 Aggregate 의 Event 페이로드 · 같은 이름"


def _rows(session, query: str, **params) -> list[dict[str, Any]]:
    return [dict(r) for r in session.run(query, **params)]


def _aggregate_of(session, parent_type: str, parent_id: str) -> str | None:
    if parent_type == "Aggregate":
        return parent_id
    if parent_type == "Command":
        rs = _rows(session, "MATCH (a:Aggregate)-[:HAS_COMMAND]->(c:Command {id: $id}) RETURN a.id AS id", id=parent_id)
    elif parent_type == "Event":
        rs = _rows(
            session,
            "MATCH (a:Aggregate)-[:HAS_COMMAND]->(c:Command)-[:EMITS]->(e:Event {id: $id}) RETURN a.id AS id",
            id=parent_id,
        )
    else:
        return None
    ids = sorted({r["id"] for r in rs if r.get("id")})
    return ids[0] if ids else None


def _same_name(q: dict[str, Any], name: str | None, display: str | None) -> bool:
    if name and q.get("name") == name:
        return True
    d = normalize_name(display)
    return bool(d) and normalize_name(q.get("displayName")) == d


def find_targets(session, prop: dict[str, Any]) -> list[dict[str, Any]]:
    """전파 후보 — [{id, name, displayName, parentType, parentId, parentName, reason, standardMatch, ...}].

    `prop` 은 확정하려는 속성(id · name · displayName · parentType · parentId). 자기 자신은 빼고, 한 속성이
    여러 이유로 걸리면 첫 이유만 남긴다(위 순서).
    """
    pid = prop["id"]
    found: dict[str, dict[str, Any]] = {}

    def add(rows: list[dict[str, Any]], reason: str) -> None:
        for r in rows:
            if r.get("id") and r["id"] != pid and r["id"] not in found:
                found[r["id"]] = {**r, "reason": reason}

    add(_rows(session, f"MATCH (p:Property {{id: $id}})-[:REFERENCES]->(q:Property) RETURN {_PROP_COLS}", id=pid), REASON_FK_OUT)
    add(_rows(session, f"MATCH (q:Property)-[:REFERENCES]->(p:Property {{id: $id}}) RETURN {_PROP_COLS}", id=pid), REASON_FK_IN)
    add(_rows(
        session,
        f"MATCH (m:CQRSMapping)-[:SOURCE]->(p:Property {{id: $id}}) MATCH (m)-[:TARGET]->(q:Property) RETURN {_PROP_COLS}",
        id=pid,
    ), REASON_CQRS)
    add(_rows(
        session,
        f"MATCH (m:CQRSMapping)-[:TARGET]->(p:Property {{id: $id}}) MATCH (m)-[:SOURCE]->(q:Property) RETURN {_PROP_COLS}",
        id=pid,
    ), REASON_CQRS)

    agg = _aggregate_of(session, prop.get("parentType") or "", prop.get("parentId") or "")
    if agg:
        name, display = prop.get("name"), prop.get("displayName")
        same = lambda rs: [r for r in rs if _same_name(r, name, display)]  # noqa: E731
        add(same(_rows(
            session, f"MATCH (q:Property {{parentType: 'Aggregate', parentId: $a}}) RETURN {_PROP_COLS}", a=agg,
        )), REASON_SAME_AGG)
        add(same(_rows(
            session,
            f"MATCH (a:Aggregate {{id: $a}})-[:HAS_COMMAND]->(c:Command) "
            f"MATCH (q:Property) WHERE q.parentType = 'Command' AND q.parentId = c.id RETURN {_PROP_COLS}",
            a=agg,
        )), REASON_SAME_CMD)
        add(same(_rows(
            session,
            f"MATCH (a:Aggregate {{id: $a}})-[:HAS_COMMAND]->(c:Command)-[:EMITS]->(e:Event) "
            f"MATCH (q:Property) WHERE q.parentType = 'Event' AND q.parentId = e.id RETURN {_PROP_COLS}",
            a=agg,
        )), REASON_SAME_EVT)

    _attach_parent_names(session, found)
    order = [REASON_FK_OUT, REASON_FK_IN, REASON_CQRS, REASON_SAME_AGG, REASON_SAME_CMD, REASON_SAME_EVT]
    return sorted(
        found.values(),
        key=lambda r: (order.index(r["reason"]), r.get("parentType") or "", r.get("parentName") or "", r.get("name") or ""),
    )


def _attach_parent_names(session, found: dict[str, dict[str, Any]]) -> None:
    by_label: dict[str, list[str]] = {}
    for r in found.values():
        if r.get("parentType") in _PARENT_LABELS and r.get("parentId"):
            by_label.setdefault(r["parentType"], []).append(r["parentId"])
    names: dict[str, str] = {}
    for label, ids in by_label.items():
        for rec in _rows(
            session,
            f"MATCH (n:{label}) WHERE n.id IN $ids RETURN n.id AS id, coalesce(n.displayName, n.name) AS name",
            ids=sorted(set(ids)),
        ):
            names[rec["id"]] = rec["name"]
    for r in found.values():
        r["parentName"] = names.get(r.get("parentId") or "", "")


def preselect(target: dict[str, Any], standard_id: str | None) -> bool:
    """미리 보기에서 처음부터 체크할까 — 사람이 다른 표준으로 확정해 둔 것은 빼 둔다(덮어쓰지 않게)."""
    if target.get("standardMatch") == "confirmed" and target.get("standardConfirmedBy") not in (None, "auto"):
        return target.get("standardId") == standard_id
    return True
