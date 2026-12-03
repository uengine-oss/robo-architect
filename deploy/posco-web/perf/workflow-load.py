"""workflow-load.py — 생성 워크플로(요구사항 → 설계)를 **N 개 동시에** 돌려 걸린 시간 · 실패를 잰다.

화면이 하는 것과 같은 길로 간다: 프로젝트 만들기 → `/api/ingest/upload` → `/api/ingest/stream/<id>`(SSE).
표준 라이브러리만 쓴다 — AP 서버의 python3 로도, architect-api 컨테이너 안에서도 돈다.

    # 토큰: 화면에 로그인한 브라우저 개발자 도구 콘솔에서  sessionStorage.getItem('robo.auth.token')
    read -rs ROBO_TOKEN; export ROBO_TOKEN          # 붙여 넣고 Enter(화면에 안 보인다)

    python3 perf/workflow-load.py run --n 1          # 먼저 하나 — 한 번 도는 시간(기준)
    python3 perf/workflow-load.py run --n 4          # 넷 동시
    python3 perf/workflow-load.py run --n 4 --reuse  # 앞서 만든 시험 프로젝트를 다시 쓴다(새로 안 만든다)
    python3 perf/workflow-load.py cleanup            # 이 도구가 만든 시험 프로젝트만 지운다

    # python3 가 없으면 컨테이너 안에서(같은 망의 web 으로 — nginx 를 거친다):
    sudo docker exec -i -e ROBO_TOKEN robo-posco-web-architect-api-1 \
        python - run --n 4 --base http://web:8080 --state /tmp/perf-projects.tsv < perf/workflow-load.py

지키는 것
  - **남의 프로젝트에는 손대지 않는다.** 새 프로젝트(`perf-…`)를 만들어 거기서만 돌린다.
    `--reuse` · `cleanup` 은 이 도구가 적어 둔 목록(--state)에 있는 것만 다룬다.
  - 생성은 비어 있지 않은 프로젝트를 지우고 시작한다 — 그래서 replaceAck 는 목록에 있는 시험 프로젝트에만 보낸다.
  - 토큰은 출력하지 않는다(길이만).

내는 것: 실행마다 총 시간 · 끝 상태 · 단계별 시간 · 토큰, 전체 벽시계 시간, 그동안 `/api/health` 지연
(p50/p95/최대 — 서버 이벤트 루프가 막히는지). `--json` 으로 파일로도.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import threading
import time
import uuid
from urllib.parse import quote, urlsplit

SAMPLE = """\
[사내 장비 정비 관리 시스템 요구사항]

1. 설비 등록: 설비 담당자는 설비(설비코드, 설비명, 설치 위치, 도입일, 관리 부서)를 등록하고 수정한다.
   설비코드는 공장코드-라인-일련번호 형식이며 중복될 수 없다.
2. 정비 요청: 현장 작업자는 고장이나 이상을 발견하면 정비 요청을 올린다. 요청에는 설비, 증상, 긴급도(긴급/보통/낮음),
   사진을 첨부할 수 있다. 긴급 요청은 정비 반장에게 즉시 알림이 간다.
3. 작업 배정: 정비 반장은 요청을 검토해 정비원에게 배정하거나 반려한다. 반려 시 사유를 남긴다.
   한 정비원에게 동시에 진행 중인 작업은 3건을 넘을 수 없다.
4. 정비 수행: 정비원은 작업을 시작·완료 처리하고, 사용한 부품과 수량, 작업 시간을 기록한다.
   부품을 쓰면 부품 재고가 줄고, 안전 재고 아래로 내려가면 구매 담당자에게 발주 요청이 생성된다.
