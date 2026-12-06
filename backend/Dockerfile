# Общий образ API и воркера: один код, разные команды запуска.
FROM python:3.12-slim AS base
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

# uv ставится из PyPI: образ из GHCR недоступен в окружениях без доступа к pkg-containers.
RUN pip install --no-cache-dir uv==0.5.9

# git нужен воркеру: зеркало репозитория, рабочая копия и публикация ветки (D6).
RUN apt-get update     && apt-get install -y --no-install-recommends git ca-certificates     && rm -rf /var/lib/apt/lists/*
WORKDIR /app

# Зависимости отдельным слоем: пересобираются только при изменении pyproject.toml или uv.lock.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

# docker-cli нужен воркеру: песочница запускается через CLI docker по сокету демона (D5).
# Слой отдельный и лежит после зависимостей: правка CLI не инвалидирует слой с пакетами Python.
RUN apt-get update     && apt-get install -y --no-install-recommends docker-cli     && rm -rf /var/lib/apt/lists/*

COPY app ./app
COPY scripts ./scripts
COPY migrations ./migrations
COPY alembic.ini ./
# Проект не ставится как пакет: код запускается из /app через PYTHONPATH, поэтому сборка
# образа не зависит от доступности build-backend (hatchling) в сети.
RUN uv sync --frozen --no-dev --no-install-project \
    && useradd --create-home --uid 10001 berry \
    && chown -R berry:berry /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app
USER berry
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
