# LocalLLMProxy in a container.
#   docker compose up -d --build
# The proxy itself is Python standard library only. The image adds:
#   cryptography   - encrypts cloud API keys and the privacy vault (cloud features only)
#   poppler-utils  - PDF attachments -> page images for vision models
#   tzdata         - budget periods in your time zone (TZ in .env)
# Optional: the Claude Code subscription add-on (personal use only, chat only) needs Node.js and the `claude`
# program:  docker compose build --build-arg WITH_CLAUDE_CODE=1
FROM python:3.12.16-slim-bookworm

ARG WITH_CLAUDE_CODE=0
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LLM_PROXY_LISTEN_HOST=0.0.0.0 \
    LLM_PROXY_LISTEN_PORT=8000 \
    LLM_PROXY_DATA_DIR=/data \
    LLM_PROXY_CONFIG=/config/config.json

RUN apt-get update \
 && apt-get install -y --no-install-recommends poppler-utils tzdata \
 && if [ "$WITH_CLAUDE_CODE" = "1" ]; then apt-get install -y --no-install-recommends nodejs npm \
      && npm install -g @anthropic-ai/claude-code && npm cache clean --force; fi \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "cryptography==51.0.1"

WORKDIR /app
COPY app/ /app/

RUN useradd --system --uid 10001 --home-dir /app llmproxy \
 && mkdir -p /data /config \
 && chown -R llmproxy:llmproxy /data /app
USER llmproxy

# Healthcheck uses /api/state (the proxy itself is up). /health is 503 while no model machine is online.
EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/api/state' %os.environ.get('LLM_PROXY_LISTEN_PORT','8000'), timeout=4)" || exit 1

CMD ["python", "/app/proxy.py"]
