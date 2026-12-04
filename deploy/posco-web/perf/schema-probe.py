"""pgpt 구조화 출력 스키마 시험 — 문서→BPM(_ExtractionResult) 이 pgpt 500 을 낼 때 원인 가르기(2026-12-04).

    sudo docker exec -i robo-posco-web-architect-api-1 python - < perf/schema-probe.py

짧은 문서 하나로 다섯 스키마를 한 번씩 보낸다(생성 없음 · LLM 5번).
  A·C X, B·D O → maxItems 를 pgpt 가 못 받는다
  C·D X, E O   → 중첩 스키마의 default
  C·D·E X      → 중첩 깊이 · 크기
  모두 O       → 문서 길이 · 프롬프트 크기 쪽
"""
import sys, json, copy
sys.path.insert(0, "/app")
from langchain_core.messages import HumanMessage, SystemMessage
from api.platform.llm import get_llm
from api.features.ingestion.hybrid.document_to_bpm import entity_extractor as m

DOC = "문서: 신청자가 신청서를 제출하면 담당자가 서류를 검토하고, 적합하면 승인자가 승인하고 부적합하면 반려한다."
SYS = SystemMessage(content="업무 문서에서 프로세스를 추출하세요.")

def strip(s, keys):
    s = copy.deepcopy(s)
    def walk(o):
        if isinstance(o, dict):
            for k in keys: o.pop(k, None)
            for v in o.values(): walk(v)
        elif isinstance(o, list):
            for v in o: walk(v)
    walk(s); return s

full = m._ExtractionResult.model_json_schema()
ident = m._ProcessIdentity.model_json_schema()
cases = [
    ("A Identity 원래(maxItems)", m._ProcessIdentity),
    ("B Identity maxItems 뺌", strip(ident, ["maxItems"])),
    ("C Extraction 원래", m._ExtractionResult),
    ("D Extraction maxItems 뺌", strip(full, ["maxItems"])),
    ("E Extraction maxItems·default 뺌", strip(full, ["maxItems", "default"])),
]
llm = get_llm(max_retries=0)
for name, schema in cases:
    try:
        r = llm.with_structured_output(schema, method="function_calling").invoke([SYS, HumanMessage(content=DOC)])
        print("O", name)
    except Exception as e:
        print("X", name, "-", type(e).__name__, str(e)[:160].replace("\n", " "))
