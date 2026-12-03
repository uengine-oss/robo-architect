"""llm-probe.py — 사내 LLM(pgpt) 동시 호출 처리량을 잰다. **architect-api 컨테이너 안에서** 돌린다.

    sudo docker exec -i robo-posco-web-architect-api-1 python - --levels 1,2,4,8,16 < perf/llm-probe.py

앱과 **같은 설정**(LLM_PROVIDER · LLM_MODEL · OPENAI_BASE_URL · 키 · 타임아웃)으로 `get_llm()` 을 부른다.
단 재시도는 끈다(max_retries=0) — 앱은 2번 다시 해서 429·타임아웃을 가린다. 여기서는 그대로 센다.

단계마다 동시 N 개를 `--rounds` 번 보낸다(한 단계 = N×rounds 호출). 요청은 짧게(답 ~150 토큰)
— 생성 워크플로의 한 호출보다 작다. 보는 것은 "N 을 올릴 때 한 호출 시간이 버티는가 · 몇에서 429/오류가
나는가" 이다. 모델 이름은 출력하지만 키 · 주소는 길이만 보인다.

옵션
  --levels 1,2,4,8,16   동시 수 단계
  --rounds 3            단계마다 몇 번(동시 N 개 × rounds)
  --max-tokens 150      답 길이 상한
  --long                입력을 ~3,000 토큰으로(생성 단계의 프롬프트 크기 흉내)
  --json out.json       결과를 파일로도(컨테이너 안 경로 — /tmp 를 쓰고 docker cp 로 꺼낸다)
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/app")

SHORT = "다음 문장을 한국어 한 문단(3문장)으로 요약하라: 도서관 회원은 책을 최대 5권까지 2주 동안 빌릴 수 있고, 연체하면 하루 100원의 연체료가 붙으며, 연체 중에는 새로 빌릴 수 없다."
LONG_UNIT = ("주문 관리 시스템 요구사항. 고객은 상품을 장바구니에 담고 주문한다. 주문은 결제 승인 뒤 확정되며, "
             "재고가 부족하면 주문이 보류된다. 배송은 확정된 주문에 대해 창고별로 나뉘어 시작된다. ")


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1)))))
    return xs[k]


def classify(exc: BaseException) -> str:
    code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    name = type(exc).__name__
    if code:
        return f"HTTP {code}"
    if "Timeout" in name:
        return "timeout"
    if "Connection" in name:
        return "connection"
    return name


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--levels", default="1,2,4,8,16")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--max-tokens", type=int, default=150)
    ap.add_argument("--long", action="store_true")
    ap.add_argument("--json")
    a = ap.parse_args()

    from api.platform.llm import get_llm

    base = os.environ.get("OPENAI_BASE_URL") or os.environ.get("OPENAI_API_BASE") or ""
    key = os.environ.get("OPENAI_API_KEY") or ""
    print(f"provider={os.environ.get('LLM_PROVIDER', 'openai')} model={os.environ.get('LLM_MODEL', '?')} "
          f"base_url=({len(base)}자) key=({len(key)}자)")

    prompt = (LONG_UNIT * 60 + "\n위 요구사항의 핵심 업무 규칙 3개를 한 줄씩 적어라.") if a.long else SHORT
    llm = get_llm(max_retries=0, max_tokens=a.max_tokens)

    # 첫 호출은 연결 · DNS · 인증 확인 — 실패면 단계를 돌지 않는다
    t = time.perf_counter()
    try:
        llm.invoke("ping 에 pong 한 단어로만 답하라: ping")
    except Exception as e:  # noqa: BLE001
        print(f"X 첫 호출 실패 — {classify(e)}: {str(e)[:200]}")
        return 1
    print(f"첫 호출 O {time.perf_counter() - t:.2f}s\n")

    lock = threading.Lock()
    results = []
    print(f"{'N':>3} {'호출':>4} {'성공':>4} {'p50':>6} {'p95':>6} {'최대':>6} {'처리량/분':>8} {'출력tok/s':>9}  오류")
    for n in [int(x) for x in a.levels.split(",") if x.strip()]:
        lat, errs, out_tok = [], {}, 0

        def one(_):
            nonlocal out_tok
            t0 = time.perf_counter()
            try:
                r = llm.invoke(prompt)
                dt = time.perf_counter() - t0
                u = getattr(r, "usage_metadata", None) or {}
                with lock:
                    lat.append(dt)
                    out_tok += int(u.get("output_tokens") or 0)
            except Exception as e:  # noqa: BLE001
                with lock:
                    k = classify(e)
                    errs[k] = errs.get(k, 0) + 1

        t_all = time.perf_counter()
        with ThreadPoolExecutor(max_workers=n) as pool:
            for _ in range(a.rounds):
                list(pool.map(one, range(n)))
        wall = time.perf_counter() - t_all
        total = n * a.rounds
        row = {
            "n": n, "calls": total, "ok": len(lat),
            "p50": pct(lat, 50), "p95": pct(lat, 95), "max": max(lat) if lat else None,
            "per_min": len(lat) / wall * 60 if wall else 0, "out_tok_per_s": out_tok / wall if wall else 0,
            "errors": errs, "wall": wall,
        }
        results.append(row)
        f = lambda v: f"{v:6.2f}" if v is not None else "     -"  # noqa: E731
        print(f"{n:>3} {total:>4} {len(lat):>4} {f(row['p50'])} {f(row['p95'])} {f(row['max'])} "
              f"{row['per_min']:>8.1f} {row['out_tok_per_s']:>9.1f}  {errs or ''}")
        if total and len(lat) == 0:
            print("  전부 실패 — 더 올리지 않는다")
            break

    print("\n읽는 법: N 을 두 배로 했을 때 p50 이 거의 그대로면 pgpt 가 동시에 받아 준다.")
    print("        p50 이 N 에 비례해 늘면 줄을 세운다(동시 처리 한도 ≈ 늘기 시작한 N).")
    print("        HTTP 429 · 503 · timeout 이 나는 N 이 사내 LLM 의 동시 한도다.")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "long": a.long,
                       "model": os.environ.get("LLM_MODEL"), "results": results}, fh, ensure_ascii=False, indent=2)
        print(f"→ {a.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
