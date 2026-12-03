# AGE 판 Bolt 게이트웨이 — ontological-db 의 age-supabase/gateway/Dockerfile(커밋 OG_REF)을 그대로 옮기고
# 꾸러미 올림(apk upgrade) 한 줄만 더했다(2026-12-03 취약점: 그 파일의 기반 alpine 3.20 · 올림 없음 →
# zlib 치명 1 · openssl 고위험 9). 바이너리는 정적 musl 이라 기반 줄과 상관없다. CI 의 bolt-age job 이
# 컴파일한 `ontological-bolt` 하나만 담긴 맥락으로 굽는다. OG_REF 를 옮기면 그쪽 파일과 다시 대조한다.
ARG BASE_IMAGE=alpine:3.24.4
FROM ${BASE_IMAGE}
RUN apk upgrade --no-cache
ARG REVISION=unknown
LABEL org.opencontainers.image.title="ontological-bolt (AGE backend)" \
      org.opencontainers.image.description="Bolt (Neo4j protocol) gateway in front of Apache AGE" \
      org.opencontainers.image.revision="${REVISION}"
COPY ontological-bolt /usr/local/bin/ontological-bolt
USER nobody
ENV OG_BOLT_BACKEND=age \
    OG_BOLT_LISTEN=0.0.0.0:7687 \
    OG_BOLT_PGPORT=5432 \
    OG_BOLT_PGDATABASE=graph
EXPOSE 7687
HEALTHCHECK --interval=5s --timeout=3s --retries=20 CMD nc -z 127.0.0.1 7687 || exit 1
ENTRYPOINT ["/usr/local/bin/ontological-bolt"]
