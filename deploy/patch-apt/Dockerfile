# 태그만 옮겨 쓰는 납품판 이미지(catalog · fabric · gateway · wireframe — ubuntu noble)에
# 꾸러미 올림 한 겹만 얹는다(2026-12-03 · 12-01 측정 apt 2.8.3 고위험 각 1건).
# 2026-12-07 부터 catalog · fabric · gateway 는 소스에서 구운 위에 이 겹을 얹는다(워크플로 source-build) —
# catalog · fabric Dockerfile 에 꾸러미 올림이 없어서다. wireframe 은 여전히 :delivery 위에 얹는다. 네 장 모두 root 로 돌고 entrypoint · cmd 는 BASE 것을 물려받는다.
#
#   docker build --build-arg BASE=ghcr.io/uengine-oss/robo-posco-catalog:delivery -t …:age deploy/patch-apt
#
# PURGE — 앱이 안 쓰는 꾸러미를 이 겹에서 걷어낸다(2026-12-07 · parser · gateway 의 wget 중간 3 —
#   java -jar 로만 돌고 healthcheck 는 curl 이다. 고친 판이 아직 없다(not fixed)).
ARG BASE
FROM ${BASE}
ARG PURGE=""
RUN set -eux; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update -qq; \
    apt-get upgrade -y -qq --no-install-recommends >/dev/null; \
    if [ -n "$PURGE" ]; then apt-get purge -y -qq $PURGE >/dev/null; fi; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*
