"""Индексатор документации БСП (Библиотека Стандартных Подсистем) в Qdrant"""

import logging
import math
import re
import uuid
import json
from typing import Awaitable, Callable, List, Dict, NamedTuple, Optional
from pathlib import Path
import httpx
import asyncpg
from qdrant_client import QdrantClient
from common.embedding import CollectionGuard, EmbeddingInfo
from qdrant_client.models import (
    Distance,
    VectorParams,
    PointStruct,
    Filter,
    FieldCondition,
    MatchText,
    MatchValue
)

# Попытка импортировать Chonkie (опционально)
try:
    from indexers.chonkie_utils import ChonkieChunkingService
    CHONKIE_AVAILABLE = True
except ImportError:
    CHONKIE_AVAILABLE = False

logger = logging.getLogger(__name__)

# Точный канал поиска: сколько одноимённых методов забирать на сортировку
# (в реальных конфигурациях обработчики вроде ПриДобавленииОбработчиковОбновления встречаются в 50+ модулях)
EXACT_NAME_FETCH_LIMIT = 256
# Фраза длиннее — уже не имя метода, точный канал не запускается
MAX_NAME_WORDS = 6

MATCH_EXACT_NAME = "exact_name"
MATCH_SEMANTIC = "semantic"

# Хвост вставленного вызова: "(Текст);", "()", ";"
_CALL_TAIL_RE = re.compile(r"\s*(\(.*\))?\s*;?\s*$", re.DOTALL)
_QUALIFIED_NAME_RE = re.compile(r"^(\w+)\.(\w+)$")
_WORD_RE = re.compile(r"^\w+$")


class NameQuery(NamedTuple):
    """Запрос, похожий на имя метода: ключи в нижнем регистре."""
    module_key: Optional[str]
    method_key: str
    # Явный идентификатор (CamelCase или Модуль.Метод): точные совпадения занимают всю выдачу
    is_identifier: bool


def _parse_name_query(query: str) -> Optional[NameQuery]:
    """
    Распознаёт в запросе имя метода БСП.

    "СообщитьПользователю", "ОбщегоНазначения.СообщитьПользователю(Текст);" — идентификаторы;
    "сообщить пользователю", "печать" — имя словами (слова склеиваются);
    фразы со знаками препинания и длиннее MAX_NAME_WORDS слов — None.
    """
    text = _CALL_TAIL_RE.sub("", (query or "").strip())
    if not text:
        return None

    qualified = _QUALIFIED_NAME_RE.match(text)
    if qualified:
        return NameQuery(qualified.group(1).lower(), qualified.group(2).lower(), True)

    words = text.split()
    if not words or len(words) > MAX_NAME_WORDS or not all(_WORD_RE.match(w) for w in words):
        return None

    if len(words) == 1:
        word = words[0]
        is_camel_case = any(ch.isupper() for ch in word[1:])
        return NameQuery(None, word.lower(), is_camel_case)

    return NameQuery(None, "".join(words).lower(), False)


def _exact_rank_key(point) -> tuple:
    """
    Порядок одноимённых методов из разных модулей.

    Эвристика (признака «модуль из БСП» в данных нет): сначала актуальные, затем документированные,
    затем модуль с более коротким именем — корневой ОбщегоНазначения короче клонов
    ОбщегоНазначенияБПО / ОбщегоНазначенияЭДКОКлиентСервер; при равенстве — плотный score.
    """
    payload = point.payload or {}
    return (
        bool(payload.get("is_deprecated")),
        not payload.get("description"),
        len(payload.get("module_name") or ""),
        -(point.score or 0.0),
    )


