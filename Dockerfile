FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libpq5 curl libmagic1 tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --all-groups

ENV PATH="/app/.venv/bin:${PATH}"

# Этап G6.4, раздел 7: версия сборки задаётся ИЗВНЕ (scripts/deploy.sh
# вычисляет GIT_COMMIT/BUILD_TIMESTAMP один раз и передаёт одинаковыми во
# все три `docker compose build --build-arg`, чтобы api/worker/beat не
# разошлись, даже будучи тремя отдельными `docker build`-вызовами того же
# кода). Значения по умолчанию — "unknown", НЕ вычисляются через git
# внутри образа. Размещено после uv sync (раздел выше), чтобы смена
# версии не сбрасывала кэш установки зависимостей.
ARG GIT_COMMIT=unknown
ARG BUILD_TIMESTAMP=unknown
ARG APP_VERSION=unknown
ENV GIT_COMMIT=${GIT_COMMIT} \
    BUILD_TIMESTAMP=${BUILD_TIMESTAMP} \
    APP_VERSION=${APP_VERSION}

COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./
COPY scripts ./scripts
COPY tests ./tests
COPY config ./config

# GATE E.4C, раздел 9: каталоги хранилищ создаются В ОБРАЗЕ и с нужным
# владельцем ДО монтирования volume. Docker наследует владельца точки
# монтирования из образа; если каталога в образе нет, named volume
# создаётся как root:root, и приложение под appuser падает с
# PermissionError на первой же выгрузке (найдено прогоном тестов).
RUN useradd --create-home --uid 1000 appuser \
    && mkdir -p /var/lib/pyrus-ai-hub/documents /var/lib/pyrus-ai-hub/artifacts \
    && chown -R appuser:appuser /app /var/lib/pyrus-ai-hub \
    && chmod 700 /var/lib/pyrus-ai-hub/artifacts
USER appuser

EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
