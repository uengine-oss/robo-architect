"""시험용 표준항목 공급원(메모리) — 코어 시험이 쓴다.

실제 공급원(고객 사내 표준 사전 — 예: MCP)은 고객 확장이 `registry.standard_item_providers` 에 꽂는다.
코어 시험은 흐름(맞추기 · 넓혀 묻기 · 자동 확정 · 저장 · 되돌리기)만 보므로 공급원은 이것으로 충분하다.

키워드별 응답:
  주문번호  → 정확히 같은 것 1건(사용) + 비슷한 것 1건
  고객명    → 정확히 같은 것 2건
  폐기항목  → 정확히 같은 것 1건, 상태 '폐기'
  없는항목  → 0건
  주문일    → 주문일시(폐기) · 주문일자 — 사용 중인 앞 일치를 추천
  고객번호  → 고객관리번호 · 고객번호구분 — 앞 일치(고객번호구분)가 가운데 포함보다 위
  색상      → 온도 — 닮지 않아 추천하지 않음
  고객 ID · 총 주문 금액 → 0건 (넓혀 묻기: 고객번호/고객 · 주문금액/금액 에서 나온다)
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from api.features.standard_items.contracts import StandardItem, StandardLookup, now_iso

SOURCE = "fake:memory"


def _item(name: str, eid: str, status: str | None = "사용", **kw: Any) -> StandardItem:
    base: dict[str, Any] = {
        "standard_korean_name": name,
        "standard_english_id": eid,
        "value_type": "VARCHAR",
        "data_length": 20,
        "decimal_length": None,
        "code_item": "N",
        "uom": None,
        "macro_micro_type": None,
        "supervisory_dept": "정보기획",
        "status": status,
        "definition": f"{name} 정의",
        "management_method": None,
    }
    base.update(kw)
    item = StandardItem(**base)
    return StandardItem(**base, raw={k: v for k, v in asdict(item).items() if k != "raw"})


DATA: dict[str, list[StandardItem]] = {
    "주문번호": [
        _item("주문번호", "ORD_NO", data_length=12),
        _item("주문번호구분", "ORD_NO_TP", data_length=2, code_item="Y"),
    ],
    "고객명": [_item("고객명", "CUST_NM"), _item("고객명", "CUST_NAME")],
    "폐기항목": [_item("폐기항목", "OLD_ITEM", status="폐기")],
    "없는항목": [],
    "주문일": [_item("주문일시", "ORD_DTTM", status="폐기"), _item("주문일자", "ORD_DT", data_length=8)],
    "고객번호": [_item("고객관리번호", "CUST_MGT_NO"), _item("고객번호구분", "CUST_NO_TP")],
    "색상": [_item("온도", "TEMP")],
    "고객ID": [],
    "고객 ID": [],
    "고객": [_item("고객번호", "CUST_NO"), _item("고객명", "CUST_NM")],
    "총주문금액": [],
    "총 주문 금액": [],
    "주문금액": [_item("주문금액", "ORD_AMT", value_type="NUMBER", data_length=18, decimal_length=2)],
    "금액": [_item("주문금액", "ORD_AMT", value_type="NUMBER", data_length=18, decimal_length=2), _item("할인금액", "DC_AMT")],
}


class FakeProvider:
    """`StandardItemProvider` — 예외를 내지 않고, 모르는 말은 이름 · ID 가 같은 것을 찾는다(확정 API 가 다시 물을 때)."""

    def __init__(self, url: str = "") -> None:
        self.url = url

    @property
    def source(self) -> str:
        return SOURCE

    async def search(self, keyword: str) -> StandardLookup:
        if keyword in DATA:
            items = DATA[keyword]
        else:
            seen, items = set(), []
            for rows in DATA.values():
                for it in rows:
                    if keyword in (it.standard_korean_name, it.standard_english_id) and it.standard_english_id not in seen:
                        seen.add(it.standard_english_id)
                        items.append(it)
        return StandardLookup(keyword, tuple(items), SOURCE, now_iso())


def register_fake(monkeypatch) -> str:
    """등록부에 가짜 공급원을 꽂고 켠다 → 쓸 주소(가짜)."""
    from api.extensions import registry
    from api.features.standard_items import annotate as annotate_mod

    monkeypatch.setitem(registry().standard_item_providers, "fake", FakeProvider)
    monkeypatch.delenv("ROBO_STANDARD_PROVIDER", raising=False)
    monkeypatch.setenv("ROBO_STANDARD_MCP_URL", "fake://memory")
    monkeypatch.setattr(annotate_mod, "_provider", None)
    monkeypatch.setattr(annotate_mod, "_provider_key", None)
    return "fake://memory"
