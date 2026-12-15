# receipt-prod-system API. Retrieval in the image = builtin BM25 snapshot (no torch, no ../receipt-rag);
# the block-2 hybrid+rerank pipeline runs on the VPS (see README → «Пошук у Docker»).
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
RUN useradd --create-home --uid 10001 app \
 && mkdir -p /app/data /app/traces \
 && chown -R app:app /app/data /app/traces
USER app

ENV RAG_BACKEND=builtin \
    REDIS_URL=redis://redis:6379/0 \
    DATA_DIR=/app/data \
    TRACES_DIR=/app/traces \
    ALERTS_LOG=/app/data/alerts.jsonl

EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"
CMD ["python", "main.py", "serve", "--host", "0.0.0.0", "--port", "8000"]
