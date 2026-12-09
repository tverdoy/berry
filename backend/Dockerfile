# Разделённый образ berry v2: отдельные targets `api` и `worker` (с tini и berry-sandbox-agent).

# Этап 1: кросс-компиляция статического агента песочницы berry-sandbox-agent (linux/amd64 и linux/arm64).
FROM golang:1.23-alpine AS sandbox-agent-builder
WORKDIR /src
COPY sandbox_agent ./sandbox_agent
RUN mkdir -p /out \
    && if [ -f sandbox_agent/go.mod ]; then \
         cd sandbox_agent \
         && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -ldflags="-s -w" -o /out/berry-sandbox-agent-linux-amd64 ./cmd/berry-sandbox-agent \
         && CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -ldflags="-s -w" -o /out/berry-sandbox-agent-linux-arm64 ./cmd/berry-sandbox-agent; \
       fi

# Этап 2: общая Python-база с зависимостями.
FROM python:3.12-slim AS base
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

RUN pip install --no-cache-dir uv==0.5.9
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./
RUN useradd --create-home --uid 10001 berry && chown -R berry:berry /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app

# Target `api`: минимальный образ HTTP/SSE-сервера без docker-cli, git и тестовых заглушек.
FROM base AS api
USER berry
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

# Target `worker`: воркер с tini (корректный сбор зомби и SIGTERM), git, docker-cli и berry-sandbox-agent.
FROM base AS worker
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini git docker-cli \
    && rm -rf /var/lib/apt/lists/*
COPY scripts ./scripts
COPY --from=sandbox-agent-builder /out /opt/berry/sandbox-agent
RUN chown -R berry:berry /app /opt/berry/sandbox-agent
ENV BERRY_SANDBOX_AGENT_BIN_DIR=/opt/berry/sandbox-agent
USER berry
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "app.worker"]
