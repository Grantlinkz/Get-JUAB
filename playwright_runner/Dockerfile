FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8100 \
    JUAB_ARTIFACTS_DIR=/app/artifacts \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --default-timeout=300 --retries=10 -r /app/requirements.txt \
    && playwright install --with-deps chromium \
    && groupadd --system pwuser \
    && useradd --system --gid pwuser --home-dir /home/pwuser --create-home pwuser

COPY . /app/playwright_runner

RUN mkdir -p /app/artifacts \
    && chown -R pwuser:pwuser /app /ms-playwright

USER pwuser

EXPOSE 8100

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.environ.get('PORT', '8100'); urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=3)" || exit 1

CMD ["sh", "-c", "exec uvicorn playwright_runner.server:app --host 0.0.0.0 --port ${PORT:-8100}"]
