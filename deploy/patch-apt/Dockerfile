# 태그만 옮겨 쓰는 납품판 이미지(catalog · fabric · gateway · wireframe — ubuntu noble)에
# 꾸러미 올림 한 겹만 얹는다(2026-12-03 · 12-01 측정 apt 2.8.3 고위험 각 1건).
# 각 저장소 CI 로 다시 굽게 되면 이 겹은 뺀다. 네 장 모두 root 로 돌고 entrypoint · cmd 는 BASE 것을 물려받는다.
#
#   docker build --build-arg BASE=ghcr.io/uengine-oss/robo-posco-catalog:delivery -t …:age deploy/patch-apt
ARG BASE
FROM ${BASE}
RUN set -eux; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update -qq; \
    apt-get upgrade -y -qq --no-install-recommends >/dev/null; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*
