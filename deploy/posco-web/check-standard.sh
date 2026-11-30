#!/usr/bin/env bash
# 표준항목(데이터 사전)이 설계에 붙었는지 한 줄로 본다 — AP 서버(통합이면 그 서버)에서.
#
#   bash check-standard.sh            # 컨테이너 값 · MCP 닿는지 · Property 의 표준 상태 집계 · 예시
#   bash check-standard.sh 주문번호   # 위 + 그 이름으로 MCP 한 건 조회(probe-standard-mcp.py 를 컨테이너 안에서)
#
# 읽기만 한다. 2026-11-27 포스코망에서 같은 확인을 긴 python 으로 치다 못 끝낸 것을 대신한다.
# 표준 칸은 **MCP 를 켠 뒤 새로 만든** 속성에만 생긴다(속성 생성 단계에서 조회한다).
set -euo pipefail
cd "$(dirname "$0")"
PROJ=${COMPOSE_PROJECT_NAME:-robo-posco-web}
API=$PROJ-architect-api-1
DOCKER=(sudo docker); [[ $(id -u) == 0 ]] && DOCKER=(docker)
command -v sudo >/dev/null || DOCKER=(docker)

"${DOCKER[@]}" inspect "$API" >/dev/null 2>&1 || { echo "✖ $API 가 없다 — AP 서버(통합이면 그 서버)에서 돌린다" >&2; exit 1; }

echo "== 컨테이너 값"
"${DOCKER[@]}" exec "$API" sh -c 'echo "  ROBO_STANDARD_MCP_URL=${ROBO_STANDARD_MCP_URL:-(비어 있음 → 꺼짐)}"; echo "  ROBO_STANDARD_ACTIVE_STATUSES=${ROBO_STANDARD_ACTIVE_STATUSES:-(비어 있음 → 코드 기본 목록)}"'

if [[ -n ${1:-} ]]; then
  echo "== MCP 한 건 조회: $1 (컨테이너 안)"
  "${DOCKER[@]}" exec -i "$API" python - "$@" < probe-standard-mcp.py | sed 's/^/  /'
fi

echo "== 프로젝트별 Property 의 표준 상태"
"${DOCKER[@]}" exec -i -w /app "$API" python - <<'PY'
import os, sys
from neo4j import GraphDatabase
import logging; logging.disable(logging.WARNING)
from api.platform import pg

# 설계는 프로젝트마다 graph 가 따로다(app_projects.graph). 기본 NEO4J_DATABASE 만 보면 0 으로 나온다.
projects = pg.query("SELECT graph, coalesce(value->>'displayName', value->>'serviceName') AS name, updated_at FROM public.app_projects ORDER BY updated_at DESC")
if not projects:
    print("  프로젝트가 없다"); sys.exit(0)
d = GraphDatabase.driver(os.environ["NEO4J_URI"], auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]))
# AGE 게이트웨이에서도 도는 꼴로만 쓴다(OPTIONAL MATCH · 패턴 컴프리헨션 · COUNT{} 없이).
try:
    for pr in projects[:10]:
        g = pr["graph"]
        try:
            with d.session(database=g) as s:
                total = s.run("MATCH (p:Property) RETURN count(p) AS n").single()["n"]
                rows = list(s.run("MATCH (p:Property) WHERE p.standardMatch IS NOT NULL "
                                  "RETURN p.standardMatch AS m, count(p) AS n"))
                ex = list(s.run("MATCH (p:Property) WHERE p.standardMatch IS NOT NULL "
                                "RETURN p.displayName AS dn, p.name AS name, p.standardMatch AS m, p.standardId AS id, "
                                "p.standardValueType AS t, p.standardDataLength AS len, p.standardNote AS note LIMIT 5"))
        except Exception as e:  # noqa: BLE001
            print(f"  {pr['name'] or g}: ✖ {type(e).__name__} {str(e)[:120]}"); continue
        marked = sum(r["n"] for r in rows)
        dist = " · ".join(f"{r['m']} {r['n']}" for r in sorted(rows, key=lambda r: -r["n"])) or "-"
        print(f"  {pr['name'] or g}  ({str(pr['updated_at'])[:16]})  Property {total} · 표준 상태 {marked}  [{dist}]")
        if total and not marked:
            print("    ⚠ 표준 상태가 없다 — MCP 를 켜기 전에 만든 설계이거나, 켠 뒤 새로 만들지 않았다")
        for r in ex:
            detail = f"{r['id']} {r['t'] or ''} {'' if r['len'] is None else r['len']}".strip() if r["id"] else (r["note"] or "")
            print(f"      {(r['dn'] or r['name'] or '?'):<20} {r['m']:<11} {detail}")
    if len(projects) > 10:
        print(f"  … 최근 10개만 — 전체 {len(projects)}")
finally:
    d.close()
PY
