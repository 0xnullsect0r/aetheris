# Aetheris brain (Discord/app API + orchestrator) in one container. Workers (Claude Code) run on the worker host
# you configure (workers.host, reached over ssh), or inside this container if workers.host is empty and the
# `claude` CLI is installed in it (see docs/self-hosting.md).
# SPDX-License-Identifier: AGPL-3.0-or-later
FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 UV_LINK_MODE=copy \
    AETHERIS_CONFIG=/config/config.yaml AETHERIS_ENV=/config/aetheris.env AETHERIS_DATA=/data
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client git ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY aetheris ./aetheris
COPY deploy ./deploy
RUN uv sync --frozen --no-dev
EXPOSE 8787
HEALTHCHECK --interval=60s --timeout=5s CMD curl -fsk http://127.0.0.1:8787/health -H "X-Aetheris-Token: $AETHERIS_API_TOKEN" || exit 1
CMD ["/app/.venv/bin/aetheris"]
