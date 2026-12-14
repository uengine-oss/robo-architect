"""속성 행에 표준항목을 붙인다 — 속성 생성 단계가 저장 직전에 부른다.

공급원이 없으면(`ROBO_STANDARD_MCP_URL` 비어 있음) 행을 **그대로** 돌려준다 — 표준 칸을 만들지
않으므로 저장 쿼리도 표준 칸을 건드리지 않는다. 공급원이 있어도 실패는 `unverified` 로 남고
예외는 밖으로 나가지 않는다.
"""

from __future__ import annotations

import os
from dataclasses import replace
from typing import Any

from api.features.standard_items.contracts import StandardItemProvider, StandardLookup, now_iso
from api.features.standard_items.matching import (
    AUTO,
    CANDIDATES,
    MATCHED,
    SUGGESTED,
    MatchResult,
    auto_confirm_enabled,
    auto_pick,
    rename_enabled,
    confirmed_fields,
    match_property,
    normalize_name,
    property_standard_fields,
    widen_forms,
)
from api.platform.observability.smart_logger import SmartLogger

_provider: StandardItemProvider | None = None
_provider_key: tuple[str, str] | None = None
_warned_missing: str | None = None


def _provider_name(providers: dict) -> str:
    """`ROBO_STANDARD_PROVIDER` 가 고른 공급원. 비면 등록된 것이 하나일 때 그것."""
    name = (os.getenv("ROBO_STANDARD_PROVIDER") or "").strip()
    if name:
        return name
    return next(iter(providers)) if len(providers) == 1 else ""


def get_standard_provider() -> StandardItemProvider | None:
    """`.env` 로 켜고 끈다 — `ROBO_STANDARD_MCP_URL`(공급원 주소)이 비면 꺼짐.

    공급원 코드는 코어에 없다. 고객 확장이 `registry.standard_item_providers[<이름>] = <주소를 받아
    공급원을 만드는 함수>` 로 꽂는다. 여럿이면 `ROBO_STANDARD_PROVIDER` 로 고른다.
    """
    global _provider, _provider_key, _warned_missing
    url = (os.getenv("ROBO_STANDARD_MCP_URL") or "").strip()
    if not url:
        return None
    from api.extensions import registry

    providers = registry().standard_item_providers
    name = _provider_name(providers)
    factory = providers.get(name)
    if factory is None:
        # 주소는 있는데 꽂힌 공급원이 없다 — 조용히 꺼지면 "표준항목이 왜 안 붙나" 를 못 찾는다.
        if _warned_missing != url:
            SmartLogger.log(
                "WARN",
                "Standard items URL is set but no provider is registered.",
                category="standard_items.provider_missing",
                params={"requested": name, "registered": sorted(providers)},
            )
            _warned_missing = url
        return None
    if _provider is None or _provider_key != (name, url):
        _provider = factory(url)
        _provider_key = (name, url)
    return _provider


def _keyword(row: dict[str, Any]) -> str:
    # 한글 이름이 표준항목명과 맞는다. displayName 이 없으면 name(영문 camelCase) 으로 묻는다.
    return str(row.get("displayName") or row.get("name") or "").strip()


def _search_forms(keyword: str) -> list[str]:
    """LLM 이 붙인 이름은 `주문 번호` 처럼 빈칸이 있고 표준항목명은 보통 `주문번호` 다 —
    빈칸을 뺀 꼴을 먼저, 다르면 원래 꼴도 묻는다(가짜 서버로 재 보니 빈칸 꼴은 0건이었다)."""
    compact = normalize_name(keyword)
    return [compact] if compact == keyword else [compact, keyword]


def _merge(keyword: str, parts: list[StandardLookup]) -> StandardLookup:
    ok = [p for p in parts if p.error is None]
    if not ok:
        return StandardLookup(keyword, (), parts[0].source, parts[0].checked_at, parts[0].error)
    seen: set[tuple] = set()
    items = []
    for p in ok:
        for it in p.items:
            key = (it.standard_korean_name, it.standard_english_id)
            if key not in seen:
                seen.add(key)
                items.append(it)
    return StandardLookup(keyword, tuple(items), ok[0].source, ok[0].checked_at)


async def _search(provider: StandardItemProvider, forms: list[str]) -> dict[str, StandardLookup]:
    if not forms:
        return {}
    search_many = getattr(provider, "search_many", None)
    if search_many is not None:
        return await search_many(forms)
    return {f: await provider.search(f) for f in forms}


async def lookup_keywords(
    provider: StandardItemProvider, keywords: list[str]
) -> dict[str, tuple[StandardLookup, list[str]]]:
    """키워드마다 (조회 결과, 넓혀 물어 결과가 나온 말들).

    먼저 원래 말(빈칸 뺀 꼴 · 원래 꼴)로 묻고, **0건이고 오류도 없던 것만** `widen_forms` 로
    한 번 더 묻는다(2026-11-30 — `고객 ID` → `고객번호` · `고객`). 모두 한 번에 묶어 묻는다.
    """
    forms = list(dict.fromkeys(f for k in keywords for f in _search_forms(k)))
    raw = await _search(provider, forms)
    out = {k: (_merge(k, [raw[f] for f in _search_forms(k) if f in raw]), []) for k in keywords}
    wide = {k: widen_forms(k) for k, (lk, _) in out.items() if lk.error is None and not lk.items}
    more = list(dict.fromkeys(f for fs in wide.values() for f in fs if f not in raw))
    if more:
        raw.update(await _search(provider, more))
    for k, fs in wide.items():
        parts = [raw[f] for f in fs if f in raw]
        if not parts:
            continue
        lk = _merge(k, parts)
        if lk.items:
            out[k] = (lk, [f for f in fs if f in raw and raw[f].items])
    return out


