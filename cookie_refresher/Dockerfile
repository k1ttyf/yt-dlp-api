# syntax=docker/dockerfile:1
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    DISPLAY=:99 \
    REFRESHER_PORT=8085

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium \
    xvfb \
    fluxbox \
    x11vnc \
    novnc \
    websockify \
    fonts-liberation \
    ca-certificates \
    curl \
    tini \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Match UID 1000 of ytdlp-api so shared ./cookies/youtube.txt ownership aligns
RUN useradd --create-home --uid 1000 --shell /bin/bash appuser \
    && mkdir -p /cookies /data/chrome-profile \
    && chown -R appuser:appuser /app /cookies /data

COPY cookie_refresher/requirements.txt /app/cookie_refresher/requirements.txt
RUN pip install --no-cache-dir -r /app/cookie_refresher/requirements.txt

COPY --chown=appuser:appuser cookie_refresher/ /app/cookie_refresher/
RUN sed -i 's/\r$//' /app/cookie_refresher/entrypoint.sh \
    && chmod +x /app/cookie_refresher/entrypoint.sh

USER appuser

EXPOSE 8085 6080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl --fail --silent --show-error --max-time 4 http://127.0.0.1:${REFRESHER_PORT}/health || exit 1

ENTRYPOINT ["/usr/bin/tini", "-s", "--", "/app/cookie_refresher/entrypoint.sh"]
