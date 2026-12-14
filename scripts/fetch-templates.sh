#!/bin/bash
# 코드 생성 템플릿을 로컬로 가져온다.
#
# Git API 로 원격을 읽지 않는다 — 납품 환경은 내부망이고, 생성기는 로컬
# 경로에서 파일을 그대로 읽는다. 이 스크립트는 개발 머신에서 한 번 돌려
# `templates/` 를 채우는 용도다. 내부망에서는 이 디렉터리를 그대로 옮긴다.
set -e
cd "$(dirname "$0")/.."
DEST="templates/template-poscodx"
REPO="${TEMPLATE_REPO:-https://github.com/msa-ez/template-poscodx}"
# **커밋을 고정한다.** 종전에는 `clone --depth 1` 로 그 순간의 HEAD 를 집어왔다.
# 그러면 같은 릴리스 핀을 받아도 템플릿이 달라질 수 있는데, 템플릿은 납품
# 이미지 안으로 들어가는 제품의 일부다(authority 의 `COPY templates`).
# 이 값은 2026-10-13 납품본 이미지에 실제로 들어 있던 커밋이다.
TEMPLATE_REF="${TEMPLATE_REF:-339a555401f0326e7c5955c0d3a5e984a1874a0b}"

# 템플릿 저장소는 **private** 이다(2026-12-10). 받는 길은 셋:
#   ① 이 PC 의 git 자격(gh auth setup-git 등)이 msa-ez 에 닿으면 그대로
#   ② TEMPLATE_TOKEN(또는 GH_TOKEN) — msa-ez/template-poscodx 를 읽을 수 있는 토큰. 화면에 띄우지 않는다.
TOKEN="${TEMPLATE_TOKEN:-${GH_TOKEN:-}}"

# ③ TEMPLATE_SRC — 템플릿 **폴더**를 그대로 복사한다(git · 토큰 없이). 고객 확장 저장소가
#    템플릿을 함께 들고 있을 때 쓴다(확장 저장소의 templates/<세트> · 2026-12-10).
#    확장 CI 는 이 길로 받는다.
if [ -n "${TEMPLATE_SRC:-}" ]; then
    [ -d "$TEMPLATE_SRC" ] || { echo "TEMPLATE_SRC 폴더가 없다: $TEMPLATE_SRC" >&2; exit 1; }
    n=$(find "$TEMPLATE_SRC" -type f -not -path '*/.git/*' | wc -l | tr -d ' ')
    [ "$n" -gt 0 ] || { echo "TEMPLATE_SRC 가 비었다: $TEMPLATE_SRC" >&2; exit 1; }
    echo "→ 복사: $TEMPLATE_SRC → $DEST"
    rm -rf "$DEST"
    mkdir -p "$DEST"
    (cd "$TEMPLATE_SRC" && tar -cf - --exclude=.git .) | tar -xf - -C "$DEST"
    echo "완료 — 템플릿 파일 $n 개"
    exit 0
fi
git_fetch() {
    if [ -n "$TOKEN" ]; then
        git -C "$DEST" -c http.extraHeader="Authorization: Basic $(printf 'x-access-token:%s' "$TOKEN" | base64 | tr -d '\n')" "$@"
    else
        git -C "$DEST" "$@"
    fi
}

fetch_at_ref() {
    git_fetch fetch --depth 1 origin "$TEMPLATE_REF" || {
        echo "템플릿을 못 받았다 — private 저장소라 자격이 필요하다(TEMPLATE_TOKEN 또는 git 자격)" >&2; exit 1; }
    # 줄바꿈을 바꾸지 않는다 — Windows 의 core.autocrlf=true 가 CRLF 로 풀면 그대로 이미지에 구워진다
    # (12-10 확인: 원본 커밋은 40개 중 21개가 CRLF 인데, 이 PC 에서 구운 01q 에는 38개가 CRLF 였다.
    #  생성 결과는 줄바꿈이 정리돼 같았지만, 원본 바이트와 같게 둔다).
    git -C "$DEST" -c core.autocrlf=false -c core.eol=lf checkout --quiet --detach FETCH_HEAD
}

if [ -d "$DEST/.git" ]; then
    have=$(git -C "$DEST" rev-parse HEAD)
    if [ "$have" = "$TEMPLATE_REF" ]; then
        echo "→ 이미 핀에 있음: $DEST"
    else
        echo "→ 핀으로 맞춤: $have → $TEMPLATE_REF"
        fetch_at_ref
    fi
else
    echo "→ 클론: $REPO → $DEST @ $TEMPLATE_REF"
    mkdir -p templates
    git init --quiet "$DEST"
    git -C "$DEST" remote add origin "$REPO"
    fetch_at_ref
fi

got=$(git -C "$DEST" rev-parse HEAD)
if [ "$got" != "$TEMPLATE_REF" ]; then
    echo "핀과 다르다: $got != $TEMPLATE_REF" >&2
    exit 1
fi
echo "커밋 $got"

n=$(find "$DEST" -type f -not -path '*/.git/*' | wc -l | tr -d ' ')
echo "완료 — 템플릿 파일 $n 개"
