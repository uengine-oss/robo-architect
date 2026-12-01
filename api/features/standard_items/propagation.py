"""표준 확정의 전파 — 한 속성을 표준으로 확정할 때 **같은 값을 가리키는 다른 속성**도 같이 바꾼다(2026-11-30).

설계: `2026-11-27/다음-작업-표준항목-매핑.md` "C 조사 결과". 이번 판이 하는 것:
  - 찾기는 **결정적**이다(LLM 없음) — 아래 네 줄만. 화면에 미리 보여 주고 사람이 뺄 줄을 뺀다.
      1 FK        (:Property)-[:REFERENCES]->(:Property)  양쪽
      2 CQRS      (:CQRSMapping)-[:SOURCE]->원본 · -[:TARGET]->ReadModel 속성   반대편
      3 같은 이름  같은 Aggregate 의 속성 · 그 Command 입력 · 그 Command 가 내는 Event 페이로드
                   (관계가 없어 **이름으로만** 짝 — 영문 name 또는 표시 이름이 같으면)
  - 바꾸는 칸은 표시 이름 · 표준 칸 · **영문 name(표준 ID)**(11-30 저녁 사용자). name 을 키로 쓰는 FK 힌트 ·
    GWT 예시 키도 같이 고치고, 다시 생성할 때는 저장이 originalName 으로 기존 속성을 찾는다(rename_property).
  - 한 트랜잭션으로 적용하고, 바꾼 속성마다 `standardBatchId` · `standardPrevJson` 을 남긴다 —
    되돌리기는 그 묶음을 통째로 되돌린다. 감사용 새 라벨은 만들지 않는다(로그 + 속성 칸).
  - 와이어프레임(ui.template) · GWT 설명 글은 건드리지 않는다(표시 이름만 바뀌어 키는 그대로).

그래프 질의는 AGE 게이트웨이에서도 도는 꼴만: 라벨 명시 · OPTIONAL MATCH 없음 · 패턴 컴프리헨션 없음 ·
행 순서에 기대지 않음(정렬은 Python).
"""

from __future__ import annotations

import json
from typing import Any

from api.features.standard_items.matching import normalize_name

