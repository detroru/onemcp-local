"""
MCP Resources Implementation
Ресурсы для доступа к документации и метаданным
"""

import os
import logging
from typing import Optional
from pydantic import BaseModel, Field
import asyncpg
import httpx

logger = logging.getLogger(__name__)


# ============================================================================
# Pydantic Models для Resources
# ============================================================================

class PlatformDocResource(BaseModel):
    """Документация платформы 1С"""
    version: str = Field(..., description="Версия платформы")
    topic: str = Field(..., description="Раздел документации")
    content: str = Field(..., description="Содержимое документации")
    url: Optional[str] = Field(None, description="Ссылка на оригинальную документацию")


class BSPDocResource(BaseModel):
    """Документация БСП"""
    subsystem: str = Field(..., description="Подсистема БСП")
    content: str = Field(..., description="Содержимое документации")
    methods_count: int = Field(0, description="Количество методов")


class ConfigMetadataResource(BaseModel):
    """Структура метаданных конфигурации"""
    config_name: str = Field(..., description="Имя конфигурации")
    config_version: Optional[str] = Field(None, description="Версия")
    objects_by_type: dict = Field(..., description="Объекты сгруппированные по типу")
    total_objects: int = Field(0, description="Общее количество объектов")


# ============================================================================
# MCP Resources Implementation
# ============================================================================

