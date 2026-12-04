"""pgpt 구조화 출력 스키마 시험 — 문서→BPM(_ExtractionResult) 이 pgpt 500 을 낼 때 원인 가르기(2026-12-04).

    sudo docker exec -i robo-posco-web-architect-api-1 python - < perf/schema-probe.py

짧은 문서 하나로 다섯 스키마를 한 번씩 보낸다(생성 없음 · LLM 5번).
실제 문서로:  sudo docker cp 문서.txt <api>:/tmp/doc.txt
              sudo docker exec -i <api> python - --doc /tmp/doc.txt < perf/schema-probe.py   (F·G·H·I · LLM 4번)
  F X      → 시스템 프롬프트(모델링 규칙) 쪽
  G X      → 문서 내용 쪽(표 · 특수문자)
  H 만 X, I O → 둘을 합친 크기 · 출력 길이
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


def run(name, schema, msgs):
    import time
    t = time.time()
    try:
        r = llm.with_structured_output(schema, method="function_calling").invoke(msgs)
        n = len(getattr(r, "processes", []) or []) if not isinstance(r, dict) else len(r.get("processes", []) or [])
        print("O", name, f"{time.time()-t:.0f}s", f"processes={n}")
    except Exception as e:
        print("X", name, f"{time.time()-t:.0f}s", "-", type(e).__name__, " ".join(str(e)[:400].split()))


# --doc <컨테이너 안 경로>: 실제 프롬프트 · 실제 문서를 섞어 어느 쪽에서 깨지는지 가른다.
if "--doc" in sys.argv:
    from api.platform.llm_messages import build_system_message
    text = open(sys.argv[sys.argv.index("--doc") + 1], encoding="utf-8", errors="replace").read()
    real_sys = build_system_message(m.EXTRACTION_SYSTEM_PROMPT)
    print(f"doc {len(text)}자 {text.count(chr(10))+1}줄 · 시스템 프롬프트 {len(real_sys.content)}자")
    NL = chr(10)
    real_doc = HumanMessage(content=f"문서:{NL}{NL}{text}{NL}{NL}추출하세요.")
    run("F 실제 프롬프트 + 짧은 문서", m._ExtractionResult, [real_sys, HumanMessage(content=DOC)])
    run("G 짧은 프롬프트 + 실제 문서", m._ExtractionResult, [SYS, real_doc])
    run("H 실제 프롬프트 + 실제 문서(앱과 같은 호출)", m._ExtractionResult, [real_sys, real_doc])
    half = text[: len(text) // 2]
    run("I 실제 프롬프트 + 문서 앞 절반", m._ExtractionResult,
        [real_sys, HumanMessage(content=f"문서:{NL}{NL}{half}{NL}{NL}추출하세요.")])
    sys.exit(0)

for name, schema in cases:
    run(name, schema, [SYS, HumanMessage(content=DOC)])
