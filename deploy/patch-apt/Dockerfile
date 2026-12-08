# syntax=docker/dockerfile:1
# 태그만 옮겨 쓰는 납품판 이미지(catalog · fabric · gateway · wireframe — ubuntu noble)에
# 꾸러미 올림 한 겹만 얹는다(2026-12-03 · 12-01 측정 apt 2.8.3 고위험 각 1건).
# 2026-12-07 부터 catalog · fabric · gateway 는 소스에서 구운 위에 이 겹을 얹는다(워크플로 source-build) —
# catalog · fabric Dockerfile 에 꾸러미 올림이 없어서다. entrypoint · cmd 는 BASE 것을 물려받는다.
# 2026-12-08 부터 AGE 판의 열한 장 중 아홉 장(우분투 여덟 · graph-age)이 이 겹을 받는다.
#
#   docker build --build-arg BASE=ghcr.io/uengine-oss/robo-posco-catalog:delivery -t …:age deploy/patch-apt
#
# PURGE — 앱이 안 쓰는 꾸러미를 이 겹에서 걷어낸다(2026-12-07 · parser · gateway 의 wget 중간 3 —
#   java -jar 로만 돈다. 고친 판이 아직 없다(not fixed)).
# DROP_APT — 1 이면 마지막에 패키지 관리자와 그것만 쓰던 꾸러미를 걷는다(drop-apt.sh 머리말 · 2026-12-08).
# RUN_USER — 이 겹은 root 로 돌고, 끝에 실행 사용자를 BASE 와 같게 되돌린다. graph-age 는 postgres 다 —
#   root 로 남기면 postgres 진입점이 gosu 를 찾다 죽는다(12-08 시험에서 그랬다).
ARG BASE
FROM ${BASE}
USER root
ARG PURGE=""
ARG DROP_APT=""
ARG RUN_USER=root
RUN --mount=type=bind,source=drop-apt.sh,target=/tmp/drop-apt.sh \
    set -eux; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update -qq; \
    apt-get upgrade -y -qq --no-install-recommends >/dev/null; \
    if [ -n "$PURGE" ]; then apt-get purge -y -qq $PURGE >/dev/null; fi; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*; \
    if [ "$DROP_APT" = "1" ]; then sh /tmp/drop-apt.sh; fi
USER ${RUN_USER}
