# syntax=docker/dockerfile:1
# Two targets from one build: "watcher" and "server" (the default, the last stage).
# Both carry the same version. M0 needs only the standard library; the watcher gets the
# Codex CLI and the Claude Agent SDK in M1 and M2.
FROM python:3.14-slim AS base
ARG VERSION=dev
ENV QUOTALENS_VERSION=${VERSION} \
    PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY src/ /app/src/

FROM base AS watcher
USER 65532:65532
ENTRYPOINT ["python", "-m", "quotalens.watcher"]

FROM base AS server
RUN mkdir -p /data && chown 65532:65532 /data
USER 65532:65532
ENV QUOTALENS_LISTEN=0.0.0.0:8080 \
    QUOTALENS_DATA=/data/readings.json
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD ["python", "-c", "import os, sys, urllib.request; port = os.environ.get('QUOTALENS_LISTEN', '0.0.0.0:8080').rpartition(':')[2]; sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=2).status == 200 else 1)"]
ENTRYPOINT ["python", "-m", "quotalens.server"]
