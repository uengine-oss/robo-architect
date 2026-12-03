#!/usr/bin/env bash
# update.sh <release-tag> [asset] — **사내 서버에서** 새 판을 받아 바꿔 띄운다. 운영-업데이트-가이드.md §3
#
#   bash update.sh posco-web-images-2026-11-20            # images.tar 를 받는다
#   bash update.sh posco-web-images-2026-11-20 api.tar    # 자산 이름이 다르면
#   bash update.sh --no-images                            # yml·가이드만 바뀐 판 (git pull + up)
#   bash update.sh split.db posco-web-images-2026-11-24   # 분할(포스코망) — DB 서버 먼저
#   bash update.sh split.ap posco-web-images-2026-11-24   #               — 그다음 AP 서버
#
#   OFFLINE=1 bash update.sh split.db posco-web-images-…  # github 에 못 닿는 서버 — 아래
#
# OFFLINE=1: git pull · curl 을 하지 않는다. 인터넷 되는 PC 에서 저장소 폴더(최신 main)와 Release 의
#   images.tar(조각이면 이어 붙인 것) · images.tar.sha256 을 이 폴더로 옮겨 온 뒤 돌린다. 대조 · 적재부터 같다.
#
# 분할에서는 서버마다 자기 파일(docker-compose.split.db.yml · .ap.yml)만 띄운다. 묶음은 같은 것을 받는다
# (DB 서버는 안 쓰는 장도 load 되지만 compose 가 찾는 장만 띄운다). 순서는 DB → AP —
# AP 의 architect-api 는 DB 서버의 authority · graph-db(5432) 에 붙어야 healthy 가 된다.
# (AGE 판: Bolt 게이트웨이 graph-bolt 는 AP 에 있다 — 평문 Bolt 가 망을 건너지 않게)
#
# ⚠ **sudo 없이** 돌린다. curl 이 일반 계정의 https_proxy 를 써야 github 에 닿는다(sudo 는 그것을 버린다).
#   docker 는 스크립트 안에서 sudo 로 부른다 — msa-ez 와 같은 root 저장소.
# ⚠ 지우는 일은 하지 않는다(volume·prune 없음). 받은 tar 는 끝나고 지운다.
#
# 하는 일
#   1 git pull         yml · 가이드 · tiktoken-cache · authority-init
#                      (posco-web 가지로 받은 서버면 main 으로 옮긴다 — 통합 2026-11-18, posco-web 은 은퇴)
#   2 받기 · 대조      Release 의 <asset> 과 <asset>.sha256 → sha256sum -c
#   3 적재             sudo docker load
#   4 이미지 대조      compose 가 찾는 이미지가 다 있나 (없으면 멈춘다)
#   5 바꿔 띄우기      init 다시 → architect-api 먼저(healthy 까지) → 나머지 → web
#                      podman 은 같은 태그를 load 로 덮어도 컨테이너를 안 바꾼다 → 강제로
#                      web(nginx) 은 architect-api 의 옛 IP 를 붙든다 → 마지막에 다시
#   6 상태
set -euo pipefail
cd "$(dirname "$0")"

REPO=uengine-oss/robo-architect
# 컨테이너 이름 앞 — compose 파일의 `name:` 과 같다. COMPOSE_PROJECT_NAME 으로 바꾸면 따라간다(이 PC 시험용).
PROJ=${COMPOSE_PROJECT_NAME:-robo-posco-web}
API=$PROJ-architect-api-1

[[ ${EUID:-$(id -u)} -ne 0 ]] || { echo "sudo 없이 돌린다 — bash update.sh …  (curl 이 프록시를 써야 한다)" >&2; exit 1; }
# 분할이면 첫 인자로 어느 서버인지 — check.sh 와 같은 이름(split.db · split.ap)
ROLE=all
case ${1:-} in
  split.db) ROLE=db; shift ;;
  split.ap) ROLE=ap; shift ;;
esac
case $ROLE in
  db) DC=(sudo docker compose -f docker-compose.split.db.yml); HEALTH_OF=$PROJ-authority-1 ;;
  ap) DC=(sudo docker compose -f docker-compose.split.ap.yml); HEALTH_OF=$API ;;
  *)  DC=(sudo docker compose); HEALTH_OF=$API ;;