5. 완료 확인: 요청한 작업자가 결과를 확인하면 요청이 종결된다. 7일 안에 확인하지 않으면 자동 종결된다.
6. 예방 정비: 설비마다 예방 정비 주기(일 단위)를 정하면, 주기가 돌아올 때 정비 요청이 자동으로 생성된다.
7. 조회와 보고: 관리자는 설비별 고장 횟수, 평균 수리 시간(MTTR), 평균 고장 간격(MTBF)을 월별로 조회한다.
"""


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[max(0, min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1)))))]


class Api:
    def __init__(self, base: str, token: str, timeout: float = 60):
        u = urlsplit(base)
        self.https = u.scheme == "https"
        self.host = u.hostname
        self.port = u.port or (443 if self.https else 80)
        self.prefix = u.path.rstrip("/")
        self.token = token
        self.timeout = timeout

    def conn(self, timeout=None):
        cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        return cls(self.host, self.port, timeout=timeout or self.timeout)

    def headers(self, graph=None, extra=None):
        h = {"Authorization": f"Bearer {self.token}"}
        if graph:
            h["X-Project-Graph"] = graph
        h.update(extra or {})
        return h

    def call(self, method, path, body=None, graph=None, ctype="application/json", timeout=None):
        c = self.conn(timeout)
        data = json.dumps(body).encode() if (body is not None and ctype == "application/json") else body
        h = self.headers(graph, {"Content-Type": ctype} if data is not None else None)
        c.request(method, self.prefix + path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            js = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            js = {"raw": raw[:300].decode("utf-8", "replace")}
        return r.status, js


def multipart(fields: dict) -> tuple[bytes, str]:
    b = uuid.uuid4().hex
    out = []
    for k, v in fields.items():
        out.append(f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8"))
    out.append(f"--{b}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={b}"


def load_state(path):
    rows = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                p = line.rstrip("\n").split("\t")
                if len(p) >= 2 and p[0]:
                    rows.append((p[0], p[1]))
    return rows


def run_one(api: Api, idx: int, graph: str, text: str, ack: bool, deadline: float, out: dict, go: threading.Event):
    rec = out[idx] = {"graph": graph, "status": "waiting", "phases": [], "error": None}
    go.wait()
    t0 = time.time()
    rec["start"] = t0
    try:
        body, ctype = multipart({"text": text, "display_language": "ko", "source_type": "rfp",
                                 "ui_generation_mode": "html"})
        path = "/api/ingest/upload" + ("?replaceAck=true" if ack else "")
        st, js = api.call("POST", path, body=body, graph=graph, ctype=ctype, timeout=120)
        if st != 200:
            rec.update(status=f"upload HTTP {st}", error=str(js)[:300])
            return
        sid = js["session_id"]
        rec["upload_s"] = time.time() - t0

        c = api.conn(timeout=300)  # 이벤트 사이 최대 대기(서버는 15초마다 ping 을 보낸다)
        c.request("GET", f"{api.prefix}/api/ingest/stream/{quote(sid)}",
                  headers=api.headers(graph, {"Accept": "text/event-stream"}))
        r = c.getresponse()
        if r.status != 200:
            rec.update(status=f"stream HTTP {r.status}", error=r.read()[:300].decode("utf-8", "replace"))
            return
        cur, cur_t, data_buf = None, time.time(), []
        rec["status"] = "running"
        while time.time() < deadline:
            line = r.readline()
            if not line:
                rec["status"] = "stream closed"
                break
            line = line.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                data_buf.append(line[5:].lstrip())
                continue
            if line or not data_buf:
                continue
            try:
                ev = json.loads("\n".join(data_buf))
            except ValueError:
                ev = {}
            data_buf = []
            ph = ev.get("phase")
            if ev.get("tokens"):
                rec["tokens"] = ev["tokens"].get("total")
            rec["progress"] = ev.get("progress")
            if ph and ph != cur:
                now = time.time()
                if cur:
                    rec["phases"].append((cur, round(now - cur_t, 1)))
                cur, cur_t = ph, now
            if ph in ("complete", "error"):
                rec["status"] = ph
                if ph == "error":
                    rec["error"] = ((ev.get("message") or "").splitlines() or [""])[0][:200]
                break
        else:
            rec["status"] = "timeout"
        c.close()
    except Exception as e:  # noqa: BLE001
        rec.update(status="exception", error=f"{type(e).__name__}: {str(e)[:200]}")
    finally:
        rec["total_s"] = round(time.time() - t0, 1)


def health_watch(api: Api, stop: threading.Event, lat: list, fails: list):
    while not stop.is_set():
        t = time.perf_counter()
        try:
            c = api.conn(timeout=10)
            c.request("GET", api.prefix + "/api/health")
            c.getresponse().read()
            c.close()
            lat.append((time.perf_counter() - t) * 1000)
        except Exception:  # noqa: BLE001
            fails.append(time.time())
        stop.wait(2)


def cmd_run(a, api: Api) -> int:
    text = open(a.file, encoding="utf-8").read() if a.file else SAMPLE
    graphs: list[tuple[str, bool]] = []
    if a.reuse:
        mine = load_state(a.state)
        if len(mine) < a.n:
            print(f"X --reuse 인데 {a.state} 에 시험 프로젝트가 {len(mine)}개뿐 — 먼저 --reuse 없이 돌린다")
            return 1
        graphs = [(g, True) for g, _ in mine[: a.n]]  # 우리가 만든 것만 — 지우고 다시 생성해도 된다
    else:
        stamp = time.strftime("%m%d-%H%M")
        for i in range(a.n):
            name = f"perf-{stamp}-{i + 1}"
            st, js = api.call("POST", "/api/projects", {"name": name})
            g = (js or {}).get("graph") if st == 200 else None
            if not g:
                print(f"X 프로젝트 만들기 실패 HTTP {st}: {str(js)[:200]}")
                return 1
            with open(a.state, "a", encoding="utf-8") as fh:
                fh.write(f"{g}\t{name}\n")
            graphs.append((g, False))
            print(f"  프로젝트 {name} → {g}")

    print(f"\n동시 {a.n}개 시작 — 문서 {len(text)}자 · 제한 {a.timeout}s")
    out: dict = {}
    go = threading.Event()
    deadline = time.time() + a.timeout
    # 앱은 LLM 답을 캐시한다(기본 켜짐) — 같은 문서면 두 번째부터 캐시에서 나와 시간이 거짓으로 짧다.
    # 실행마다 끝에 문서 번호 한 줄을 달아 프롬프트를 다르게 한다. --same-doc 은 일부러 같게(동시 같은 문서 시험).
    run_tag = uuid.uuid4().hex[:8]
    texts = [text if a.same_doc else f"{text}\n\n(문서 관리번호: PM-{run_tag}-{i + 1})\n" for i in range(len(graphs))]
    ths = [threading.Thread(target=run_one, args=(api, i, g, texts[i], ack, deadline, out, go), daemon=True)
           for i, (g, ack) in enumerate(graphs)]
    for t in ths:
        t.start()
    stop, hl, hf = threading.Event(), [], []
    hw = threading.Thread(target=health_watch, args=(api, stop, hl, hf), daemon=True)
    hw.start()
    t0 = time.time()
    go.set()
    while any(t.is_alive() for t in ths):
        time.sleep(15)
        line = " · ".join(f"{i + 1}:{out[i].get('status')}/{out[i].get('progress') or 0}%"
                          for i in sorted(out))
        print(f"  {time.time() - t0:6.0f}s  {line}", flush=True)
    wall = time.time() - t0
    stop.set()

    print(f"\n결과 — 동시 {a.n} · 벽시계 {wall:.0f}s")
    ok = 0
    for i in sorted(out):
        r = out[i]
        ok += r["status"] == "complete"
        print(f"  [{i + 1}] {r['status']:<10} {r.get('total_s', 0):7.1f}s  토큰 {r.get('tokens') or '-'}"
              + (f"  ← {r['error']}" if r.get("error") else ""))
        if a.phases:
            for ph, s in r["phases"]:
                print(f"        {ph:<26} {s:7.1f}s")
    tot = [out[i]["total_s"] for i in out if out[i]["status"] == "complete"]
    print(f"  성공 {ok}/{a.n} · 성공한 것 시간 p50 {pct(tot, 50) or '-'}s · 최대 {max(tot) if tot else '-'}s")
    print(f"  /api/health 지연(2초마다 {len(hl)}번) p50 {pct(hl, 50) or 0:.0f} · p95 {pct(hl, 95) or 0:.0f} · "
          f"최대 {max(hl) if hl else 0:.0f} ms · 실패 {len(hf)}")
    print("\n읽는 법: N=1 의 총 시간이 기준이다. N 을 올려 총 시간이 비슷하면 서버·LLM 이 나란히 처리한다.")
    print("        N 에 비례해 늘면 어딘가 줄을 선다 — llm-probe.py 의 같은 N 결과와 대 보면 LLM 쪽인지 갈린다.")
    print("        /api/health 가 수백 ms 를 넘으면 API 프로세스(이벤트 루프)가 막힌 것 — 화면도 느려진다.")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "n": a.n, "wall": wall, "doc_chars": len(text),
                       "runs": out, "health_ms": hl, "health_fail": len(hf)}, fh, ensure_ascii=False, indent=2)
        print(f"→ {a.json}")
    return 0 if ok == a.n else 2


def cmd_cleanup(a, api: Api) -> int:
    mine = load_state(a.state)
    if not mine:
        print(f"{a.state} 에 지울 시험 프로젝트가 없다")
        return 0
    left = []
    for g, name in mine:
        if not name.startswith("perf-"):
            left.append((g, name))
            continue
        st, js = api.call("DELETE", f"/api/projects/{quote(g)}?confirm={quote(name)}")
        print(f"  {name} ({g}) → HTTP {st}" + ("" if st == 200 else f" {str(js)[:150]}"))
        if st not in (200, 404):
            left.append((g, name))
    with open(a.state, "w", encoding="utf-8") as fh:
        fh.writelines(f"{g}\t{n}\n" for g, n in left)
    return 0 if not left else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "cleanup"])
    ap.add_argument("--base", default=os.environ.get("ROBO_BASE", "http://127.0.0.1:8080"))
    ap.add_argument("--n", type=int, default=1)
    ap.add_argument("--file", help="요구사항 문서(UTF-8 텍스트). 없으면 내장 예시(정비 관리 · 약 900자)")
    ap.add_argument("--reuse", action="store_true", help="--state 의 시험 프로젝트를 다시 쓴다")
    ap.add_argument("--state", default="perf-projects.tsv", help="이 도구가 만든 프로젝트 목록")
    ap.add_argument("--timeout", type=int, default=3600)
    ap.add_argument("--phases", action="store_true", help="실행마다 단계별 시간도 보인다")
    ap.add_argument("--same-doc", action="store_true",
                    help="모든 실행에 똑같은 문서(캐시 적중 · 동시 같은 문서 시험). 기본은 실행마다 번호를 달리 단다")
    ap.add_argument("--json")
    a = ap.parse_args()

    token = (os.environ.get("ROBO_TOKEN") or "").strip()
    if not token:
        print("ROBO_TOKEN 이 없다 — read -rs ROBO_TOKEN; export ROBO_TOKEN")
        return 1
    api = Api(a.base, token)
    try:
        st, me = api.call("GET", "/api/auth/me")
    except Exception as e:  # noqa: BLE001
        print(f"X {a.base} 에 닿지 않는다 — {type(e).__name__}: {e}")
        return 1
    user = (me or {}).get("user") or {}
    if st != 200 or not (me or {}).get("authenticated"):
        print(f"X 토큰이 안 통한다(HTTP {st}, 토큰 {len(token)}자) — 화면에서 다시 로그인한 뒤 새로 복사한다")
        return 1
    print(f"{a.base} · 사용자 {user.get('displayName') or user.get('name') or user.get('loginId') or '?'} · 토큰 {len(token)}자")
    return cmd_run(a, api) if a.cmd == "run" else cmd_cleanup(a, api)


if __name__ == "__main__":
    sys.exit(main())
