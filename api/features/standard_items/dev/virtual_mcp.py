"""가상 POSCO 표준항목 MCP — 사내망 밖(개발 PC)에서 표준항목 흐름을 눈으로 확인할 때 쓴다.

단위 시험용 가짜(`tests/fake_mcp_server.py`)는 키워드별로 정해 둔 답만 주지만, 이것은
**사전 파일 하나를 진짜처럼 찾는다** — 키워드가 표준항목명이나 표준항목ID 에 들어 있으면 돌려준다.
응답 모양(필드 12개 · `searchDataDictionary(keyword, languageCode)`)과 상태값(`A`)은
2026-11-27 포스코망 probe 에서 본 것과 같게 했다. 사용 안 함 값은 실물을 못 봐서 `D` 로 두었다.

    # 개발 PC (api 가 깔린 파이썬)
    python -m api.features.standard_items.dev.virtual_mcp --port 18030
    # 컨테이너 옆에서 — 이미지 robo-posco-architect-api 에 api/ 가 실려 있다
    docker run -d --name robo-vmcp -p 127.0.0.1:18030:18030 \
      ghcr.io/uengine-oss/robo-posco-architect-api:delivery \
      python -m api.features.standard_items.dev.virtual_mcp --host 0.0.0.0 --port 18030

    # 스택 .env
    ROBO_STANDARD_MCP_URL=http://host.docker.internal:18030/mcp
    ROBO_STANDARD_ACTIVE_STATUSES=A

사전을 바꾸려면 `--dict 내파일.json`(같은 모양의 목록). 항목을 고쳐도 서버를 다시 띄울 필요 없다 —
요청마다 파일 고친 시각을 보고 다시 읽는다. `--delay 0.3` 이면 매 응답을 그만큼 늦춘다(느린 망 흉내).
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_DICT = HERE / "virtual_dictionary.json"
FIELDS = (
    "standardKoreanName", "standardEnglishId", "stdItemValueType", "dataLength", "decimalLength",
    "codeItem", "mesUnitOfMeasure", "macroMicroItemType", "supervisoryDept", "standardItemStatus",
    "standardItemDefinitionContent", "standardItemManagementMethodExplanation",
)
MAX_ROWS = 20


class Dictionary:
    def __init__(self, path: Path):
        self.path = path
        self._mtime = -1.0
        self._rows: list[dict[str, Any]] = []

    def rows(self) -> list[dict[str, Any]]:
        m = os.path.getmtime(self.path)
        if m != self._mtime:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self._rows = [{f: r.get(f) for f in FIELDS} for r in raw]
            self._mtime = m
        return self._rows

    def search(self, keyword: str) -> list[dict[str, Any]]:
        k = "".join(str(keyword or "").split())
        if not k:
            return []
        ku = k.upper()
        hits = []
        for r in self.rows():
            name = "".join(str(r["standardKoreanName"] or "").split())
            eid = str(r["standardEnglishId"] or "").upper()
            if k in name or ku in eid:
                exact = name == k or eid == ku
                hits.append((0 if exact else 1, len(name), r))
        hits.sort(key=lambda t: (t[0], t[1]))
        return [r for _, _, r in hits[:MAX_ROWS]]


def build_app(dict_path: Path = DEFAULT_DICT, host: str = "127.0.0.1", delay: float = 0.0):
    from mcp.server.fastmcp import FastMCP

    d = Dictionary(dict_path)
    mcp = FastMCP("virtual-posco-dd", stateless_http=True, host=host)

    @mcp.tool()
    def searchDataDictionary(keyword: str, languageCode: str = "KO") -> list[dict[str, Any]]:  # noqa: N802,N803
        """표준항목명 또는 표준항목ID 로 데이터 사전을 찾는다."""
        if delay:
            time.sleep(delay)
        rows = d.search(keyword)
        print(f"[vmcp] {keyword!r} → {len(rows)}건", flush=True)
        return rows

    return mcp.streamable_http_app()


def main() -> None:
    import uvicorn

    ap = argparse.ArgumentParser(description="가상 POSCO 표준항목 MCP")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18030)
    ap.add_argument("--dict", type=Path, default=DEFAULT_DICT)
    ap.add_argument("--delay", type=float, default=0.0)
    a = ap.parse_args()
    print(f"[vmcp] 사전 {a.dict} · {len(Dictionary(a.dict).rows())}항목 · http://{a.host}:{a.port}/mcp", flush=True)
    uvicorn.run(build_app(a.dict, a.host, a.delay), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