esac
TAG=${1:?usage: bash update.sh [split.db|split.ap] <release-tag> [asset] | --no-images}
ASSET=${2:-images.tar}
# load 로 덮인 장은 강제로 다시 만든다. web 은 언제나 마지막에 다시(옛 IP).
# analyzer 도 묶음에 들어간다(2026-11-17~) — 빼면 podman 이 옛 analyzer 를 그대로 돌린다.
# load 로 같은 태그(:delivery)를 덮은 장 — podman 은 그 컨테이너를 스스로 안 바꾼다. CI 가 main 에서 굽는 넷.
# (일곱 장은 태그만 옮긴 납품판이라 내용이 안 바뀐다 · authority 는 2026-11-19 부터 CI 가 굽는다)
# parser 도 2026-11-23 부터 저장소 main 에서 굽는다(업로드 한도) — 같은 태그로 덮이므로 강제 목록에 든다.
# 2026-12-03 취약점 조치부터 AGE 판 열한 장이 모두 같은 태그(:age)로 덮인다 — graph-db · graph-bolt 와
# 꾸러미 올림 한 겹을 얹은 넷(catalog · fabric · gateway · wireframe)도 강제 목록에 든다.
case $ROLE in
  db) ALL_FORCE="graph-db authority" ;   NOIMG_FORCE="" ;;
  ap) ALL_FORCE="architect-api analyzer parser web graph-bolt catalog fabric gateway wireframe" ; NOIMG_FORCE="web" ;;
  *)  ALL_FORCE="architect-api analyzer authority parser web graph-db graph-bolt catalog fabric gateway wireframe" ; NOIMG_FORCE="web" ;;
esac
recreate_flag() { [[ " $FORCE " == *" $1 "* ]] && echo --force-recreate; }
if [[ $TAG == --no-images ]]; then FORCE=${FORCE-$NOIMG_FORCE}; else FORCE=${FORCE:-$ALL_FORCE}; fi

health() {  # podman 판마다 필드 이름이 다르다
  sudo docker inspect "$1" --format '{{.State.Health.Status}}' 2>/dev/null ||
    sudo docker inspect "$1" --format '{{.State.Healthcheck.Status}}' 2>/dev/null || echo unknown
}

OFFLINE=${OFFLINE:-}
# [0] 가지 점검 — 이 스크립트는 AGE 판(next/age-release)의 것이다. main 은 아직 Ontological 판이라
# 분할 파일 모양이 다르다(main: graph-bolt 가 DB 쪽 · AGE: graph-bolt 가 AP 쪽 + graph-init).
# 다른 가지에서 AGE 묶음을 띄우면 [4] 이미지 대조까지 지나간 뒤 엉뚱한 장이 뜬다 — 처음에 멈춘다.
# 일부러 다른 가지에서 돌릴 때만 EXPECT_BRANCH= 로 끈다.
EXPECT_BRANCH=${EXPECT_BRANCH-next/age-release}
echo "[0] 점검 — 역할 $ROLE"
cur=$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo '?')
echo "  가지 $cur"
if [[ -n $EXPECT_BRANCH && $cur != "$EXPECT_BRANCH" && $cur != '?' ]]; then
  echo "X 가지가 $cur — 이 판은 $EXPECT_BRANCH 에서 돌린다. 옮기고 다시:" >&2
  echo "    git remote set-branches --add origin $EXPECT_BRANCH" >&2
  echo "    git fetch origin $EXPECT_BRANCH && git checkout -B $EXPECT_BRANCH origin/$EXPECT_BRANCH" >&2
  echo "  (.env 는 git 이 다루지 않아 그대로 남는다)" >&2
  exit 1
fi
# 손댄 추적 파일이 있으면 pull 이 멈추거나 손 고침이 덮일 수 있다 — 무엇인지 먼저 보인다(.env 는 추적 밖)
dirty=$(git status --porcelain --untracked-files=no 2>/dev/null || true)
[[ -z $dirty ]] || { echo "  ! 손댄 파일 — pull 이 이것 때문에 멈추면 git stash 뒤 다시:"; echo "$dirty" | sed 's/^/      /'; }

