# Bluetail ops server (Fly.io). Stdlib HTTP clients only (urllib) + Flask/gunicorn,
# so the image stays small and needs no src/ tree.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Non-root runtime.
RUN useradd -m appuser && chown -R appuser /app
USER appuser

EXPOSE 8080

# 2 workers is plenty for Chat webhooks + the occasional /run; keep memory low.
# Long model calls can take ~2 min, so the worker timeout is generous.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "--timeout", "150", "app:app"]
