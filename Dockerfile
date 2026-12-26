FROM python:3.12-slim AS source-builder

WORKDIR /src
COPY . .
RUN python scripts/build_source_tarball.py --source-dir /src --output /tmp/source.tar.gz \
    && test -s /tmp/source.tar.gz

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY --from=source-builder /tmp/source.tar.gz /app/source.tar.gz
COPY pyproject.toml README.md ./
COPY src ./src
COPY alembic.ini ./alembic.ini
RUN pip install --no-cache-dir .

RUN mkdir -p /app/data
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn herald.web.app:create_app --factory --host 0.0.0.0 --port 8000"]