# 역할마다 compose 에 꼭 있어야 할 장 / 있으면 안 되는 장 — [1] 로 파일이 바뀐 뒤, 받기 전에 본다
check_services() {
  local need deny svcs miss=""
  case $ROLE in
    db) need="graph-db graph-init authority authority-init"; deny="graph-bolt architect-api" ;;
    ap) need="graph-bolt architect-api web";                 deny="graph-db authority" ;;
    *)  need="graph-db graph-init graph-bolt authority architect-api web"; deny="" ;;
  esac
  # 모양만 본다 — 값(.env) 오류는 [4] 의 config --images 가 잡는다
  svcs=" $("${DC[@]}" config --services --no-interpolate 2>/dev/null | tr '\n' ' ') "
  [[ -n ${svcs// /} ]] || { echo "X compose 파일을 못 읽었다:" >&2; "${DC[@]}" config --services --no-interpolate 2>&1 | tail -3 >&2; exit 1; }
  for s in $need; do [[ $svcs == *" $s "* ]] || miss+=" $s(없음)"; done
  for s in $deny; do [[ $svcs != *" $s "* ]] || miss+=" $s(있으면 안 됨)"; done
  if [[ -n $miss ]]; then
    echo "X 역할 $ROLE 의 compose 모양이 AGE 판과 다르다:$miss" >&2
    echo "  가지($cur) · 역할 인자(split.db / split.ap) · 손댄 yml 을 본다 — 받기 전에 멈춘다" >&2
    exit 1
  fi
  echo "  compose 모양 O ($(wc -w <<<"$svcs")장)"
}

echo "[1] git pull"
if [[ -n $OFFLINE ]]; then
  echo "  OFFLINE — 건너뛴다(옮겨 온 폴더를 그대로 쓴다)"
  git log -1 --oneline 2>/dev/null || true
else
# 이 판은 통합(2026-11-18) 뒤로 main 에서 나온다. posco-web 으로 받은 서버는 한 번 main 으로 옮긴다.
# posco-web 은 main 의 조상이라 빨리감기다. -b posco-web --depth 1 로 받았어도 된다(받을 가지를 main 으로 바꾼다).
if [[ $(git rev-parse --abbrev-ref HEAD) == posco-web ]]; then
  echo "  가지 posco-web → main"
  git remote set-branches origin main
  if [[ -f $(git rev-parse --git-dir)/shallow ]]; then git fetch --depth 1 origin main; else git fetch origin main; fi
  git checkout -B main origin/main
  git branch --set-upstream-to=origin/main main
fi
git pull --ff-only
git log -1 --oneline
fi
check_services

if [[ $TAG != --no-images ]]; then
  echo "[2] 받기 — $TAG/$ASSET"
  if [[ -n $OFFLINE ]]; then
    [[ -f $ASSET && -f $ASSET.sha256 ]] || { echo "OFFLINE 인데 $ASSET · $ASSET.sha256 이 이 폴더에 없다" >&2; exit 1; }
    echo "  OFFLINE — 옮겨 온 파일을 쓴다"
  else
  base=https://github.com/$REPO/releases/download/$TAG
  # 2 GiB 를 넘는 묶음은 조각으로 올라온다(<asset>.parts 에 조각 이름) — 있으면 조각을 받아 잇는다
  # 조각 목록이 없으면(404) 한 파일 묶음이다. **그 밖의 실패는 숨기지 않는다** — 2026-11-25 포스코망은
  # github.com 은 열려 있고 파일이 실제로 내려오는 release-assets.githubusercontent.com 만 막혀,
  # 여기서 조용히 한 파일로 떨어진 뒤 "404" 만 보였다.
  code=$(curl -sSL -o "$ASSET.parts" -w '%{http_code}' "$base/$ASSET.parts" 2>"$ASSET.parts.err") || true
  if [[ $code != 200 && $code != 404 ]]; then
    echo "X 묶음을 받지 못했다 (HTTP ${code:-000}): $(tail -1 "$ASSET.parts.err" 2>/dev/null)" >&2
    echo "  github.com 은 닿는데 파일 주소(release-assets.githubusercontent.com)가 막힌 망일 수 있다 — 확인:" >&2
    echo "    curl -sSI --max-time 15 https://release-assets.githubusercontent.com/ | head -1" >&2
    echo "  막혔으면 받을 수 있는 곳에서 $ASSET(.part00 · .part01 … 를 cat 으로 이어 붙인 것) · $ASSET.sha256 을 이 폴더로 옮기고:" >&2
    case $ROLE in db) r="split.db ";; ap) r="split.ap ";; *) r="";; esac; echo "    OFFLINE=1 bash update.sh $r$TAG" >&2
    rm -f "$ASSET.parts" "$ASSET.parts.err"; exit 1
  fi
  rm -f "$ASSET.parts.err"
  if [[ $code == 200 ]]; then
    echo "  조각 $(wc -l < "$ASSET.parts")개"
    while read -r part; do
      [[ -n $part ]] || continue
      curl -fL -C - -o "$part" "$base/$part"
    done < "$ASSET.parts"
    : > "$ASSET"
    while read -r part; do [[ -n $part ]] && cat "$part" >> "$ASSET"; done < "$ASSET.parts"
    while read -r part; do [[ -n $part ]] && rm -f "$part"; done < "$ASSET.parts"
    rm -f "$ASSET.parts"
  else
    rm -f "$ASSET.parts"
    curl -fL -C - -o "$ASSET" "$base/$ASSET"
  fi
  curl -fsSL -o "$ASSET.sha256" "$base/$ASSET.sha256"
  fi
  sha256sum -c "$ASSET.sha256"

  echo "[3] 적재"
  sudo docker load -i "$ASSET"
