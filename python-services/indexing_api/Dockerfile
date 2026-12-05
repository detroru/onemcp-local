# indexing_api: веб-интерфейс, /api, индексация и внутренний поиск (порт 8011).
# Контекст сборки — python-services/ (см. docker-compose.yml).
FROM python:3.13.18-slim-trixie

# 7z нужен platform_docs/hbk_parser.py для разбора .hbk (ищет 7z, 7za, 7zz, 7zr)
RUN apt-get update \
    && apt-get install -y --no-install-recommends p7zip-full \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 app \
    && useradd --uid 1000 --gid app --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /data/uploads && chown app:app /data/uploads

WORKDIR /app

COPY indexing_api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Кэши моделей и грамматик кладём в домашний каталог app: сборка выполняется от его имени
USER app
ENV FASTEMBED_CACHE_PATH=/home/app/.cache/fastembed

# BM25-модель (~2 МБ) в образ: не скачивать при старте контейнера
RUN python -c "from fastembed import SparseTextEmbedding; SparseTextEmbedding(model_name='Qdrant/bm25')"

# Грамматики tree-sitter для CodeChunker (~520 МБ). Без них chonkie при первом создании чанкера
# вызывает download_all() в рантайме. Сбой загрузки валит сборку: образ без грамматик не выпускаем.
RUN python -c "import tree_sitter_language_pack as t; t.download_all(); assert t.has_language('bsl'); print('tree-sitter languages:', len(t.downloaded_languages()))"

# Общий код
COPY --chown=app:app database_client.py /app/
COPY --chown=app:app common /app/common/
COPY --chown=app:app parsers /app/parsers/
COPY --chown=app:app indexers /app/indexers/
COPY --chown=app:app platform_docs /app/platform_docs/
COPY --chown=app:app bsp_docs /app/bsp_docs/
COPY --chown=app:app v8std_docs /app/v8std_docs/
COPY --chown=app:app migrations /app/migrations/
# Скрипт-сборщик БСП и паттернов: отдаётся по GET /collector/onemcp_collect.py
COPY --chown=app:app collector /app/collector/
# Код indexing_api вместе с веб-интерфейсом (indexing_api/web)
COPY --chown=app:app indexing_api /app/indexing_api/

ENV PYTHONUNBUFFERED=1 \
    UPLOADS_DIR=/data/uploads

# 8001 — веб-интерфейс и /api, 8011 — поиск для mcp_server (наружу не публикуется)
EXPOSE 8001 8011

CMD ["python", "indexing_api/main.py"]
