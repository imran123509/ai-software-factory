# Runtime packages only, at the versions the code was verified with.
FROM python:3.13-slim

RUN pip install --no-cache-dir \
      "fastapi==0.167.0" "uvicorn==0.56.0" "pydantic==2.14.4" "pydantic-settings==2.16.4" \
      "sqlalchemy==2.1.10" "asyncpg==0.32.0" "alembic==1.20.1" "httpx==0.29.0" \
      "redis==8.2.0" "aiokafka==0.15.0" "prometheus-client==0.26.0" \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app
COPY . .
ENV PYTHONPATH=src:. PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
# Change this if the approved architecture names another application object.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
