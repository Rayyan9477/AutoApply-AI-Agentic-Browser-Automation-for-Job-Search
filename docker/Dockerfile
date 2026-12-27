# Production image (API + worker + one-shot tasks). One image, dispatched by docker/entrypoint.sh.
# Build context: repo root.  docker build -f docker/Dockerfile -t autoapply:local .
# bookworm pin: trixie dropped libgdk-pixbuf2.0-0 (apt failure). No browser in this image.
# The browser-worker image (Chromium + the entrypoint's browser-worker mode) is Lane G and is NOT built here.
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ANONYMIZED_TELEMETRY=false \
    BROWSER_USE_CLOUD_SYNC=false

# WeasyPrint runtime libraries (+ curl/ca-certificates for the RDS CA bundle download).
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpango-1.0-0 libpangocairo-1.0-0 libpangoft2-1.0-0 libgdk-pixbuf2.0-0 \
    libffi8 libcairo2 libglib2.0-0 shared-mime-info fonts-dejavu-core \
    curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# RDS global CA bundle for DB__SSL_MODE=verify-full (DB__SSL_CA_FILE=/etc/ssl/rds/global-bundle.pem).
RUN mkdir -p /etc/ssl/rds \
    && curl --retry 5 --retry-all-errors --retry-delay 3 -fsSL -o /etc/ssl/rds/global-bundle.pem \
       https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem \
    && chmod 0644 /etc/ssl/rds/global-bundle.pem

WORKDIR /app
COPY backend/pyproject.toml backend/constraints.txt ./
COPY backend/app/ ./app/
COPY backend/alembic.ini ./alembic.ini
COPY backend/scripts/ ./scripts/
# Jinja/WeasyPrint templates resolve via a relative "templates" path from the CWD (/app).
COPY templates/ ./templates/

# Production deps only (postgres + aws extras; NOT [dev]) and the spaCy model for ATS scoring.
RUN pip install --retries 5 -c constraints.txt ".[postgres,aws]" \
    && python -m spacy download en_core_web_sm

COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
# sed strips CR: a CRLF checkout (core.autocrlf) would otherwise make '#!/bin/sh\r' unexecutable.
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh \
    && chmod 0755 /usr/local/bin/entrypoint.sh \
    && useradd -m -u 10001 appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/livez', timeout=4).status == 200 else 1)"

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["api"]
