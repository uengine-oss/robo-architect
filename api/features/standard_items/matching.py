"""속성 ↔ 표준항목 맞추기 규칙 — **지어내지 않는다**(조회된 표준 안에서만 고른다).

- 속성 한글 이름(displayName)으로 조회한 결과에서 표준항목명이 **정확히 같은 것**(빈칸만 무시)
  이 **하나**이고, 그 상태가 **사용 중**이면 붙인다(`matched`).
- 그 밖에는 조회 결과에 **점수**를 매겨(`score_item`) 사용 중인 것 가운데 1위를 **추천**으로 붙인다
  (`suggested`, 2026-11-30 · "검색 결과 중 가장 높은 것을 결과에 매핑"). 사람이 화면에서 확인하거나
  바꾼다 — 확정하면 `confirmed` 가 되고 다시 생성해도 덮이지 않는다(저장 쿼리).
- 사용 중인 후보가 없거나 1위 점수가 `suggest_min_score()`(자동 확정이 켜져 있으면 0.7) 아래면 **후보만** 남긴다(`candidates`).
- 결과가 없으면 `not_found`, 조회가 실패하면 `unverified`(표준 미확인).

이름은 바꾸지 않는다 — `suggested` 도 표준 칸만 채운다. 이름을 표준에 맞추는 것은 사람이 확정할 때.

"사용 중" 판정은 `is_active_status` **한 곳**에서만 한다. 목록은 상수로 두고, 이미지를 다시 굽지
않고 고칠 수 있게 `.env` 의 `ROBO_STANDARD_ACTIVE_STATUSES`(쉼표 구분)로 덮어쓸 수 있다
(포스코망 MCP 의 값은 `A` — 2026-11-27 probe).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any

from api.features.standard_items.contracts import StandardItem, StandardLookup

# 사용 중으로 보는 standardItemStatus 값 — **현장에서 재서 고친다.**
# 대소문자·빈칸은 무시하고 비교한다. 여기에 없는 값(빈 값 포함)은 "사용 중 아님" → 자동으로 고르지 않는다.
ACTIVE_STATUS_VALUES: frozenset[str] = frozenset(
    {"사용", "사용중", "Y", "USE", "USED", "ACTIVE"}
)

# 후보는 몇 건까지 남기나 — 화면/설계서에서 사람이 고를 만큼만.
MAX_CANDIDATES = 5

# 추천(suggested)으로 붙일 최소 점수. 아래면 후보만 — '색상' 에 '온도' 를 붙이지 않게.
# 0.5 는 "한쪽이 다른 쪽에 들어 있다" 또는 글자 짝이 꽤 겹친다는 뜻이다. 현장 MCP 로 재서 고친다.
SUGGEST_MIN_SCORE = 0.5
# 자동 확정 최소 점수(2026-12-03 사용자) — 이 점수 이상인 사용 중 표준만 생성할 때 확정한다. 아래는 **후보** 로 남겨
# 사람이 고르게 한다(12-02 현장: 낮은 점수 1위를 확정해 엉뚱한 단어가 설계에 박혔다). `.env` 로 조정.
AUTO_MIN_SCORE_DEFAULT = 0.7
# 사용 중이 아닌 표준의 점수 배수 — 같은 이름이어도 사용 중인 비슷한 것보다 아래로.
INACTIVE_FACTOR = 0.5

MATCHED = "matched"
SUGGESTED = "suggested"
CONFIRMED = "confirmed"
CANDIDATES = "candidates"
NOT_FOUND = "not_found"
UNVERIFIED = "unverified"

_WS = re.compile(r"\s+")


def normalize_name(name: str | None) -> str:
    """비교용 — 빈칸만 없앤다(`주문 번호` == `주문번호`). 다른 것은 건드리지 않는다."""
    return _WS.sub("", str(name or ""))


def active_status_values() -> frozenset[str]:
    raw = (os.getenv("ROBO_STANDARD_ACTIVE_STATUSES") or "").strip()
    values = [v for v in raw.split(",") if v.strip()] if raw else list(ACTIVE_STATUS_VALUES)
    return frozenset(normalize_name(v).upper() for v in values)


def is_active_status(status: str | None) -> bool:
    """표준항목상태구분이 '사용 중'인가 — 판정은 여기 한 곳."""
    s = normalize_name(status).upper()
    return bool(s) and s in active_status_values()


@dataclass(frozen=True)
class MatchResult:
    state: str                               # matched | suggested | candidates | not_found | unverified
    item: StandardItem | None
    candidates: tuple[StandardItem, ...]
    note: str | None = None
    scores: tuple[float, ...] = ()           # candidates 와 같은 순서
    score: float | None = None               # item 의 점수


def _bigrams(s: str) -> list[str]:
    return [s[i:i + 2] for i in range(len(s) - 1)] if len(s) > 1 else ([s] if s else [])


def name_similarity(a: str | None, b: str | None) -> float:
    """두 이름이 얼마나 같은가(0~1) — 빈칸 무시 · 대소문자 무시.

    1.0          정확히 같음
    0.7 ~ 0.9    한쪽이 다른 쪽의 앞이나 뒤(`주문번호` ↔ `주문번호구분`) — 겹친 길이 비율만큼 더
    0.55 이상    한쪽이 다른 쪽 가운데에 들어 있음(`관리번호` ⊂ `고객관리번호`)
    그 밖        글자 짝(bigram) 겹침(Dice) × 0.6

    한글 표준항목명은 낱말이 붙어 있어(`주문번호구분`) 형태소 대신 글자 짝으로 잰다.
    """
    x, y = normalize_name(a).upper(), normalize_name(b).upper()
    if not x or not y:
        return 0.0
    if x == y:
        return 1.0
    short, long_ = (x, y) if len(x) <= len(y) else (y, x)
    if long_.startswith(short) or long_.endswith(short):
        return round(0.7 + 0.2 * len(short) / len(long_), 4)
    bx, by = _bigrams(x), _bigrams(y)
    pool = list(by)
    hit = 0
    for g in bx:
        if g in pool:
            pool.remove(g)
            hit += 1
    dice = 2 * hit / (len(bx) + len(by)) if bx and by else 0.0
    if short in long_:
        return round(max(dice, 0.55), 4)
    return round(0.6 * dice, 4)


# 식별자 꼬리 — LLM 은 `고객 ID` 로 짓고 표준은 보통 `고객번호` 다(2026-11-30 가상 MCP 시험).
_ID_TAIL = re.compile(r"(ID|아이디|식별자)$", re.IGNORECASE)
# `고객 ID` 를 `고객번호` 로 읽어 맞힌 것은 정확 일치보다 조금 아래 — 추천은 되고 '표준(정확)' 은 아니다.
ID_ALIAS_FACTOR = 0.9
# 넓혀 묻는 말은 이만큼까지(공급원 부하)
MAX_WIDEN_FORMS = 4


def id_alias(name: str | None) -> str | None:
    """`고객 ID` → `고객번호`. 꼬리가 없거나 꼬리뿐이면 None."""
    c = normalize_name(name)
    m = _ID_TAIL.search(c)
    if not m or m.start() == 0:
        return None
    return c[: m.start()] + "번호"


def widen_forms(keyword: str | None) -> list[str]:
    """원래 말로 **0건일 때** 한 번 더 물을 말 — 앞이 우선.

    공급원은 "물은 말이 표준항목명 안에 들어 있으면" 찾는다. LLM 이 지은 이름이 표준보다 길거나
    (`총 주문 금액` ⊄ `주문금액`) 꼬리가 다르면(`고객 ID` ↔ `고객번호`) 0건이 된다.
      1) 식별자 꼬리: `고객 ID` → `고객번호` · `고객`
      2) 뒤 낱말(한국어 이름은 뒤가 핵심): `총 주문 금액` → `주문금액` · `금액`
      3) 앞 낱말: `배송 상태 변경일` → `배송상태`
    """
    raw = str(keyword or "").strip()
    compact = normalize_name(raw)
    out: list[str] = []
    alias = id_alias(raw)
    if alias:
        out += [alias, alias[: -len("번호")]]
    toks = raw.split()
    if len(toks) > 1:
        out += ["".join(toks[i:]) for i in range(1, len(toks))]
        out.append("".join(toks[:-1]))
    seen = {compact, raw}
    res: list[str] = []
    for f in out:
        if len(f) >= 2 and f not in seen and not _ID_TAIL.fullmatch(f):
            seen.add(f)
            res.append(f)
    return res[:MAX_WIDEN_FORMS]


def score_item(display_name: str, item: StandardItem) -> float:
    """조회된 표준 하나의 점수. 사용 중이 아니면 깎는다(그리고 자동으로 고르지 않는다)."""
    s = name_similarity(display_name, item.standard_korean_name)
    alias = id_alias(display_name)
    if alias:
        s = max(s, round(name_similarity(alias, item.standard_korean_name) * ID_ALIAS_FACTOR, 4))
    return round(s if is_active_status(item.status) else s * INACTIVE_FACTOR, 4)


def rank(display_name: str, items: tuple[StandardItem, ...]) -> list[tuple[StandardItem, float]]:
    """점수 높은 순. 같은 점수는 공급원이 준 순서를 지킨다(sorted 는 안정 정렬)."""
    return sorted(((it, score_item(display_name, it)) for it in items), key=lambda p: -p[1])


def match_property(display_name: str, lookup: StandardLookup) -> MatchResult:
    if lookup.error:
        return MatchResult(UNVERIFIED, None, (), f"표준 미확인: {lookup.error}")
    if not lookup.items:
        return MatchResult(NOT_FOUND, None, (), None)

    target = normalize_name(display_name)
    exact = [it for it in lookup.items if normalize_name(it.standard_korean_name) == target]
    if len(exact) == 1 and is_active_status(exact[0].status):
        return MatchResult(MATCHED, exact[0], (), None, (), 1.0)

    ranked = rank(display_name, lookup.items)[:MAX_CANDIDATES]
    cands = tuple(it for it, _ in ranked)
    scores = tuple(sc for _, sc in ranked)
    active = [(it, sc) for it, sc in ranked if is_active_status(it.status)]

    if len(exact) > 1:
        why = f"같은 이름이 {len(exact)}건"
    elif len(exact) == 1:
        why = f"이름은 같으나 상태가 사용 중이 아님({exact[0].status or '빈 값'})"
    else:
        why = "같은 이름 없음"
    if active and active[0][1] >= suggest_min_score():
        top, sc = active[0]
        return MatchResult(SUGGESTED, top, cands, f"{why} — 가장 가까운 것을 추천(확인 필요)", scores, sc)
    tail = "사용 중인 후보 없음" if not active else f"가장 가까운 것도 점수 {active[0][1]:.2f} — 추천하지 않음"
    return MatchResult(CANDIDATES, None, cands, f"{why} — {tail}", scores, None)


# Property 노드의 표준 칸(확정 · 되돌리기 · 전파가 같이 쓴다) — 표시 이름은 따로 다룬다.
STD_FIELDS = (
    "standardMatch", "standardId", "standardName", "standardValueType", "standardDataLength",
    "standardDecimalLength", "standardCodeItem", "standardScore", "standardNote", "standardSource",
    "standardCheckedAt",
)
AUTO = "auto"  # standardConfirmedBy — 생성할 때 자동으로 확정한 것


def auto_confirm_enabled() -> bool:
    """생성할 때 표준을 자동 확정할까 — 정확 일치 · 점수가 `auto_min_score()` 이상인 추천만(2026-12-03). 끄려면 0."""
    return (os.getenv("ROBO_STANDARD_AUTO_CONFIRM") or "1").strip().lower() not in ("0", "false", "off", "no")


def retype_enabled() -> bool:
    """확정하면 속성 타입도 표준 값유형으로 바꿀까(2026-12-03 사용자: 단순 매핑). 끄려면 0."""
    return (os.getenv("ROBO_STANDARD_RETYPE") or "1").strip().lower() not in ("0", "false", "off", "no")


# 표준 값유형으로 바꿔도 되는 지금 타입 — 기본 값 타입만. enum · VO · List<X> · UUID · Boolean 은 그대로 둔다.
_SCALAR_TYPES = frozenset({
    "string", "integer", "int", "long", "double", "float", "bigdecimal", "decimal", "number",
    "date", "localdate", "localdatetime", "datetime", "timestamp",
})
_CHAR_TYPES = frozenset({"VARCHAR", "VARCHAR2", "CHAR", "NVARCHAR", "NVARCHAR2", "NCHAR", "CLOB"})
_NUM_TYPES = frozenset({"NUMBER", "NUMERIC", "DECIMAL", "INTEGER", "INT"})


def _as_int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def standard_java_type(
    value_type: str | None, decimal_length: Any = None, data_length: Any = None, name: str | None = None
) -> str | None:
    """표준 값유형 → 타입(2026-12-03 사용자: 자리수까지 보는 매핑).

    VARCHAR · CHAR → String · NUMBER 는 소수가 있으면 BigDecimal, 없으면 자리수 9 이하 Integer ·
    18 이하 Long · 그 위 BigDecimal(자리수를 모르면 Long) · DATE 는 표준 이름이 '…일시'면 LocalDateTime,
    아니면 LocalDate. 모르는 값유형이면 None(타입을 안 바꾼다)."""
    vt = str(value_type or "").strip().upper()
    if vt in _CHAR_TYPES:
        return "String"
    if vt in _NUM_TYPES:
        if _as_int(decimal_length) > 0:
            return "BigDecimal"
        p = _as_int(data_length)
        if p <= 0:
            return "Long"
        return "Integer" if p <= 9 else "Long" if p <= 18 else "BigDecimal"
    if vt in ("DATE", "TIMESTAMP", "DATETIME"):
        nm = str(name or "").strip()
        return "LocalDateTime" if vt != "DATE" or nm.endswith("일시") else "LocalDate"
    return None


def retyped_for(
    cur_type: Any, value_type: str | None, decimal_length: Any = None, data_length: Any = None, name: str | None = None
) -> str | None:
    """확정할 때 바꿀 새 타입 — 바꾸지 않으면 None(기본 값 타입이 아니거나 · 매핑이 없거나 · 이미 같다)."""
    if not retype_enabled():
        return None
    cur = str(cur_type or "").strip()
    new = standard_java_type(value_type, decimal_length, data_length, name)
    if not new or cur.lower() not in _SCALAR_TYPES or cur == new:
        return None
    return new


def rename_enabled() -> bool:
    """확정하면 영문 name 을 표준 ID 로 바꿀까(2026-11-30 저녁 사용자: ID 그대로). 끄려면 0."""
    return (os.getenv("ROBO_STANDARD_RENAME") or "1").strip().lower() not in ("0", "false", "off", "no")


def auto_min_score() -> float:
    """자동 확정 최소 점수 — `ROBO_STANDARD_AUTO_MIN_SCORE`(기본 0.7). 정확 일치는 1.0 이라 늘 넘는다."""
    try:
        v = float((os.getenv("ROBO_STANDARD_AUTO_MIN_SCORE") or "").strip() or AUTO_MIN_SCORE_DEFAULT)
    except ValueError:
        v = AUTO_MIN_SCORE_DEFAULT
    return min(max(v, 0.0), 1.0)


def suggest_min_score() -> float:
    """추천으로 붙일 최소 점수. 자동 확정이 켜져 있으면 자동 확정 기준과 같다 — 기준 아래는 '추천' 이 아니라
    '후보' 다(2026-12-03 사용자: 0.7 이상 자동 확정, 그 아래는 후보). 꺼져 있으면 예전 0.5."""
    return max(SUGGEST_MIN_SCORE, auto_min_score()) if auto_confirm_enabled() else SUGGEST_MIN_SCORE


def auto_pick(result: MatchResult) -> tuple[StandardItem, float] | None:
    """자동 확정할 표준 — 정확 일치, 또는 추천(사용 중 · 점수가 자동 확정 기준 이상)만. **후보는 고르지 않는다**
    (2026-12-03 — 11-30 의 '후보 1위도 확정' 을 거둬들임)."""
    if result.state not in (MATCHED, SUGGESTED) or result.item is None:
        return None
    score = result.score if result.score is not None else 1.0
    if result.state == SUGGESTED and score < auto_min_score():
        return None
    return result.item, score


def confirmed_fields(
    fields: dict[str, Any], item: StandardItem, score: float | None, *, by: str, at: str,
    note: str, original_display: str | None,
) -> dict[str, Any]:
    """확정 상태의 칸 — `fields` 는 확정 직전 칸(되돌리기 자리로 standardPrevJson 에 남긴다)."""
    prev = {k: fields.get(k) for k in STD_FIELDS}
    prev["displayName"] = original_display
    prev["name"] = fields.get("name")
    prev["type"] = fields.get("type")
    new_type = retyped_for(fields.get("type"), item.value_type, item.decimal_length, item.data_length, item.standard_korean_name)
    return {
        **fields,
        **({"type": new_type} if new_type else {}),
        "standardMatch": CONFIRMED,
        "standardId": item.standard_english_id,
        "standardName": item.standard_korean_name,
        "standardValueType": item.value_type,
        "standardDataLength": item.data_length,
        "standardDecimalLength": item.decimal_length,
        "standardCodeItem": item.code_item,
        "standardScore": score,
        "standardNote": note,
        "standardConfirmedBy": by,
        "standardConfirmedAt": at,
        "standardPrevJson": json.dumps(prev, ensure_ascii=False),
        "originalDisplayName": original_display,
    }


def item_json(item: StandardItem, score: float | None = None) -> dict[str, Any]:
    """화면 · API 가 쓰는 표준 한 건의 꼴."""
    return {
        "id": item.standard_english_id,
        "name": item.standard_korean_name,
        "status": item.status,
        "active": is_active_status(item.status),
        "score": score,
        "valueType": item.value_type,
        "dataLength": item.data_length,
        "decimalLength": item.decimal_length,
        "codeItem": item.code_item,
        "dept": item.supervisory_dept,
        "definition": item.definition,
    }


def candidates_json(result: MatchResult) -> str:
    """후보를 구조로 — 그래프 저장소가 지도 목록을 못 넣어 JSON 문자열 하나로 둔다(화면이 읽는다)."""
    sc = result.scores or (None,) * len(result.candidates)
    return json.dumps([item_json(c, s) for c, s in zip(result.candidates, sc)], ensure_ascii=False)


def property_standard_fields(result: MatchResult, lookup: StandardLookup) -> dict[str, Any]:
    """Property 노드에 쓸 칸. 붙이지 않을 때는 표준 칸을 **None 으로** 둔다(예전 값을 남기지 않는다).

    후보는 둘로 남긴다 — 예전 꼴 `이름|ID|상태` 문자열 목록(`standardCandidates`)과 점수까지 든
    JSON(`standardCandidatesJson`). 이름(`name` · `displayName`)은 여기서 바꾸지 않는다.
    """
    it = result.item
    return {
        "standardMatch": result.state,
        "standardId": it.standard_english_id if it else None,
        "standardName": it.standard_korean_name if it else None,
        "standardValueType": it.value_type if it else None,
        "standardDataLength": it.data_length if it else None,
        "standardDecimalLength": it.decimal_length if it else None,
        "standardCodeItem": it.code_item if it else None,
        "standardCandidates": [
            f"{c.standard_korean_name}|{c.standard_english_id or ''}|{c.status or ''}"
            for c in result.candidates
        ],
        "standardCandidatesJson": candidates_json(result),
        "standardScore": result.score,
        "standardNote": result.note,
        "standardSource": lookup.source,
        "standardCheckedAt": lookup.checked_at,
    }