fi

echo "[4] compose 가 찾는 이미지"
miss=0
for i in $("${DC[@]}" config --images); do
  if sudo docker image inspect "$i" >/dev/null 2>&1; then echo "  O $i"; else echo "  X $i"; miss=$((miss+1)); fi
done
(( miss == 0 )) || { echo "X 가 $miss 장 — 그 장을 tar 에 넣어 다시 받는다" >&2; exit 1; }

echo "[5] 바꿔 띄우기 ($ROLE)"
# 그래프 DB → graph-init(앱 role · 고정 graph 둘) → 권한 표(authority-init) — DB 가 있는 쪽(통합 · DB)에서만.
# 셋 다 다시 돌려도 안전하다. AGE 판 첫 기동은 **새 볼륨**(graph_age_data)이라 이 순서가 없으면
# authority-init 이 빈 DB 에 붙다 멈춘다. 아래 첫 장은 --no-deps 라, 처음 설치하는 서버에서 데이터 장이
# 끝내 안 만들어지지 않도록 여기서 먼저 만든다(2026-11-27 포스코망 DB: "failed to resolve host graph-db").
if [[ $ROLE != ap ]]; then
  "${DC[@]}" up -d $(recreate_flag graph-db) --no-deps --pull never graph-db
  printf '  graph-db 기다림'
  for _ in $(seq 1 60); do
    s=$(health "$PROJ-graph-db-1"); [[ $s == healthy ]] && break
    printf ' .'; sleep 5
  done
  echo " → $s"
  [[ $s == healthy ]] || { echo "graph-db 가 healthy 가 아니다 — ${DC[*]} logs --tail 30 graph-db" >&2; exit 1; }
  "${DC[@]}" up --no-deps --pull never --force-recreate --exit-code-from graph-init graph-init ||
    { echo "graph-init 실패 — 위 로그" >&2; exit 1; }
  "${DC[@]}" up -d --force-recreate --no-deps --pull never authority-init
fi
# Bolt 게이트웨이(graph-bolt) — 통합 · AP 에 있다(분리 판에서는 AP 쪽). 첫 장 architect-api 가 --no-deps 라
# 처음 설치하는 서버에서도 먼저 만들어 둔다. 이미 떠 있고 설정이 같으면 compose 가 그대로 둔다.
[[ $ROLE == db ]] || "${DC[@]}" up -d $(recreate_flag graph-bolt) --no-deps --pull never graph-bolt
# 먼저 띄워 기다릴 장 — 통합 · AP 는 architect-api, DB 는 authority
first=architect-api; [[ $ROLE == db ]] && first=authority
if [[ " $FORCE " == *" $first "* ]]; then
  "${DC[@]}" up -d --force-recreate --no-deps --pull never "$first"
else
  "${DC[@]}" up -d --no-deps --pull never "$first"
fi
printf '  %s 기다림' "$first"
for _ in $(seq 1 60); do
  s=$(health "$HEALTH_OF"); [[ $s == healthy ]] && break
  printf ' .'; sleep 5
done
echo " → $s"
[[ $s == healthy ]] || { echo "$first 가 healthy 가 아니다 — ${DC[*]} logs --tail 30 $first" >&2
  [[ $ROLE == ap ]] && echo "  분할 AP 면 DB 서버를 먼저 올렸는지 · DB 서버 방화벽이 이 AP 를 들이는지 본다" >&2
  exit 1; }
"${DC[@]}" up -d --pull never                                          # 설정이 바뀐 나머지
rest=" $FORCE "; for s in $first graph-db graph-bolt; do rest=${rest// $s / }; done
[[ -z ${rest// /} ]] || "${DC[@]}" up -d --force-recreate --no-deps --pull never $rest

echo "[6] 상태"
sleep 10
"${DC[@]}" ps -a
[[ $TAG == --no-images ]] || rm -f "$ASSET" "$ASSET.sha256"
case $ROLE in
  db) echo "끝 — DB 2장(graph-db · authority) healthy · graph-init · authority-init Exited (0) 인지 본다 → 이제 AP 서버에서 bash update.sh split.ap $TAG" ;;
  ap) echo "끝 — AP 9장(graph-bolt 포함) healthy 인지 본다" ;;
  *)  echo "끝 — 11장 healthy · graph-init · authority-init Exited (0) 인지 위에서 본다" ;;
esac
