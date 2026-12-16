# The image generated code runs in. It has no network at run time, so everything a generated
# project may import or run must be installed here (versions match this project's own lock).
# Build:  docker build -t factory-sandbox:py313 docker/sandbox
FROM python:3.13-slim

RUN pip install --no-cache-dir \
      "fastapi==0.167.0" "uvicorn==0.56.0" "pydantic==2.14.4" "pydantic-settings==2.16.4" \
      "sqlalchemy==2.1.10" "asyncpg==0.32.0" "alembic==1.20.1" "httpx==0.29.0" \
      "pytest==9.2.0" "pytest-asyncio==1.5.0" "ruff==0.17.7" "mypy==2.4.1" \
      "redis==8.2.0" "aiokafka==0.15.0" "prometheus-client==0.26.0" \
      "fakeredis==2.41.0" "aiosqlite==0.22.1" \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin sandbox

COPY factory_trace.py /usr/local/lib/python3.13/site-packages/factory_trace.py

USER 10001:10001
WORKDIR /work
