FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    CLIPBOT_OUTPUT_DIR=/data \
    HF_HUB_OFFLINE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 clipbot \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin clipbot \
    && mkdir -p /app /data \
    && chown -R clipbot:clipbot /app /data

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY --chown=clipbot:clipbot api.py clipmaker.py clipbot_cli.py mcp_server.py acp_agent.py /app/
COPY --chown=clipbot:clipbot clipbot /app/clipbot

USER clipbot:clipbot
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).read()"

CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000"]
