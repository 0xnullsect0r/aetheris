# Aetheris in a container. Generic: every installation-specific value comes from mounted files or env vars
# (precedence as always: built-in defaults < config.yaml < environment). See docs/deployment.md.
#
#   docker build -t aetheris .                               # --build-arg WITH_FFMPEG=0 / WITH_CLAUDE=0 to slim it
#   docker run -d --name aetheris -p 127.0.0.1:8787:8787 \
#     -v ./config:/config:ro -v aetheris-data:/data -v aetheris-home:/home/aetheris \
#     -e AETHERIS_DISCORD=0 aetheris                         # headless: the app is the only surface
FROM python:3.13-slim

# ffmpeg: voice messages and speech-to-text. The Claude Code CLI: local workers (workers.host empty).
ARG WITH_FFMPEG=1
ARG WITH_CLAUDE=1
ARG UID=1000

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/aetheris/.venv

RUN apt-get update \
 && apt-get install -y --no-install-recommends bash ca-certificates curl git openssh-client procps tini \
 && if [ "$WITH_FFMPEG" = "1" ]; then apt-get install -y --no-install-recommends ffmpeg; fi \
 && rm -rf /var/lib/apt/lists/*

# Claude Code's native build, copied out of root's home so a volume on /home/aetheris can't hide it
RUN if [ "$WITH_CLAUDE" = "1" ]; then \
      curl -fsSL https://claude.ai/install.sh | bash \
      && cp -L /root/.local/bin/claude /usr/local/bin/claude \
      && rm -rf /root/.local/share/claude /root/.local/bin/claude /root/.claude*; \
    fi

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /opt/aetheris
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY aetheris ./aetheris
COPY deploy ./deploy
COPY config.example.yaml .env.example ./
RUN uv sync --frozen --no-dev \
 && chmod -R a+rX /opt/aetheris   # readable by the runtime user whatever the checkout's umask was

RUN useradd --create-home --uid "$UID" --shell /bin/bash aetheris \
 && mkdir -p /data /config \
 && chown aetheris:aetheris /data

USER aetheris
ENV PATH=/opt/aetheris/.venv/bin:/home/aetheris/.local/bin:$PATH \
    AETHERIS_CONFIG=/config/config.yaml \
    AETHERIS_ENV=/config/aetheris.env \
    AETHERIS_DATA=/data \
    AETHERIS_API_HOST=0.0.0.0 \
    AETHERIS_CLAUDE_BIN=/usr/local/bin/claude \
    DISABLE_AUTOUPDATER=1

VOLUME ["/data"]
EXPOSE 8787
# the worker API's /health, with its token read the way Aetheris reads it (env or the mounted .env)
HEALTHCHECK --interval=60s --timeout=5s --start-period=60s CMD python -c "from aetheris import config; \
import urllib.request as u; u.urlopen(u.Request(f'http://127.0.0.1:{config.API_PORT}/health', \
headers={'X-Aetheris-Token': config.API_TOKEN}), timeout=4)" || exit 1
ENTRYPOINT ["tini", "--"]
CMD ["aetheris"]
