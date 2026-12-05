# Сервис эмбеддингов. Контекст сборки — python-services/ (см. docker-compose.yml).
# Модель в образ не запекается: скачивается при первом старте в том `models` (/models).
FROM python:3.13.18-slim-trixie

# Индекс колёс torch. По умолчанию CPU-сборка (без CUDA, на порядок меньше).
# Для GPU (docker-compose.gpu.yml) передаётся пустая строка: torch ставится с PyPI вместе с CUDA.
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu

RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid app --create-home --shell /usr/sbin/nologin app \
    && mkdir /models && chown app:app /models

WORKDIR /app

COPY embedding_service/requirements.txt .
# torch — отдельным шагом из своего индекса, остальное — с PyPI. Версия берётся из requirements.txt.
RUN pip install --no-cache-dir "$(grep -E '^torch==' requirements.txt)" ${TORCH_INDEX_URL:+--index-url "$TORCH_INDEX_URL"} \
    && pip install --no-cache-dir -r requirements.txt

COPY embedding_service /app/

ENV PYTHONUNBUFFERED=1 \
    HF_HOME=/models

USER app
EXPOSE 8000

# Большие таймауты keep-alive: индексатор шлёт долгие пакеты
# Уровень логов uvicorn — из LOG_LEVEL (uvicorn принимает только нижний регистр)
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port 8000 --timeout-keep-alive 600 --log-level \"$(printf %s \"${LOG_LEVEL:-info}\" | tr A-Z a-z)\""]
