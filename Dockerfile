FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv
# WeasyPrint draws invoice PDFs with Pango
RUN apt-get update && apt-get install -y --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY config ./config
COPY alembic.ini ./alembic.ini
COPY migrations ./migrations
# first-time setup: creates the invoices bucket (README "First-time setup in a container")
COPY scripts/ensure_dev_bucket.py ./scripts/
# Not root. The home directory is for fontconfig's cache (invoice PDFs); .email-outbox is the only folder under /app the
# service writes to (EMAIL_MODE=file, refused in production). The code stays owned by root.
RUN groupadd -r appgroup && useradd -r -g appgroup -m -s /usr/sbin/nologin appuser \
    && mkdir /app/.email-outbox && chown appuser:appgroup /app/.email-outbox
ENV PATH="/app/.venv/bin:$PATH" PYTHONPATH=/app/src
# api:    uvicorn billing.main_api:app --host 0.0.0.0 --port 8080
# worker: python -m billing.main_worker
USER appuser
CMD ["uvicorn", "billing.main_api:app", "--host", "0.0.0.0", "--port", "8080"]
