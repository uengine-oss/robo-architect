"""표준 항목(데이터 사전) 조회 — 공급원과 무관한 모양.

공급원은 망마다 다르다.

- 고객 사내 표준 사전(MCP 등) — 고객 확장이 `registry.standard_item_providers` 에 꽂는다
- (나중) 공개 표준을 검색해 적용하는 공급원 — 같은 자리에 꽂는다

설계 흐름(속성 생성 단계)은 이 파일의 `StandardItemProvider` 만 안다. 공급원이 무엇이든
돌려주는 것은 `StandardLookup` 하나 — 표준항목 칸 + **출처** + **조회 시각** + (실패면) 오류.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class StandardItem:
    """표준항목 한 건. 첫 칸(`standard_korean_name`) 말고는 비어 있을 수 있다."""

    standard_korean_name: str                # 표준항목명(한글)
    standard_english_id: str | None = None   # 표준 영문 ID
    value_type: str | None = None            # 값 유형
    data_length: int | None = None           # 데이터 자리수
    decimal_length: int | None = None        # 소수점 자리수
    code_item: str | None = None             # 코드 항목 여부 (값 모양 미확인 — 문자열 그대로)
    uom: str | None = None                   # 단위
    macro_micro_type: str | None = None      # 항목 크기 구분
    supervisory_dept: str | None = None      # 주관 부서명
    status: str | None = None                # 표준항목 상태
    definition: str | None = None            # 정의
    management_method: str | None = None     # 관리 방법 설명
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


@dataclass(frozen=True)
class StandardLookup:
    """한 번의 조회 결과. `error` 가 있으면 **표준 미확인** 이다(항목이 없다는 뜻이 아니다)."""

    keyword: str
    items: tuple[StandardItem, ...]
    source: str                              # 예: "<공급원 이름>:<주소>"
    checked_at: str                          # ISO-8601 UTC
    error: str | None = None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@runtime_checkable
class StandardItemProvider(Protocol):
    """표준 항목 조회 공급원.

    `search` 는 **예외를 밖으로 내지 않는다** — 연결 실패·시간 초과는 `StandardLookup.error`
    로 돌려준다. 설계 흐름은 이 결과로 멈추지 않는다.
    """

    @property
    def source(self) -> str: ...

    async def search(self, keyword: str) -> StandardLookup: ...
