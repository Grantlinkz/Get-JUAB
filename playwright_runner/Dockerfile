FROM mcr.microsoft.com/playwright/python:v1.48.0-noble

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    JUAB_ARTIFACTS_DIR=/app/artifacts

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --default-timeout=300 --retries=10 -r /app/requirements.txt

COPY . /app/playwright_runner

RUN mkdir -p /app/artifacts && chown -R pwuser:pwuser /app

USER pwuser

EXPOSE 8100

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8100/healthz', timeout=3)" || exit 1

CMD ["uvicorn", "playwright_runner.server:app", "--host", "0.0.0.0", "--port", "8100"]
