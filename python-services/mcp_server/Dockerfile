# mcp_server: MCP по Streamable HTTP на порту 8002. Контекст сборки — python-services/.
FROM python:3.13.18-slim-trixie

# BSL Language Server (LGPL-3.0, https://github.com/1c-syntax/bsl-language-server) скачивается при
# сборке с GitHub Releases конкретной версии; SHA-256 проверяет сам Docker (ADD --checksum).
# В репозиторий jar не кладётся. Хеш: sha256 файла bsl-language-server-<версия>-exec.jar со страницы релиза.
ARG BSL_LS_VERSION=1.0.7
ARG BSL_LS_SHA256=9f62765edd344d66456da24c906eaf623a03c56e90e5aafee466200100909f64

# JRE нужна BSL LS для check_1c_code (сборка BSL LS — Java 21, в trixie default-jre — 21)
RUN apt-get update \
    && apt-get install -y --no-install-recommends default-jre-headless \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 app \
    && useradd --uid 1000 --gid app --create-home --shell /usr/sbin/nologin app

WORKDIR /app

COPY mcp_server/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

ADD --checksum=sha256:${BSL_LS_SHA256} --chmod=644 \
    https://github.com/1c-syntax/bsl-language-server/releases/download/v${BSL_LS_VERSION}/bsl-language-server-${BSL_LS_VERSION}-exec.jar \
    /opt/bsl-language-server.jar

COPY --chown=app:app common /app/common/
COPY --chown=app:app v8std_docs /app/v8std_docs/
COPY --chown=app:app mcp_server /app/mcp_server/

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    BSL_SERVER_PATH=/opt/bsl-language-server.jar

USER app
EXPOSE 8002

# Внутри контейнера слушаем 0.0.0.0:8002 (задано в main.py); адрес на хосте задаёт BIND_ADDRESS в compose
CMD ["python", "mcp_server/main.py"]
