# Practice 7, task 7.5: the image of the service. Build: `docker compose build` (or `docker build -t jobservice .`).
# No secret is baked in: the database URL and OWM_API_KEY come from the environment at run time (.env.example).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app/src \
    JOBSERVICE_HOST=0.0.0.0 \
    JOBSERVICE_PORT=8000

WORKDIR /app

# Dependencies first: this layer is rebuilt only when requirements.txt changes.
COPY requirements.txt .
RUN python -m pip install -r requirements.txt

COPY src/ src/

# Not root: the service needs no privileges.
RUN useradd --system --uid 10001 --no-create-home jobservice
USER jobservice

EXPOSE 8000

# Readiness (docs/observability.md, section 4); python, because the slim image has no curl.
HEALTHCHECK --interval=5s --timeout=3s --start-period=10s --retries=5 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=2).status != 200)"]

# Migrations first (idempotent, under an advisory lock), then the server; `exec` makes it PID 1 for clean stops.
CMD ["sh", "-c", "python -m jobservice migrate && exec python -m jobservice serve"]