async def annotate_property_rows(
    rows: list[dict[str, Any]],
    provider: StandardItemProvider | None = None,
    *,
    use_default: bool = True,
) -> list[dict[str, Any]]:
    if provider is None and use_default:
        provider = get_standard_provider()
    if provider is None or not rows:
        return rows

    keywords = list(dict.fromkeys(k for k in (_keyword(r) for r in rows) if k))
    try:
        found = await lookup_keywords(provider, keywords)
        lookups = {k: lk for k, (lk, _) in found.items()}
        widened = {k: w for k, (_, w) in found.items() if w}
    except Exception as e:  # noqa: BLE001 — 공급원이 계약을 어겨도 설계는 계속한다
        SmartLogger.log(
            "WARNING",
            "Standard item lookup failed — properties left unverified",
            category="ingestion.standard_items",
            params={"source": getattr(provider, "source", "?"), "error": str(e)[:300]},
        )
        lookups = {}
        widened = {}

    out: list[dict[str, Any]] = []
    results: list[MatchResult] = []
    counts: dict[str, int] = {}
    for r in rows:
        k = _keyword(r)
        lk = lookups.get(k) or StandardLookup(
            k, (), getattr(provider, "source", "?"), now_iso(), "조회 결과 없음(공급원 오류)"
        )
        result = match_property(k, lk)
        if widened.get(k):
            how = " · ".join(f"‘{w}’" for w in widened[k])
            result = replace(result, note=f"{result.note or ''} · ‘{k}’ 로는 없어 {how} 로 넓혀 찾음".lstrip(" ·"))
        counts[result.state] = counts.get(result.state, 0) + 1
        results.append(result)
        out.append({**r, **property_standard_fields(result, lk)})

    auto = _auto_confirm(out, results) if auto_confirm_enabled() else 0
    SmartLogger.log(
        "INFO",
        "Standard items annotated",
        category="ingestion.standard_items",
        params={"source": getattr(provider, "source", "?"), "rows": len(rows), "counts": counts,
                "autoConfirmed": auto},
    )
    return out


_FIRST_STATE = {MATCHED: "정확 일치", SUGGESTED: "추천", CANDIDATES: "후보 1위"}


def _auto_confirm(out: list[dict[str, Any]], results: list[MatchResult]) -> int:
    """가장 높은 점수의 표준을 확정한다(2026-11-30). 점수 높은 것부터 — **한 요소 안에서 같은 표준은
    한 속성만**(`주문 ID` · `주문번호` 가 둘 다 주문번호가 되지 않게). 표시 이름도 표준 이름으로."""
    picks = [(i, auto_pick(res)) for i, res in enumerate(results)]
    picks = [(i, p) for i, p in picks if p is not None]
    picks.sort(key=lambda t: -t[1][1])
    used: dict[tuple, set] = {}
    names_by_parent: dict[tuple, set] = {}
    at = now_iso()
    n = 0
    for i, (item, score) in picks:
        row = out[i]
        key = (row.get("parentType"), row.get("parentId"))
        taken = used.setdefault(key, set())
        sid = item.standard_english_id or item.standard_korean_name
        if sid in taken:
            row["standardNote"] = f"{row.get('standardNote') or ''} · 같은 요소의 다른 속성이 이미 이 표준으로 확정돼 자동 확정 안 함".lstrip(" ·")
            continue
        taken.add(sid)
        first = _FIRST_STATE.get(results[i].state, results[i].state)
        original = row.get("displayName") or row.get("name")
        note = f"자동 확정({first} · 점수 {score:.2f})" + (f" — {results[i].note}" if results[i].note else "")
        out[i] = {
            **confirmed_fields(row, item, score, by=AUTO, at=at, note=note, original_display=original),
            "displayName": item.standard_korean_name,
        }
        # 영문 name 도 표준 ID 로(사용자 11-30 저녁) — LLM 이 지은 이름은 originalName 으로 남겨
        # 다시 생성할 때 저장이 그것으로 기존 속성을 찾는다.
        if rename_enabled() and item.standard_english_id and item.standard_english_id != row.get("name"):
            taken_names = names_by_parent.setdefault(key, {r.get("name") for r in out if (r.get("parentType"), r.get("parentId")) == key})
            if item.standard_english_id not in taken_names:
                out[i]["originalName"] = row.get("name")
                out[i]["name"] = item.standard_english_id
                taken_names.discard(row.get("name"))
                taken_names.add(item.standard_english_id)
        n += 1
    return n

