# syntax=docker/dockerfile:1
# Two targets from one build: "watcher" and "server" (the default, the last stage).
# Both carry the same version. The watcher gets the official Codex CLI (M1); the Claude Agent
# SDK comes in M2.
ARG TARGETARCH

FROM python:3.14-slim AS base
ARG VERSION=dev
ENV QUOTALENS_VERSION=${VERSION} \
    PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY src/ /app/src/

# The Codex release's own package, checked against the sums in its codex-package_SHA256SUMS.
# Reading the limits needs only the CLI, so the exec server, the code-mode host and the voice
# files (about 190 MB) stay out.
FROM python:3.14-slim AS codex-download-amd64
ADD --checksum=sha256:63e3b00065ed7f62166d0522e17f663cb866a31d80d03e63365482ed34a1d991 \
    https://github.com/openai/codex/releases/download/rust-v0.172.0/codex-package-x86_64-unknown-linux-musl.tar.gz /codex.tar.gz

FROM python:3.14-slim AS codex-download-arm64
ADD --checksum=sha256:faf17b8071927f33346a805dc8cb45de4e08c0d75cf0e5e68cecddca28b8861e \
    https://github.com/openai/codex/releases/download/rust-v0.172.0/codex-package-aarch64-unknown-linux-musl.tar.gz /codex.tar.gz

FROM codex-download-${TARGETARCH} AS codex
RUN mkdir -p /opt/codex \
 && tar -xzf /codex.tar.gz -C /opt/codex --no-same-owner \
      --exclude=bin/codex-exec-server --exclude=bin/codex-code-mode-host --exclude=codex-resources/voice \
 && /opt/codex/bin/codex --version

FROM base AS watcher
COPY --from=codex /opt/codex /opt/codex
RUN mkdir -p /accounts && chown 65532:65532 /accounts
ENV PATH=/opt/codex/bin:${PATH} \
    HOME=/accounts \
    QUOTALENS_ACCOUNTS_DIR=/accounts
VOLUME /accounts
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
