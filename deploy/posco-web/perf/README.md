# 사내망 성능 점검 — 생성 워크플로 동시 실행

질문: **여러 사람이 동시에 "생성"을 돌리면 버티는가, 막히면 어디서 막히는가(우리 서버 vs 사내 LLM).**

생성 한 번은 LLM 호출 수십~수백 번이다. 한 실행 안에서도 3~4개씩 나란히 부른다
(`user_stories` 3 · `llm_bridge` 4 — 실행마다 따로 센다). 그래서 N 명이 동시에 돌리면
LLM 에는 대략 **3N~4N 개가 한꺼번에** 간다. API 는 프로세스 하나(uvicorn)라 LLM 을 기다리는 동안은
가볍지만, 그 사이 동기 DB 일이 많으면 화면 요청까지 느려진다.

그래서 둘을 따로 잰다.

| 도구 | 무엇을 | 어디서 |
|---|---|---|
| `llm-probe.py` | 사내 LLM 에 동시 N 개 짧은 호출 — 몇 개까지 같은 속도로 받나, 몇에서 429·timeout 이 나나 | architect-api 컨테이너 안(앱과 같은 설정) |
| `workflow-load.py` | 실제 생성을 N 개 동시에 — 총 시간 · 실패 · 그동안 `/api/health` 지연 | AP 서버(python3) 또는 컨테이너 안 |

## 0. 준비 (AP 서버)

```bash
cd ~/robo-architect/deploy/posco-web        # 저장소 폴더(서버마다 다를 수 있다)
API=robo-posco-web-architect-api-1
```

## 1. LLM 동시 처리량 — 먼저 (몇 분 · 생성 없음)

```bash
sudo docker exec -i $API python - --levels 1,2,4,8,16 --rounds 3 < perf/llm-probe.py
sudo docker exec -i $API python - --levels 1,4,8,16 --rounds 2 --long < perf/llm-probe.py   # 긴 입력(~3천 토큰)
```

- N 을 두 배로 했을 때 **p50 이 그대로** → pgpt 가 나란히 받는다.
- **p50 이 N 에 비례해 늘면** 줄을 세운다 → 동시 처리 한도 ≈ 늘기 시작한 N.
- **HTTP 429 · 503 · timeout** 이 처음 나는 N = 사내 LLM 의 동시 한도. 앱은 재시도 2번으로 이것을 가리므로
  화면에서는 "느려짐" 으로만 보인다.

## 2. 생성 동시 실행

토큰 — 화면에 로그인한 브라우저에서 개발자 도구(F12) 콘솔:

```js
sessionStorage.getItem('robo.auth.token')
```

```bash
read -rs ROBO_TOKEN; export ROBO_TOKEN       # 붙여 넣고 Enter (화면·기록에 안 남는다)

python3 perf/workflow-load.py run --n 1 --phases       # 기준 — 하나 도는 시간
python3 perf/workflow-load.py run --n 2 --reuse
python3 perf/workflow-load.py run --n 4 --reuse --json n4.json
python3 perf/workflow-load.py run --n 8 --reuse        # 앞 단계가 버티면
```

- 처음(`--reuse` 없이)은 시험 프로젝트 `perf-월일-시분-번호` 를 N 개 **새로 만든다**. 목록은 `perf-projects.tsv`.
  `--reuse` 는 그 목록의 것만 다시 쓴다(그 안을 지우고 다시 생성) — **남의 프로젝트에는 손대지 않는다.**
  `--n` 을 늘릴 때 목록이 모자라면 한 번 `--reuse` 없이 돌려 채운다.
- 문서: 내장 예시(정비 관리 요구사항 ~640자, 한 번 몇 분). 실제 크기로 보려면 `--file 요구사항.txt`(UTF-8).
- 앱은 LLM 답을 캐시한다(기본 켜짐). 같은 문서면 두 번째부터 캐시에서 나와 시간이 거짓으로 짧다 —
  그래서 실행마다 문서 끝에 관리번호 한 줄을 달리 단다. `--same-doc` 은 일부러 같은 문서
  (12-03 이 PC 에서: 같은 문서 동시 2개 → 캐시 같은 키 동시 쓰기로 **한쪽 생성이 실패**. 앱 고침
  `langchain_cache.py` 가 든 판부터는 경고만 남고 지나간다).
- 서버에 python3 가 없으면 컨테이너 안에서(같은 망의 web 으로 — nginx 를 거친다):

  ```bash
  sudo docker exec -i -e ROBO_TOKEN $API python - run --n 4 --base http://web:8080 \
      --state /tmp/perf-projects.tsv < perf/workflow-load.py
  ```
- 다른 창에서 같은 시간에: `sudo docker stats --no-stream` (몇 번) — API · graph-db CPU · 메모리.
- 토큰 유효 시간이 지나면 401 — 화면에서 다시 로그인해 새로 복사한다.

읽는 법

- N=1 의 총 시간이 기준. **N 을 올려도 총 시간이 비슷** → 나란히 처리된다(여유 있음).
- **N 에 비례해 늘면** 어딘가 줄을 선다. 1 의 결과에서 같은 동시 수(≈3N)의 p50 이 함께 늘었으면 **LLM 쪽**,
  LLM 은 그대로인데 생성만 늘었으면 **우리 서버 쪽**(DB · 프로세스 하나).
- `/api/health` p95 가 수백 ms 를 넘으면 API 이벤트 루프가 막힌 것 — 그 시간에 다른 사람 화면도 느리다.
- `error` 로 끝난 실행은 옆에 메시지가 나온다(429 · timeout 이면 LLM 한도).

## 3. 정리

```bash
python3 perf/workflow-load.py cleanup        # perf-projects.tsv 의 시험 프로젝트만 지운다(설계·분석 graph 함께)
```

결과(표 두 개 · `--json` 파일)를 넘겨주면 다음 할 일(동시 실행 수 제한 · 세마포어 조정 · LLM 한도 요청)을 정한다.
