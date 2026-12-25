# 台灣通（Transit & Food Navigator Taiwan）後端與 PWA 容器映像檔
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /app

RUN useradd -m -u 10001 appuser

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appuser backend ./backend
COPY --chown=appuser:appuser frontend ./frontend

USER appuser

# --timeout 0: Cloud Run pauses an idle container's CPU, so gunicorn's heartbeat check would
# kill the healthy worker on the next request. Cloud Run enforces the request timeout itself.
# Use 1 worker with 8 threads so all requests share the in-memory bus/MRT cache cleanly
CMD exec gunicorn --bind 0.0.0.0:${PORT} --workers 1 --threads 8 --timeout 0 --graceful-timeout 25 --worker-tmp-dir /dev/shm backend.app:app
