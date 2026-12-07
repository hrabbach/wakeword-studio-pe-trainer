FROM python:3.13-slim

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/

RUN pip install --no-cache-dir . \
    && mkdir -p /config \
    && useradd --create-home --uid 10001 appuser

USER appuser

EXPOSE 10900

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -sf http://127.0.0.1:10900/health > /dev/null || exit 1

ENTRYPOINT ["python", "-m", "voice_support_proxy"]
