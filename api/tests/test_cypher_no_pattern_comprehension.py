"""AGE 게이트웨이는 패턴 컴프리헨션 · `COLLECT { … }` · `EXISTS { … }` · `COUNT { … }` 를 받지 않는다
("a pattern comprehension or COLLECT { … } is not supported on the AGE backend").
Neo4j · Ontological 은 받아서 놓치기 쉽다 — 11-26 AGE 판 화면 시험에서 BPM 탐색의 룰 추출이 이것으로
통째로 빈 목록이 되어 "매핑 가능한 룰을 찾지 못했습니다" 로 막혔다.
관계마다 질의를 나눠 파이썬에서 합친다(`ingestion/hybrid/routine_neighbors.py`).
"""
import re
from pathlib import Path

API = Path(__file__).resolve().parents[1]
QUERY = re.compile(r"(\"\"\"|''')(.*?)\1", re.S)
FORBIDDEN = re.compile(
    r"\[\s*\(\s*[A-Za-z_]\w*\s*\)\s*<?-"      # [(f)-…  /  [(f)<-…  — 패턴 컴프리헨션
    r"|\b(?:COLLECT|EXISTS|COUNT)\s*\{",       # 서브쿼리 식
    re.I,
)


def _hits(src: str) -> list[int]:
    out = []
    for m in QUERY.finditer(src):
        q = re.sub(r"//[^\n]*", "", m.group(2))
        if "MATCH" not in q and "RETURN" not in q:
            continue
        if FORBIDDEN.search(q):
            out.append(src[: m.start()].count("\n") + 1)
    return out


def test_no_pattern_comprehension_in_api_queries():
    hits = []
    for path in API.rglob("*.py"):
        if "tests" in path.parts or path.name.startswith("test_"):
            continue
        for line in _hits(path.read_text(encoding="utf-8", errors="ignore")):
            hits.append(f"{path.relative_to(API)}:{line}")
    assert hits == []


def test_detector():
    assert _hits('q = """MATCH (f) RETURN [(f)-[:R]->(t) | t.name] AS x"""')
    assert _hits('q = """MATCH (f) RETURN [(f)<-[:R]-(t) | t.name] AS x"""')
    assert _hits('q = """MATCH (f) WHERE EXISTS { (f)-->() } RETURN f"""')
    assert not _hits('q = """MATCH (f) RETURN [x IN f.list | x] AS y"""')   # 목록 컴프리헨션은 된다
    assert not _hits('q = """// [(f)-[:R]->(t) | t]\nMATCH (f) RETURN f"""')