class MCPResources:
    """Реализация MCP ресурсов для OneMCP"""

    def __init__(self, db_pool: asyncpg.Pool):
        self.db_pool = db_pool

    async def get_platform_docs(
        self,
        version: str,
        topic: Optional[str] = None
    ) -> PlatformDocResource:
        """
        Получение документации платформы 1С

        Args:
            version: Версия платформы (например: "8.3.24")
            topic: Раздел документации (опционально)

        Returns:
            Документация платформы

        Note:
            Для MVP возвращается заглушка.
            В будущем будет интеграция с парсером документации из vibecoding1c
        """
        logger.info(f"MCP Resource: platform_docs - version={version}, topic={topic}")

        # Вызываем indexing API для поиска по документации
        indexing_api_url = os.getenv("INDEXING_API_URL", "http://indexing_api:8011").rstrip("/")

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    f"{indexing_api_url}/platform-docs/search",
                    json={
                        "query": topic or "overview",
                        "platform_version": version,
                        "limit": 5
                    }
                )

                if response.status_code == 200:
                    data = response.json()
                    results = data.get("results", [])

                    if results:
                        # Формируем контент из результатов поиска
                        content_parts = [f"# Документация платформы 1С:Предприятие {version}\n"]

                        if topic:
                            content_parts.append(f"## Поиск: {topic}\n")

                        content_parts.append(f"Найдено результатов: {len(results)}\n")

                        for idx, result in enumerate(results, 1):
                            content_parts.append(f"\n### {idx}. {result.get('name', 'Unknown')}")

                            if result.get('name_en'):
                                content_parts.append(f" ({result['name_en']})")

                            content_parts.append(f"\n**Релевантность:** {result.get('score', 0):.2f}\n")

                            if result.get('syntax'):
                                content_parts.append(f"**Синтаксис:**\n```\n{result['syntax']}\n```\n")

                            if result.get('description'):
                                content_parts.append(f"**Описание:** {result['description']}\n")

                            params = result.get('parameters', [])
                            if params:
                                content_parts.append("\n**Параметры:**\n")
                                for param in params:
                                    req = "обязательный" if param.get('required') else "необязательный"
                                    content_parts.append(
                                        f"- `{param.get('name')}` ({param.get('type')}, {req}): "
                                        f"{param.get('description', '')}\n"
                                    )

                            if result.get('return_type'):
                                content_parts.append(f"\n**Возвращает:** {result['return_type']}\n")

                            examples = result.get('examples', [])
                            if examples:
                                content_parts.append("\n**Примеры:**\n")
                                for example in examples:
                                    content_parts.append(f"```1c\n{example}\n```\n")

                        content = "".join(content_parts)
                    else:
                        content = f"""
# Документация платформы 1С:Предприятие {version}

## {topic or 'Общая справка'}

⚠️ **Примечание**: Документация не найдена. Возможно, .hbk файлы еще не загружены.

Загрузите .hbk файлы через Backoffice Dashboard (/bk).
"""
                else:
                    raise Exception(f"API returned status {response.status_code}")

        except Exception as e:
            logger.error(f"Ошибка поиска по документации: {e}")
            content = f"""
# Документация платформы 1С:Предприятие {version}

## {topic or 'Общая справка'}

⚠️ **Ошибка**: Не удалось получить документацию из индекса.

### Возможные причины:
- Indexing API недоступен
- .hbk файлы не загружены
- Ошибка поиска в Qdrant

Загрузите .hbk файлы через Backoffice Dashboard (/bk).
"""

        return PlatformDocResource(
            version=version,
            topic=topic or "overview",
            content=content,
            url=f"https://its.1c.ru/db/v8{version.replace('.', '')}/content"
        )

    async def get_bsp_docs(
        self,
        subsystem: Optional[str] = None,
        bsp_version: Optional[str] = None
    ) -> BSPDocResource:
        """
        Получение документации БСП (Библиотека Стандартных Подсистем)

        Args:
            subsystem: Подсистема БСП (опционально)
            bsp_version: Версия БСП (опционально, по умолчанию - последняя)

        Returns:
            Документация БСП
        """
        logger.info(f"MCP Resource: bsp_docs - subsystem={subsystem}, version={bsp_version}")

        # Вызываем indexing API для поиска по БСП
        indexing_api_url = os.getenv("INDEXING_API_URL", "http://indexing_api:8011").rstrip("/")

        try:
            # Настраиваем таймауты: 10 сек на подключение, 60 сек на чтение
            timeout = httpx.Timeout(60.0, connect=10.0)
            async with httpx.AsyncClient(timeout=timeout) as client:
                # Формируем запрос
                search_query = subsystem or "общая информация"

                response = await client.post(
                    f"{indexing_api_url}/bsp-docs/search",
                    json={
                        "query": search_query,
                        "bsp_version": bsp_version,
                        "subsystem": subsystem,
                        "exclude_deprecated": True,
                        "limit": 10
                    }
                )

                if response.status_code == 200:
                    data = response.json()
                    results = data.get("results", [])

                    if results:
                        # Формируем контент из результатов поиска
                        content_parts = ["# Библиотека Стандартных Подсистем (БСП)\n\n"]

                        if subsystem:
                            content_parts.append(f"## Подсистема: {subsystem}\n\n")

                        if bsp_version:
                            content_parts.append(f"**Версия БСП:** {bsp_version}\n\n")

                        content_parts.append(f"Найдено методов: {len(results)}\n\n")

                        for idx, result in enumerate(results, 1):
                            method_name = result.get('method_name', 'Unknown')
                            content_parts.append(f"### {idx}. {method_name}\n\n")

                            # Модуль и тип
                            if result.get('module_name'):
                                content_parts.append(f"**Модуль:** {result['module_name']}\n\n")
                            if result.get('module_type'):
                                content_parts.append(f"**Тип модуля:** {result['module_type']}\n\n")

                            # Флаги
                            flags = []
                            if result.get('is_export'):
                                flags.append("Экспортная")
                            if result.get('is_deprecated'):
                                flags.append("⚠️ Устаревшая")
                            if flags:
                                content_parts.append(f"**Флаги:** {', '.join(flags)}\n\n")

                            # Описание
                            if result.get('description'):
                                content_parts.append(f"**Описание:**\n{result['description']}\n\n")

                            # Сигнатура
                            if result.get('signature'):
                                content_parts.append(f"**Сигнатура:**\n```1c\n{result['signature']}\n```\n\n")

                            # Параметры
                            params = result.get('parameters', [])
                            if params:
                                content_parts.append("**Параметры:**\n")
                                for param in params:
                                    param_name = param.get('name', 'Unknown')
                                    param_type = param.get('type', '')
                                    param_desc = param.get('description', '')
                                    content_parts.append(f"- `{param_name}`")
                                    if param_type:
                                        content_parts.append(f" ({param_type})")
                                    if param_desc:
                                        content_parts.append(f": {param_desc}")
                                    content_parts.append("\n")
                                content_parts.append("\n")

                            # Возвращаемое значение
                            if result.get('return_type'):
                                content_parts.append(f"**Возвращает:** {result['return_type']}")
                                if result.get('return_description'):
                                    content_parts.append(f" - {result['return_description']}")
                                content_parts.append("\n\n")

                            # Пример использования
                            if result.get('example'):
                                content_parts.append(f"**Пример использования:**\n```1c\n{result['example']}\n```\n\n")

                            # Релевантность
                            if result.get('score'):
                                content_parts.append(f"*Релевантность: {result['score']:.4f}*\n\n")

                            content_parts.append("---\n\n")

                        content = "".join(content_parts)
                        methods_count = len(results)
                    else:
                        content = f"""
# Библиотека Стандартных Подсистем (БСП)

## {subsystem or 'Общая информация'}

⚠️ **Примечание**: Методы не найдены. Возможно, БСП документация еще не загружена.

Загрузите JSON файл с БСП документацией через Backoffice Dashboard (/bk).

### Основные подсистемы БСП:
- Работа с файлами
- Свойства объектов
- Печать
- Обмен данными
- Варианты отчетов
- Интеграция с внешними системами

### Полезные ссылки:
- [Официальная документация БСП](https://its.1c.ru/db/bsp)
"""
                        methods_count = 0
                else:
                    raise Exception(f"API returned status {response.status_code}")

        except httpx.TimeoutException as e:
            logger.error(f"Таймаут при запросе БСП документации: {e}")
            content = f"""
# Библиотека Стандартных Подсистем (БСП)

## {subsystem or 'Общая информация'}

⚠️ **Ошибка**: Превышено время ожидания ответа от Indexing API.

### Возможные причины:
- Indexing API перегружен
- Слишком большой объем данных для обработки

Попробуйте повторить запрос позже или обратитесь к администратору.

### Полезные ссылки:
- [Официальная документация БСП](https://its.1c.ru/db/bsp)
"""
            methods_count = 0
        except httpx.ConnectError as e:
            logger.error(f"Ошибка подключения к Indexing API: {e}")
            content = f"""
# Библиотека Стандартных Подсистем (БСП)

## {subsystem or 'Общая информация'}

⚠️ **Ошибка**: Не удалось подключиться к Indexing API.

### Возможные причины:
- Indexing API не запущен
- Проблемы с сетью

Проверьте статус сервисов и повторите попытку.

### Полезные ссылки:
- [Официальная документация БСП](https://its.1c.ru/db/bsp)
"""
            methods_count = 0
        except Exception as e:
            logger.error(f"Ошибка поиска по БСП документации: {e}")
            content = f"""
# Библиотека Стандартных Подсистем (БСП)

## {subsystem or 'Общая информация'}

⚠️ **Ошибка**: Не удалось получить документацию БСП из индекса.

### Возможные причины:
- Indexing API недоступен
- БСП документация не загружена
- Ошибка поиска в Qdrant

Загрузите JSON файл с БСП документацией через Backoffice Dashboard (/bk).

### Полезные ссылки:
- [Официальная документация БСП](https://its.1c.ru/db/bsp)
"""
            methods_count = 0

        return BSPDocResource(
            subsystem=subsystem or "overview",
            content=content,
            methods_count=methods_count
        )

    async def get_config_metadata(
        self,
        team_id: str,
        config_name: str
    ) -> ConfigMetadataResource:
        """
        Получение полной структуры метаданных конфигурации

        Args:
            team_id: UUID команды
            config_name: Имя конфигурации

        Returns:
            Структура метаданных
        """
        logger.info(
            f"MCP Resource: config_metadata - team={team_id}, config={config_name}"
        )

        async with self.db_pool.acquire() as conn:
            # Получаем конфигурацию
            config = await conn.fetchrow("""
                SELECT
                    id,
                    name,
                    display_name,
                    version,
                    objects_count
                FROM configurations
                WHERE team_id = $1 AND name = $2
                LIMIT 1
            """, team_id, config_name)

            if not config:
                raise Exception(f"Configuration '{config_name}' not found for team")

            config_id = config['id']

            # Получаем все объекты метаданных через Qdrant
            # Для этого используем поиск с пустым запросом и большим top_k
            # TODO: Оптимизировать - добавить прямой доступ к PostgreSQL для метаданных

            # Временное решение: получаем статистику из БД
            # В полной версии нужно сохранять метаданные в PostgreSQL отдельно

            objects_by_type = {
                "Справочники": [],
                "Документы": [],
                "РегистрыСведений": [],
                "РегистрыНакопления": [],
                "Обработки": [],
                "Отчеты": [],
                "Другое": []
            }

            return ConfigMetadataResource(
                config_name=config['name'],
                config_version=config['version'],
                objects_by_type=objects_by_type,
                total_objects=config['objects_count'] or 0,
            )

    async def get_config_object_details(
        self,
        team_id: str,
        config_name: str,
        object_full_name: str
    ) -> dict:
        """
        Получение детальной информации об объекте метаданных

        Args:
            team_id: UUID команды
            config_name: Имя конфигурации
            object_full_name: Полное имя объекта

        Returns:
            Детали объекта метаданных
        """
        logger.info(
            f"MCP Resource: object_details - "
            f"team={team_id}, config={config_name}, object={object_full_name}"
        )

        # TODO: Реализовать получение детальной информации
        # Нужно сохранять полные метаданные объектов в PostgreSQL

        return {
            "full_name": object_full_name,
            "config_name": config_name,
            "details": "Детальная информация будет доступна в следующих версиях",
            "attributes": [],
            "tabular_sections": [],
            "forms": [],
            "commands": []
        }
