# 표준 항목(데이터 사전) — 설계 단계에 붙이기

## 어디에

속성 생성 단계 `generate_properties_phase`(`api/features/ingestion/workflow/phases/properties.py`)가
LLM 결과 행을 `upsert_properties_bulk` 로 저장하기 **직전**에 `annotate_property_rows(rows)` 를 부른다.
애그리거트 묶음·ReadModel 묶음 두 곳. 저장은 `neo4j_ops/properties.py` 가 표준 칸이 있는 행만
따로 한 번 더 쓴다(공급원이 꺼져 있으면 그 쿼리는 돌지 않고, 예전 값도 그대로다).

## 어떤 모양으로

```
StandardItemProvider.search(keyword) -> StandardLookup(items, source, checked_at, error)
   └ 고객 확장이 `registry.standard_item_providers[<이름>] = 공급원(url)` 로 꽂는다
     (예: 고객 사내 표준 사전 MCP — 코드는 고객 private 확장 저장소에 있다)
   └ tests/fake_provider.py      코어 시험용 메모리 공급원
```

공급원 고르기는 `annotate.get_standard_provider()` 한 곳:
`ROBO_STANDARD_MCP_URL`(공급원 주소)이 있고 꽂힌 공급원이 있으면 켠다. 여럿이면 `ROBO_STANDARD_PROVIDER` 로 고른다.
주소만 있고 꽂힌 공급원이 없으면 꺼진 것과 같고 WARN 로그를 한 번 남긴다.

## 맞추는 규칙 (`matching.py`)

| 경우 | `standardMatch` | 표준 칸 |
|---|---|---|
| 이름(빈칸 무시)이 정확히 같은 것 1건 + 사용 중 | `matched` | 채운다 |
| 그 밖 — 사용 중인 것 가운데 1위 점수가 `SUGGEST_MIN_SCORE`(0.5) 이상 (2026-11-30) | `suggested` | **1위로 채운다**, `standardScore` · 후보 목록 |
| 사용 중인 후보 없음 · 1위 점수가 낮음 | `candidates` | 비움, 후보 목록 |
| 0건 | `not_found` | 비움 |
| 연결 실패 · 시간 초과 | `unverified` | 비움, `standardNote` 에 이유 |
| 사람이 화면에서 확정 | `confirmed` | 고른 것 — **다시 생성해도 덮지 않는다**(저장 쿼리가 건너뛴다) |

점수(`name_similarity` · `score_item`): 정확히 같음 1.0 · 앞이나 뒤가 같음 0.7~0.9 · 가운데 포함 0.55 이상 ·
그 밖 글자 짝(bigram) 겹침 × 0.6. 사용 중이 아닌 것은 × 0.5 이고 **자동으로 고르지 않는다**. 같은 점수는
공급원 순서. 이름(`name` · `displayName`)은 `suggested` 에서도 바꾸지 않는다 — 확정할 때 사람이 바꾼다.

조회 키워드는 `displayName`(한글). 빈칸을 뺀 꼴(`주문 번호` → `주문번호`)을 먼저 묻는다.
"사용 중" 판정은 `is_active_status` 한 곳 — 기본 목록은 상수, `.env` `ROBO_STANDARD_ACTIVE_STATUSES` 로 덮는다
(사내망 MCP 는 `A`).

## Property 노드에 생기는 칸

`standardMatch` `standardId` `standardName` `standardValueType` `standardDataLength`
`standardDecimalLength` `standardCodeItem` `standardCandidates`(`이름|ID|상태` 목록)
`standardCandidatesJson`(점수 · 사용 여부 · 값유형 · 자리수까지 든 JSON — 화면이 읽는다) `standardScore`
`standardNote` `standardSource` `standardCheckedAt` — 신규 라벨·관계 없음.

## 미룬 것 — 화면 · 서비스설계서

- 속성 패널(Data 탭 `AggregatePanel` 의 속성 행)에 배지: `matched` = 표준ID, `candidates` = "후보 N",
  `unverified` = "표준 미확인". 후보를 골라 확정하는 동작은 사람 몫(지어내지 않는다).
- 서비스설계서(deliverables) 데이터 항목 표에 표준항목ID · 값유형 · 자리수 · 소수 · 코드항목 · 출처 열.
- 속성을 읽는 API 는 `Property` 노드 칸을 그대로 내므로 읽기 쪽은 칸 추가만으로 닿는다 — 확인 필요.
- `upsert_properties_bulk` 호출자는 위 두 곳뿐이다(2026-11-16 grep). 속성을 사람이 고치는 경로는 표준을 다시 묻지 않는다 — 필요하면 그때 붙인다.