_PARENT_LABELS = ("Aggregate", "Command", "Event", "ReadModel")
_PROP_COLS = (
    "q.id AS id, q.name AS name, q.displayName AS displayName, q.parentType AS parentType, "
    "q.parentId AS parentId, q.standardMatch AS standardMatch, q.standardId AS standardId, "
    "q.standardConfirmedBy AS standardConfirmedBy, q.originalName AS originalName"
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


def _same_name(q: dict[str, Any], name: str | None, display: str | None, original: str | None = None) -> bool:
    names = {n for n in (name, original) if n}
    if names & {q.get("name"), q.get("originalName")} - {None}:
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
        name, display, original = prop.get("name"), prop.get("displayName"), prop.get("originalName")
        same = lambda rs: [r for r in rs if _same_name(r, name, display, original)]  # noqa: E731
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


# ── 영문 name 바꾸기(2026-11-30 사용자: 확정한 표준 ID 를 name 으로) ─────────────────────────
# name 을 키로 쓰는 곳을 같이 고친다 — FK 힌트 문자열 `<Type>:<Key>:<Prop>` · GWT testCases 의
# given/when/thenFieldValues 키. id 로 잇는 것(REFERENCES · CQRS 매핑)은 그대로 이어진다.
# 다시 생성할 때 중복이 생기지 않게 originalName(LLM 이 지은 첫 이름)을 남긴다 — 저장(upsert)이
# 그것으로 기존 속성을 찾는다(neo4j_ops/properties.py).

_GWT_KEYS = ("givenFieldValues", "whenFieldValues", "thenFieldValues")


class NameConflict(Exception):
    """같은 요소에 그 name 의 속성이 이미 있다."""


def rename_gwt_keys(test_cases_json: str | None, old: str, new: str) -> str | None:
    """GWT testCases JSON 의 필드 값 키를 old → new. 바뀐 것이 없으면 None."""
    if not test_cases_json:
        return None
    try:
        cases = json.loads(test_cases_json)
    except (TypeError, ValueError):
        return None
    changed = False
    for tc in cases if isinstance(cases, list) else []:
        if not isinstance(tc, dict):
            continue
        for k in _GWT_KEYS:
            vals = tc.get(k)
            if isinstance(vals, dict) and old in vals and new not in vals:
                tc[k] = {(new if kk == old else kk): vv for kk, vv in vals.items()}
                changed = True
    return json.dumps(cases, ensure_ascii=False) if changed else None


def _rename_nested(obj: Any, old: str, new: str) -> bool:
    """중첩 객체 안(깊이 1 아래)의 키 old → new — VO 필드 값 `{"address": {"zipCode": …}}` 같은 꼴."""
    changed = False
    if isinstance(obj, dict):
        for k in list(obj.keys()):
            v = obj[k]
            if isinstance(v, dict):
                if old in v and new not in v:
                    obj[k] = {(new if kk == old else kk): vv for kk, vv in v.items()}
                    changed = True
                changed = _rename_nested(obj[k], old, new) or changed
            elif isinstance(v, list):
                for it in v:
                    changed = _rename_nested({"_": it}, old, new) or changed
    return changed


def rename_gwt_keys_nested(test_cases_json: str | None, old: str, new: str) -> str | None:
    """GWT testCases 의 필드 값에서 **중첩된** 키만 old → new(맨 위 키는 속성 이름이라 건드리지 않는다)."""
    if not test_cases_json:
        return None
    try:
        cases = json.loads(test_cases_json)
    except (TypeError, ValueError):
        return None
    changed = False
    for tc in cases if isinstance(cases, list) else []:
        if isinstance(tc, dict):
            for k in _GWT_KEYS:
                if isinstance(tc.get(k), dict):
                    changed = _rename_nested(tc[k], old, new) or changed
    return json.dumps(cases, ensure_ascii=False) if changed else None


def rename_gwt_in_family(tx, parent_ids: list[str], old: str, new: str, *, nested: bool) -> int:
    """이 Aggregate · 그 Command · 그 Event 에 붙은 GWT 의 예시 키를 old → new(enum 은 맨 위 키, VO 필드는 중첩 키)."""
    if not old or not new or old == new or not parent_ids:
        return 0
    found: dict[str, Any] = {}
    # 라벨을 늘 적는다(AGE 게이트웨이 · 라벨 없는 MATCH 는 모든 표를 훑는다)
    qs = [f"MATCH (par:{lb})-[:HAS_GWT]->(g:GWT) WHERE par.id IN $ids RETURN g.id AS id, g.testCases AS tc"
          for lb in ("Aggregate", "Command", "Event")]
    qs += [f"MATCH (g:GWT)-[:REFERENCES]->(par:{lb}) WHERE par.id IN $ids RETURN g.id AS id, g.testCases AS tc"
           for lb in ("Aggregate", "Command", "Event")]
    for q in qs:
        for r in _rows(tx, q, ids=parent_ids):
            found.setdefault(r["id"], r.get("tc"))
    n = 0
    for gid in sorted(found):
        out = rename_gwt_keys_nested(found[gid], old, new) if nested else rename_gwt_keys(found[gid], old, new)
        if out is not None:
            tx.run("MATCH (g:GWT {id: $id}) SET g.testCases = $tc", id=gid, tc=out)
            n += 1
    return n


def rename_property(tx, prop: dict[str, Any], new_name: str | None) -> dict[str, Any] | None:
    """속성 name 을 바꾸고 name 으로 잇는 곳을 같이 고친다. 바뀐 것이 없으면 None.

    `prop` 은 id · name · parentType · parentId 를 가진 읽은 값. 같은 요소에 그 name 이 이미 있으면
    NameConflict. 반환: {"from", "to", "fkHints", "gwt"} — 로그 · 시험용.
    """
    old = prop.get("name")
    new = (new_name or "").strip()
    if not new or new == old:
        return None
    ptype, pparent = prop.get("parentType"), prop.get("parentId")
    if ptype not in _PARENT_LABELS:
        return None
    clash = [
        r for r in _rows(
            tx, "MATCH (q:Property {parentType: $t, parentId: $pid, name: $n}) RETURN q.id AS id",
            t=ptype, pid=pparent, n=new,
        ) if r.get("id") != prop["id"]
    ]
    if clash:
        raise NameConflict(f"같은 요소에 name `{new}` 인 속성이 이미 있습니다.")
    tx.run(
        "MATCH (p:Property {id: $id}) SET p.originalName = coalesce(p.originalName, p.name), p.name = $n",
        id=prop["id"], n=new,
    )
    hints = 0
    keys = sorted({r["key"] for r in _rows(tx, f"MATCH (n:{ptype} {{id: $pid}}) RETURN n.key AS key", pid=pparent) if r.get("key")})
    for key in keys:
        old_hint, new_hint = f"{ptype}:{key}:{old}", f"{ptype}:{key}:{new}"
        ids = [r["id"] for r in _rows(tx, "MATCH (q:Property {fkTargetHint: $h}) RETURN q.id AS id", h=old_hint)]
        for qid in ids:
            tx.run("MATCH (q:Property {id: $id}) SET q.fkTargetHint = $h", id=qid, h=new_hint)
        hints += len(ids)
    gwts: dict[str, str | None] = {}
    for q in (
        f"MATCH (par:{ptype} {{id: $pid}})-[:HAS_GWT]->(g:GWT) RETURN g.id AS id, g.testCases AS tc",
        f"MATCH (g:GWT)-[:REFERENCES]->(par:{ptype} {{id: $pid}}) RETURN g.id AS id, g.testCases AS tc",
    ):
        for r in _rows(tx, q, pid=pparent):
            gwts.setdefault(r["id"], r.get("tc"))
    gwt_changed = 0
    for gid in sorted(gwts):
        out = rename_gwt_keys(gwts[gid], old, new)
        if out is not None:
            tx.run("MATCH (g:GWT {id: $id}) SET g.testCases = $tc", id=gid, tc=out)
            gwt_changed += 1
    return {"from": old, "to": new, "fkHints": hints, "gwt": gwt_changed}