class BspDocumentationIndexer:
    """Индексатор документации БСП в Qdrant"""

    # Имя глобальной коллекции для документации БСП
    BSP_DOCS_COLLECTION = "bsp_docs"

    def __init__(
        self,
        qdrant_url: str,
        embedding_service_url: str,
        embedding_info: EmbeddingInfo,
        database_url: Optional[str] = None,
        use_sentence_chunking: bool = True
    ):
        """
        Инициализация индексатора

        Args:
            qdrant_url: URL Qdrant сервера
            embedding_service_url: URL Embedding Service
            embedding_info: Модель эмбеддингов (из GET /health embedding_service)
            database_url: URL базы данных PostgreSQL (опционально)
            use_sentence_chunking: Использовать ли чанкинг по предложениям (Chonkie)
        """
        self.qdrant_client = QdrantClient(url=qdrant_url)
        self.embedding_service_url = embedding_service_url.rstrip('/')
        self.embedding_info = embedding_info
        self.embedding_dimension = embedding_info.dimension
        self.guard = CollectionGuard(self.qdrant_client, embedding_info)
        self.http_client = None  # Создается при первом использовании
        self.database_url = database_url
        self.db_pool = None

        # Инициализируем Chonkie если доступен и запрошен
        self.use_sentence_chunking = use_sentence_chunking and CHONKIE_AVAILABLE
        self.chonkie_service = None
        if self.use_sentence_chunking:
            self.chonkie_service = ChonkieChunkingService(
                embedding_service_url=embedding_service_url,
            )
            logger.info("✅ Sentence chunking enabled (Chonkie)")
        elif use_sentence_chunking and not CHONKIE_AVAILABLE:
            logger.warning("⚠️ Sentence chunking requested but Chonkie not available, using classic chunking")

        logger.info(
            f"✅ BspDocumentationIndexer initialized: "
            f"Qdrant={qdrant_url}, Embeddings={embedding_service_url}, DB={'enabled' if database_url else 'disabled'}, "
            f"SentenceChunking={self.use_sentence_chunking}"
        )

    async def ensure_bsp_collection(self) -> bool:
        """
        Создает коллекцию для документации БСП если ее еще нет

        Returns:
            True если коллекция создана или уже существует
        """
        try:
            # Коллекция от другой модели непригодна: справочник загружается целиком заново
            self.guard.drop_if_mismatched(self.BSP_DOCS_COLLECTION)

            # Проверяем существование коллекции
            collections = self.qdrant_client.get_collections().collections
            if any(c.name == self.BSP_DOCS_COLLECTION for c in collections):
                logger.info(f"📦 Коллекция {self.BSP_DOCS_COLLECTION} уже существует")
                return True

            # Создаем новую коллекцию
            self.qdrant_client.create_collection(
                collection_name=self.BSP_DOCS_COLLECTION,
                vectors_config=VectorParams(
                    size=self.embedding_dimension,
                    distance=Distance.COSINE
                ),
                metadata=self.embedding_info.to_metadata(),
            )
            self.guard.invalidate(self.BSP_DOCS_COLLECTION)

            # Создаем индексы для эффективного поиска
            # Обрабатываем ошибки создания индексов (индекс может уже существовать)
            index_fields = [
                ("bsp_version", "keyword"),
                ("module_type", "keyword"),
                ("subsystem", "keyword"),
                ("method_type", "keyword"),
                ("is_deprecated", "keyword")
            ]

            for field_name, field_schema in index_fields:
                try:
                    self.qdrant_client.create_payload_index(
                        self.BSP_DOCS_COLLECTION,
                        field_name=field_name,
                        field_schema=field_schema
                    )
                    logger.info(f"✅ Создан индекс для поля {field_name}")
                except Exception as e:
                    # Индекс может уже существовать - это нормально
                    logger.debug(f"Индекс {field_name} уже существует или ошибка создания: {e}")

            logger.info(f"✅ Создана коллекция {self.BSP_DOCS_COLLECTION}")
            return True

        except Exception as e:
            logger.error(f"❌ Ошибка создания коллекции {self.BSP_DOCS_COLLECTION}: {e}")
            raise

    async def _ensure_http_client(self):
        """Обеспечивает наличие HTTP клиента"""
        if self.http_client is None:
            # Увеличен таймаут для обработки больших документов
            self.http_client = httpx.AsyncClient(timeout=600.0)

    async def _ensure_db_pool(self):
        """Обеспечивает наличие пула соединений с БД"""
        if self.database_url and self.db_pool is None:
            try:
                self.db_pool = await asyncpg.create_pool(self.database_url, min_size=1, max_size=3)
                logger.info("✅ Database pool created for bsp_indexer")
            except Exception as e:
                logger.error(f"❌ Failed to create database pool: {e}")
                self.db_pool = None

    async def _update_file_status(
        self,
        file_id: str,
        status: str,
        modules_count: Optional[int] = None,
        methods_count: Optional[int] = None,
        error_message: Optional[str] = None
    ):
        """Обновление статуса файла в БД"""
        if not self.database_url or not file_id:
            return

        try:
            await self._ensure_db_pool()
            if not self.db_pool:
                return

            async with self.db_pool.acquire() as conn:
                if status == "ready":
                    await conn.execute(
                        """
                        UPDATE bsp_doc_files
                        SET status = $1, modules_count = $2, methods_count = $3, indexed_at = NOW()
                        WHERE id = $4
                        """,
                        status, modules_count or 0, methods_count or 0, file_id
                    )
                    logger.info(f"✅ Updated file status to 'ready': {file_id}, modules: {modules_count}, methods: {methods_count}")
                elif status == "failed":
                    await conn.execute(
                        """
                        UPDATE bsp_doc_files
                        SET status = $1, error_message = $2
                        WHERE id = $3
                        """,
                        status, error_message or "Unknown error", file_id
                    )
                    logger.info(f"✅ Updated file status to 'failed': {file_id}")
                else:
                    await conn.execute(
                        """
                        UPDATE bsp_doc_files
                        SET status = $1
                        WHERE id = $2
                        """,
                        status, file_id
                    )
                    logger.info(f"✅ Updated file status to '{status}': {file_id}")
        except Exception as e:
            logger.error(f"❌ Failed to update file status in database: {e}")

    async def generate_embeddings(
        self,
        texts: List[str],
        input_type: str = "document"
    ) -> List[List[float]]:
        """
        Генерация эмбедингов через Embedding Service с батчингом

        Args:
            texts: Список текстов
            input_type: "document" (индексация) или "query" (запрос); префикс ставит сервис

        Returns:
            Список векторов эмбедингов
        """
        await self._ensure_http_client()

        # Разбиваем на батчи по 10 для предотвращения перегрузки
        batch_size = 10
        all_embeddings = []

        for i in range(0, len(texts), batch_size):
            batch = texts[i:i+batch_size]

            try:
                response = await self.http_client.post(
                    f"{self.embedding_service_url}/v1/embeddings",
                    json={
                        "input": batch,
                        "input_type": input_type
                    }
                )
                response.raise_for_status()
                data = response.json()
                # Извлекаем эмбеддинги из OpenAI-совместимого формата
                embeddings = [item["embedding"] for item in data["data"]]
                all_embeddings.extend(embeddings)
                logger.info(f"✅ Сгенерировано {len(embeddings)} эмбедингов (батч {i//batch_size + 1}/{(len(texts) + batch_size - 1)//batch_size})")
            except Exception as e:
                logger.error(f"❌ Ошибка генерации эмбедингов для батча {i//batch_size + 1}: {e}")
                raise

        return all_embeddings

    def _prepare_method_text(self, method: Dict, module: Dict) -> str:
        """
        Подготовка текста метода для индексации

        Args:
            method: Метод БСП
            module: Модуль, содержащий метод

        Returns:
            Текст для индексации
        """
        parts = []

        # Имя метода
        if method.get('name'):
            parts.append(f"Метод: {method['name']}")

        # Модуль
        if module.get('moduleName'):
            parts.append(f"Модуль: {module['moduleName']}")

        # Тип метода
        if method.get('type'):
            parts.append(f"Тип: {method['type']}")

        # Сигнатура
        if method.get('signature'):
            parts.append(f"Сигнатура: {method['signature']}")

        # Описание
        if method.get('description'):
            parts.append(f"Описание: {method['description']}")

        # Полное описание
        if method.get('fullDescription'):
            parts.append(f"Подробное описание: {method['fullDescription']}")

        # Примеры (если есть)
        if method.get('examples'):
            examples_text = "\n\nПримеры:\n" + "\n".join(method['examples'])
            parts.append(examples_text)

        # Параметры
        if method.get('parameters'):
            params_text = "Параметры: " + ", ".join(
                f"{p['name']} ({p.get('type', 'неизвестно')})" for p in method['parameters']
            )
            parts.append(params_text)

        # Возвращаемое значение
        if method.get('returnType'):
            parts.append(f"Возвращает: {method['returnType']}")

        # Подсистема
        if module.get('subsystem'):
            parts.append(f"Подсистема: {module['subsystem']}")

        # Тип модуля
        if module.get('moduleType'):
            parts.append(f"Тип модуля: {module['moduleType']}")

        return " | ".join(parts)

    async def _prepare_method_chunks(self, method: Dict, module: Dict) -> List[str]:
        """
        Подготовка текста метода с чанкингом по предложениям (если включен)

        Args:
            method: Метод БСП
            module: Модуль, содержащий метод

        Returns:
            Список чанков для индексации
        """
        full_text = self._prepare_method_text(method, module)

        # Если чанкинг не включен или текст короткий, возвращаем как есть
        if not self.use_sentence_chunking or len(full_text) < 1000:
            return [full_text]

        # Используем чанкинг по предложениям для длинных описаний
        try:
            chunks_data = await self.chonkie_service.chunk_sentences(
                text=full_text,
                chunk_size=512,
                chunk_overlap=50
            )
            return [chunk["text"] for chunk in chunks_data]
        except Exception as e:
            logger.warning(f"⚠️ Ошибка чанкинга по предложениям, используем классический метод: {e}")
            return [full_text]

    async def index_bsp_json(
        self,
        json_file_path: Path,
        bsp_version: str,
        file_id: Optional[str] = None,
        batch_size: int = 100,
        recreate: bool = False,
        progress: Optional[Callable[[int, int], Awaitable[None]]] = None,
        on_recreate: Optional[Callable[[], None]] = None,
    ) -> Dict:
        """
        Индексация JSON файла БСП в Qdrant

        Args:
            json_file_path: Путь к JSON файлу БСП
            bsp_version: Версия БСП (например, "3.1")
            file_id: ID файла из БД (опционально)
            batch_size: Размер батча для индексации
            recreate: заменить коллекцию целиком (прежняя удаляется после того, как JSON прочитан
                и в нём нашлись модули)
            progress: async (проиндексировано, всего) — вызывается после каждого батча
            on_recreate: вызывается сразу после удаления прежней коллекции (дальше при сбое остаются
                частичные данные, которые должен убрать вызывающий)

        Returns:
            Статистика индексации
        """
        logger.info(f"🚀 Начало индексации {json_file_path.name}, file_id={file_id}")

        try:
            # Читаем JSON файл
            with open(json_file_path, 'r', encoding='utf-8') as f:
                bsp_data = json.load(f)

            metadata = bsp_data.get('metadata', {})
            modules = bsp_data.get('modules', [])

            if not modules:
                logger.warning("⚠️ Не найдено модулей для индексации")
                await self._update_file_status(
                    file_id=file_id,
                    status="failed",
                    error_message="No modules found in file"
                )
                return {
                    "indexed": 0,
                    "modules_count": 0,
                    "methods_count": 0
                }

            logger.info(f"📚 Найдено {len(modules)} модулей")

            if recreate and self.qdrant_client.collection_exists(self.BSP_DOCS_COLLECTION):
                self.qdrant_client.delete_collection(self.BSP_DOCS_COLLECTION)
                self.guard.invalidate(self.BSP_DOCS_COLLECTION)
                if on_recreate:
                    on_recreate()
            # Создаем коллекцию если нужно
            await self.ensure_bsp_collection()

            # Подготавливаем методы для индексации
            indexed_count = 0
            total_methods = 0

            # Подсчитываем общее количество методов
            for module in modules:
                total_methods += len(module.get('methods', []))

            logger.info(f"📚 Всего методов для индексации: {total_methods}")

            # Собираем все методы с контекстом модуля
            all_method_contexts = []
            for module in modules:
                for method in module.get('methods', []):
                    all_method_contexts.append({
                        'method': method,
                        'module': module
                    })

            # Индексируем батчами
            for i in range(0, len(all_method_contexts), batch_size):
                batch = all_method_contexts[i:i+batch_size]

                # Подготавливаем тексты для эмбедингов
                texts = [
                    self._prepare_method_text(ctx['method'], ctx['module'])
                    for ctx in batch
                ]

                # Генерируем эмбединги
                embeddings = await self.generate_embeddings(texts, input_type="document")

                # Подготавливаем точки для Qdrant
                points = []
                for ctx, embedding in zip(batch, embeddings):
                    method = ctx['method']
                    module = ctx['module']

                    point_id = str(uuid.uuid4())

                    # Формируем payload
                    payload = {
                        "bsp_version": bsp_version,
                        "module_name": module.get('moduleName', ''),
                        "module_type": module.get('moduleType', ''),
                        "subsystem": module.get('subsystem', ''),
                        "method_id": method.get('methodId', ''),
                        "method_name": method.get('name', ''),
                        "method_type": method.get('type', ''),
                        "signature": method.get('signature', ''),
                        "is_deprecated": method.get('isDeprecated', False),
                    }

                    # Добавляем file_id если передан
                    if file_id:
                        payload["file_id"] = file_id

                    # Добавляем необязательные поля только если они не пустые
                    if method.get('description'):
                        payload["description"] = method['description']
                    if method.get('fullDescription'):
                        payload["full_description"] = method['fullDescription']
                    if method.get('returnType'):
                        payload["return_type"] = method['returnType']
                    if method.get('parameters'):
                        payload["parameters"] = method['parameters']
                    if method.get('examples'):
                        payload["examples"] = method['examples']
                    if method.get('deprecationNote'):
                        payload["deprecation_note"] = method['deprecationNote']
                    if method.get('relatedMethods'):
                        payload["related_methods"] = method['relatedMethods']
                    if module.get('filePath'):
                        payload["file_path"] = module['filePath']

                    points.append(
                        PointStruct(
                            id=point_id,
                            vector=embedding,
                            payload=payload
                        )
                    )

                # Загружаем в Qdrant
                self.qdrant_client.upsert(
                    collection_name=self.BSP_DOCS_COLLECTION,
                    points=points
                )

                indexed_count += len(points)
                logger.info(
                    f"✅ Проиндексировано {indexed_count}/{total_methods} методов"
                )
                if progress:
                    await progress(indexed_count, total_methods)

            result = {
                "indexed": indexed_count,
                "modules_count": len(modules),
                "methods_count": total_methods,
                "bsp_version": bsp_version,
                "collection": self.BSP_DOCS_COLLECTION,
            }

            # Обновляем статус в БД
            if file_id:
                await self._update_file_status(
                    file_id=file_id,
                    status="ready",
                    modules_count=len(modules),
                    methods_count=total_methods
                )

            logger.info(f"✅ Индексация завершена: {result}")
            return result

        except Exception as e:
            logger.error(f"❌ Ошибка индексации БСП: {e}", exc_info=True)

            # Обновляем статус на failed
            if file_id:
                await self._update_file_status(
                    file_id=file_id,
                    status="failed",
                    error_message=str(e)
                )

            raise

    async def search_bsp_methods(
        self,
        query: str,
        bsp_version: Optional[str] = None,
        module_type: Optional[str] = None,
        subsystem: Optional[str] = None,
        exclude_deprecated: bool = True,
        limit: int = 5
    ) -> List[Dict]:
        """
        Поиск методов БСП по запросу: точное имя метода + семантический поиск.

        Если запрос похож на имя метода (СообщитьПользователю, «сообщить пользователю»,
        ОбщегоНазначения.СообщитьПользователю), сначала идут методы с этим именем (match_type
        "exact_name", exact_name_total — сколько всего модулей с таким именем), затем
        семантические результаты (match_type "semantic").

        Args:
            query: Поисковый запрос
            bsp_version: Фильтр по версии БСП (опционально)
            module_type: Фильтр по типу модуля (опционально)
            subsystem: Фильтр по подсистеме (опционально)
            exclude_deprecated: Исключить устаревшие методы
            limit: Количество результатов

        Returns:
            Список найденных методов
        """
        # Валидация запроса
        if not query or not query.strip():
            logger.warning("⚠️ Пустой поисковый запрос")
            return []

        await self._ensure_http_client()

        # Векторы другой модели несравнимы с запросом
        self.guard.check(self.BSP_DOCS_COLLECTION)

        # Генерируем эмбединг для запроса
        embeddings = await self.generate_embeddings([query.strip()], input_type="query")
        query_vector = embeddings[0]

        # Формируем фильтры
        must_conditions = []

        if bsp_version:
            must_conditions.append(
                FieldCondition(key="bsp_version", match=MatchValue(value=bsp_version))
            )

        if module_type:
            must_conditions.append(
                FieldCondition(key="module_type", match=MatchValue(value=module_type))
            )

        if subsystem:
            must_conditions.append(
                FieldCondition(key="subsystem", match=MatchValue(value=subsystem))
            )

        if exclude_deprecated:
            must_conditions.append(
                FieldCondition(key="is_deprecated", match=MatchValue(value=False))
            )

        filter_obj = Filter(must=must_conditions) if must_conditions else None

        # Точный канал: e5 почти не реагирует на имена в CamelCase, поэтому имя ищем фильтром
        exact_points: List = []
        name_query = _parse_name_query(query)
        if name_query:
            exact_points = self._search_exact_name(name_query, query_vector, must_conditions)
        exact_total = len(exact_points)
        exact_slots = limit if name_query and name_query.is_identifier else math.ceil(limit / 2)
        exact_shown = exact_points[:exact_slots]

        # Семантический канал: с запасом на дубли точных результатов
        semantic_points = self.qdrant_client.query_points(
            collection_name=self.BSP_DOCS_COLLECTION,
            query=query_vector,
            query_filter=filter_obj,
            limit=limit + len(exact_shown)
        ).points

        results = [
            {**p.payload, "score": p.score, "match_type": MATCH_EXACT_NAME, "exact_name_total": exact_total}
            for p in exact_shown
        ]
        seen_ids = {p.id for p in exact_shown}
        for p in semantic_points:
            if len(results) >= limit:
                break
            if p.id in seen_ids:
                continue
            seen_ids.add(p.id)
            results.append({**p.payload, "score": p.score, "match_type": MATCH_SEMANTIC})

        return results

    def _search_exact_name(self, name_query: NameQuery, query_vector: List[float], must_conditions: List) -> List:
        """
        Методы с именем из запроса (без учёта регистра), упорядоченные _exact_rank_key.

        MatchText в Qdrant сравнивает токены в нижнем регистре (кириллица тоже) и требует лишь
        наличия всех токенов запроса, а имена с "_" бьются на несколько токенов. Поэтому после
        Qdrant — точная сверка имени в Python.
        """
        name_conditions = [FieldCondition(key="method_name", match=MatchText(text=name_query.method_key))]
        if name_query.module_key:
            name_conditions.append(FieldCondition(key="module_name", match=MatchText(text=name_query.module_key)))

        points = self.qdrant_client.query_points(
            collection_name=self.BSP_DOCS_COLLECTION,
            query=query_vector,
            query_filter=Filter(must=must_conditions + name_conditions),
            limit=EXACT_NAME_FETCH_LIMIT
        ).points

        def same_name(p) -> bool:
            payload = p.payload or {}
            if (payload.get("method_name") or "").lower() != name_query.method_key:
                return False
            if name_query.module_key and (payload.get("module_name") or "").lower() != name_query.module_key:
                return False
            return True

        return sorted((p for p in points if same_name(p)), key=_exact_rank_key)

    async def close(self):
        """Закрытие HTTP клиента, Chonkie service и пула БД"""
        if self.http_client:
            await self.http_client.aclose()
            logger.info("✅ HTTP client closed")

        if self.chonkie_service:
            await self.chonkie_service.close()
            logger.info("✅ Chonkie service closed")

        if self.db_pool:
            await self.db_pool.close()
            logger.info("✅ Database pool closed")
