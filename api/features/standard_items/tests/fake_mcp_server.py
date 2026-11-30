"""POSCO 표준항목 MCP 를 흉내 내는 가짜(로컬) — 단위 시험과 probe 시험이 같이 쓴다.

    python api/features/standard_items/tests/fake_mcp_server.py 18029          # SSE 응답
    python api/features/standard_items/tests/fake_mcp_server.py 18029 json     # JSON 응답

키워드별 응답:
  주문번호  → 정확히 같은 것 1건(사용) + 비슷한 것 1건
  고객명    → 정확히 같은 것 2건
  폐기항목  → 정확히 같은 것 1건, 상태 '폐기'
  없는항목  → 0건
  느림      → 3초 뒤 응답(시간 초과 시험)
  주문일    → 주문일시(폐기) · 주문일자 — 사용 중인 앞 일치를 추천
  고객번호  → 고객관리번호 · 고객번호구분 — 앞 일치(고객번호구분)가 가운데 포함보다 위
  색상      → 온도 — 닮지 않아 추천하지 않음
  고객 ID · 총 주문 금액 → 0건 (넓혀 묻기: 고객번호/고객 · 주문금액/금액 에서 나온다)
"""

from __future__ import annotations

import socket
import sys
import threading
import time
from typing import Any


def _entry(name: str, eid: str, status: str | None = "사용", **kw: Any) -> dict[str, Any]:
    base = {
        "standardKoreanName": name,
        "standardEnglishId": eid,
        "stdItemValueType": "VARCHAR",
        "dataLength": 20,
        "decimalLength": None,
        "codeItem": "N",
        "mesUnitOfMeasure": None,
        "macroMicroItemType": None,
        "supervisoryDept": "정보기획",
        "standardItemStatus": status,
        "standardItemDefinitionContent": f"{name} 정의",
        "standardItemManagementMethodExplanation": None,
    }
    base.update(kw)
    return base


DATA: dict[str, list[dict[str, Any]]] = {
    "주문번호": [
        _entry("주문번호", "ORD_NO", dataLength=12),
        _entry("주문번호구분", "ORD_NO_TP", dataLength=2, codeItem="Y"),
    ],
    "고객명": [_entry("고객명", "CUST_NM"), _entry("고객명", "CUST_NAME")],
    "폐기항목": [_entry("폐기항목", "OLD_ITEM", status="폐기")],
    "없는항목": [],
    # 2026-11-30 추천(suggested) 시험 — 같은 이름은 없고 비슷한 것만
    "주문일": [_entry("주문일시", "ORD_DTTM", status="폐기"), _entry("주문일자", "ORD_DT", dataLength=8)],
    "고객번호": [_entry("고객관리번호", "CUST_MGT_NO"), _entry("고객번호구분", "CUST_NO_TP")],
    "색상": [_entry("온도", "TEMP")],
    # 2026-11-30 넓혀 묻기 — 원래 말로는 0건, 꼬리를 바꾸거나 뒤 낱말로 물으면 나온다
    "고객ID": [],
    "고객 ID": [],
    "고객": [_entry("고객번호", "CUST_NO"), _entry("고객명", "CUST_NM")],
    "총주문금액": [],
    "총 주문 금액": [],
    "주문금액": [_entry("주문금액", "ORD_AMT", stdItemValueType="NUMBER", dataLength=18, decimalLength=2)],
    "금액": [_entry("주문금액", "ORD_AMT", stdItemValueType="NUMBER", dataLength=18, decimalLength=2), _entry("할인금액", "DC_AMT")],
}


def build_app(json_response: bool = False, host: str = "127.0.0.1"):
    """host 를 0.0.0.0 으로 주면 FastMCP 가 Host 헤더 검사(로컬 전용)를 끈다 — 컨테이너 옆에서 띄울 때."""
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("fake-posco-dd", stateless_http=True, json_response=json_response, host=host)

    @mcp.tool()
    def searchDataDictionary(keyword: str, languageCode: str = "KO") -> list[dict[str, Any]]:  # noqa: N802,N803
        """표준항목명 또는 표준항목ID 로 데이터 사전을 찾는다."""
        if keyword == "느림":
            time.sleep(3)
            return []
        if keyword in DATA:
            return DATA[keyword]
        # 진짜 도구처럼 표준항목명 · ID 가 정확히 같은 것도 찾는다(확정 API 가 다시 물을 때)
        seen, out = set(), []
        for rows in DATA.values():
            for e in rows:
                if keyword in (e["standardKoreanName"], e["standardEnglishId"]) and e["standardEnglishId"] not in seen:
                    seen.add(e["standardEnglishId"]); out.append(e)
        return out

    return mcp.streamable_http_app()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_in_thread(port: int | None = None, json_response: bool = False):
    """(서버, url) — 시험이 끝나면 server.should_exit = True."""
    import uvicorn

    port = port or free_port()
    config = uvicorn.Config(build_app(json_response), host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    return server, f"http://127.0.0.1:{port}/mcp"


if __name__ == "__main__":
    import uvicorn

    p = int(sys.argv[1]) if len(sys.argv) > 1 else 18029
    uvicorn.run(build_app(len(sys.argv) > 2 and sys.argv[2] == "json"), host="127.0.0.1", port=p)
