"""Индексатор документации платформы 1С в Qdrant"""

import asyncio
import logging
import uuid
from typing import Awaitable, Callable, List, Dict, Optional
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
    MatchValue
)

from platform_docs.hbk_parser import HBKParser
from platform_docs.doc_models import Documentation, ParsedHBK

# Попытка импортировать Chonkie (опционально)
try:
    from indexers.chonkie_utils import ChonkieChunkingService
    CHONKIE_AVAILABLE = True
except ImportError:
    CHONKIE_AVAILABLE = False

logger = logging.getLogger(__name__)


class PlatformDocumentationIndexer:
    """Индексатор документации платформы 1С в Qdrant"""

    # Имя глобальной коллекции для документации платформы
    PLATFORM_DOCS_COLLECTION = "platform_docs"

    def __init__(
        self,
        qdrant_url: str,
        embedding_service_url: str,
        embedding_info: EmbeddingInfo,
        database_url: Optional[str] = None,
        use_semantic_chunking: bool = True
    ):
        """
        Инициализация индексатора

        Args:
            qdrant_url: URL Qdrant сервера
            embedding_service_url: URL Embedding Service
            embedding_info: Модель эмбеддингов (из GET /health embedding_service)
            database_url: URL базы данных PostgreSQL (опционально)
            use_semantic_chunking: Использовать ли семантический чанкинг (Chonkie)
        """
        self.qdrant_client = QdrantClient(url=qdrant_url)
        self.embedding_service_url = embedding_service_url.rstrip('/')
        self.embedding_info = embedding_info
        self.embedding_dimension = embedding_info.dimension
        self.guard = CollectionGuard(self.qdrant_client, embedding_info)
        self.http_client = None  # Создается при первом использовании
        self.hbk_parser = HBKParser()
        self.database_url = database_url
        self.db_pool = None

        # Инициализируем Chonkie если доступен и запрошен
        self.use_semantic_chunking = use_semantic_chunking and CHONKIE_AVAILABLE
        self.chonkie_service = None
        if self.use_semantic_chunking:
            self.chonkie_service = ChonkieChunkingService(
                embedding_service_url=embedding_service_url,
            )
            logger.info("✅ Semantic chunking enabled (Chonkie)")
        elif use_semantic_chunking and not CHONKIE_AVAILABLE:
            logger.warning("⚠️ Semantic chunking requested but Chonkie not available, using classic chunking")

        logger.info(
            f"✅ PlatformDocumentationIndexer initialized: "
            f"Qdrant={qdrant_url}, Embeddings={embedding_service_url}, DB={'enabled' if database_url else 'disabled'}, "
            f"SemanticChunking={self.use_semantic_chunking}"
        )

    def _drop_collection(self) -> None:
        """Удаляет коллекцию справочника, если она есть."""
        if self.qdrant_client.collection_exists(self.PLATFORM_DOCS_COLLECTION):
            self.qdrant_client.delete_collection(self.PLATFORM_DOCS_COLLECTION)
        self.guard.invalidate(self.PLATFORM_DOCS_COLLECTION)

    async def ensure_platform_collection(self) -> bool:
        """
        Создает коллекцию для документации платформы если ее еще нет

        Returns:
            True если коллекция создана или уже существует
        """
        try:
            # Коллекция от другой модели непригодна: справочник загружается целиком заново
            self.guard.drop_if_mismatched(self.PLATFORM_DOCS_COLLECTION)

            # Проверяем существование коллекции
            collections = self.qdrant_client.get_collections().collections
            if any(c.name == self.PLATFORM_DOCS_COLLECTION for c in collections):
                logger.info(f"📦 Коллекция {self.PLATFORM_DOCS_COLLECTION} уже существует")
                return True

            # Создаем новую коллекцию
            self.qdrant_client.create_collection(
                collection_name=self.PLATFORM_DOCS_COLLECTION,
                vectors_config=VectorParams(
                    size=self.embedding_dimension,
                    distance=Distance.COSINE
                ),
                metadata=self.embedding_info.to_metadata(),
            )
            self.guard.invalidate(self.PLATFORM_DOCS_COLLECTION)

            # Создаем индексы для эффективного поиска
            self.qdrant_client.create_payload_index(
                self.PLATFORM_DOCS_COLLECTION,
                field_name="platform_version",
                field_schema="keyword"
            )

            self.qdrant_client.create_payload_index(
                self.PLATFORM_DOCS_COLLECTION,
                field_name="doc_type",
                field_schema="keyword"
            )

            self.qdrant_client.create_payload_index(
                self.PLATFORM_DOCS_COLLECTION,
                field_name="category",
                field_schema="keyword"
            )

            logger.info(f"✅ Создана коллекция {self.PLATFORM_DOCS_COLLECTION}")
            return True

        except Exception as e:
            logger.error(f"❌ Ошибка создания коллекции {self.PLATFORM_DOCS_COLLECTION}: {e}")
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
                logger.info("✅ Database pool created for platform_indexer")
            except Exception as e:
                logger.error(f"❌ Failed to create database pool: {e}")
                self.db_pool = None

    async def _update_file_status(
        self,
        file_id: str,
        status: str,
        documents_count: Optional[int] = None,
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
                        UPDATE platform_doc_files
                        SET status = $1, documents_count = $2, indexed_at = NOW()
                        WHERE id = $3
                        """,
                        status, documents_count or 0, file_id
                    )
                    logger.info(f"✅ Updated file status to 'ready': {file_id}, documents: {documents_count}")
                elif status == "failed":
                    await conn.execute(
                        """
                        UPDATE platform_doc_files
                        SET status = $1, error_message = $2
                        WHERE id = $3
                        """,
                        status, error_message or "Unknown error", file_id
                    )
                    logger.info(f"✅ Updated file status to 'failed': {file_id}")
                else:
                    await conn.execute(
                        """
                        UPDATE platform_doc_files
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

    def _prepare_document_text(self, doc: Documentation) -> str:
        """
        Подготовка текста документа для индексации

        Args:
            doc: Документация элемента

        Returns:
            Текст для индексации
        """
        parts = []

        # Имя функции/метода
        if doc.name:
            parts.append(f"Имя: {doc.name}")
        if doc.name_en:
            parts.append(f"Name: {doc.name_en}")

        # Синтаксис
        if doc.syntax_ru:
            parts.append(f"Синтаксис: {doc.syntax_ru}")
        elif doc.syntax_en:
            parts.append(f"Syntax: {doc.syntax_en}")

        # Описание
        if doc.description:
            parts.append(f"Описание: {doc.description}")

        # Примеры (если есть)
        if doc.examples:
            examples_text = "\n\nПримеры:\n" + "\n".join(doc.examples)
            parts.append(examples_text)

        # Параметры
        if doc.parameters:
            params_text = "Параметры: " + ", ".join(
                f"{p.name} ({p.type})" for p in doc.parameters
            )
            parts.append(params_text)

        # Возвращаемое значение
        if doc.return_type:
            parts.append(f"Возвращает: {doc.return_type}")

        # Категория
        if doc.category:
            parts.append(f"Категория: {doc.category}")

        return " | ".join(parts)

    async def _prepare_document_chunks(self, doc: Documentation) -> List[str]:
        """
        Подготовка текста документа с семантическим чанкингом (если включен)

        Args:
            doc: Документация элемента

        Returns:
            Список чанков для индексации
        """
        full_text = self._prepare_document_text(doc)

        # Если семантический чанкинг не включен или текст короткий, возвращаем как есть
        if not self.use_semantic_chunking or len(full_text) < 1000:
            return [full_text]

        try:
            chunks_data = await self.chonkie_service.chunk_sentences(
                text=full_text,
                chunk_size=512,
                chunk_overlap=50,
            )
            return [chunk["text"] for chunk in chunks_data]
        except Exception as e:
            logger.warning(f"⚠️ Ошибка чанкинга, используем классический метод: {e}")
            return [full_text]

    async def index_hbk_file(
        self,
        hbk_file_path: Path,
        platform_version: str,
        file_id: Optional[str] = None,
        batch_size: int = 100,
        recreate: bool = False,
        progress: Optional[Callable[[int, int], Awaitable[None]]] = None,
        on_recreate: Optional[Callable[[], None]] = None,
    ) -> Dict:
        """
        Индексация .hbk файла в Qdrant

        Args:
            hbk_file_path: Путь к .hbk файлу
            platform_version: Версия платформы (например, "8.3.24")
            file_id: ID файла из БД (опционально)
            batch_size: Размер батча для индексации
            recreate: заменить коллекцию целиком. Прежняя удаляется только после того, как файл
                разобран и в нём нашлась документация: непригодный файл не уничтожает рабочий справочник
            progress: async (проиндексировано, всего) — вызывается после каждого батча
            on_recreate: вызывается сразу после удаления прежней коллекции: с этого момента
                при сбое в коллекции остаются частичные данные, и вызывающий должен их убрать

        Returns:
            Статистика индексации
        """
        logger.info(f"🚀 Начало индексации {hbk_file_path.name}, file_id={file_id}")

        try:
            # Парсим .hbk файл (7z и разбор — минуты CPU: в потоке, чтобы не блокировать event loop).
            # У каждого разбора свой HBKParser: парсер хранит временный каталог в атрибуте, и общий
            # экземпляр ломал соседний разбор (cleanup() одного обнулял _temp_dir другого).
            parse = asyncio.ensure_future(asyncio.to_thread(
                HBKParser().parse_hbk_file,
                hbk_file_path,
                version=platform_version,
            ))
            try:
                parsed_hbk: ParsedHBK = await asyncio.shield(parse)
            except asyncio.CancelledError:
                # Поток прервать нельзя. Ждём его окончания, чтобы задача (и слот индексации)
                # завершилась только после разбора: иначе следующая загрузка стартует параллельно
                await asyncio.wait({parse})
                raise

            if not parsed_hbk.documentation:
                logger.warning("⚠️ Не найдено документации для индексации")
                # Обновляем статус на failed
                await self._update_file_status(
                    file_id=file_id,
                    status="failed",
                    error_message="No documentation found in file"
                )
                return {
                    "indexed": 0,
                    "errors": len(parsed_hbk.errors),
                    "stats": parsed_hbk.stats
                }

            if recreate:
                await asyncio.to_thread(self._drop_collection)
                if on_recreate:
                    on_recreate()
            # Создаём коллекцию только когда есть что индексировать: пустая коллекция выглядела бы
            # как загруженный справочник с 0 документов
            await self.ensure_platform_collection()

            logger.info(f"📚 Распарсено {len(parsed_hbk.documentation)} документов")

            # Подготавливаем документы для индексации
            indexed_count = 0
            total_docs = len(parsed_hbk.documentation)

            # Отслеживаем первый и последний point_id
            first_point_id = None
            last_point_id = None

            for i in range(0, total_docs, batch_size):
                batch = parsed_hbk.documentation[i:i+batch_size]

                # Подготавливаем тексты для эмбедингов
                texts = [self._prepare_document_text(doc) for doc in batch]

                # Генерируем эмбединги
                embeddings = await self.generate_embeddings(texts, input_type="document")

                # Подготавливаем точки для Qdrant
                points = []
                for doc, embedding in zip(batch, embeddings):
                    point_id = str(uuid.uuid4())

                    # Сохраняем первый и последний ID
                    if first_point_id is None:
                        first_point_id = point_id
                    last_point_id = point_id

                    # Формируем payload, исключая пустые поля
                    payload = {
                        "platform_version": platform_version,
                        "doc_type": doc.type.value,
                        "name": doc.name,
                    }

                    # Добавляем file_id если передан
                    if file_id:
                        payload["file_id"] = file_id

                    # Добавляем необязательные поля только если они не пустые
                    if doc.name_en:
                        payload["name_en"] = doc.name_en
                    if doc.syntax_ru:
                        payload["syntax_ru"] = doc.syntax_ru
                    if doc.syntax_en:
                        payload["syntax_en"] = doc.syntax_en
                    if doc.description:
                        payload["description"] = doc.description
                    if doc.category:
                        payload["category"] = doc.category
                    if doc.return_type:
                        payload["return_type"] = doc.return_type
                    if doc.parameters:
                        payload["parameters"] = [
                            {
                                "name": p.name,
                                "type": p.type,
                                "description": p.description,
                                "required": p.required
                            }
                            for p in doc.parameters
                        ]
                    if doc.examples:
                        payload["examples"] = doc.examples
                    if doc.source_file:
                        payload["source_file"] = doc.source_file

                    # Для типов данных добавляем методы и свойства
                    if doc.type_methods:
                        payload["type_methods"] = doc.type_methods
                    if doc.type_properties:
                        payload["type_properties"] = [
                            {
                                "name": p.name,
                                "type": p.type,
                                "description": p.description
                            }
                            for p in doc.type_properties
                        ]

                    # Для перечислений добавляем значения
                    if doc.enum_values:
                        payload["enum_values"] = [
                            {
                                "name": v.name,
                                "name_en": v.name_en,
                                "description": v.description
                            }
                            for v in doc.enum_values
                        ]

                    points.append(
                        PointStruct(
                            id=point_id,
                            vector=embedding,
                            payload=payload
                        )
                    )

                # Загружаем в Qdrant
                self.qdrant_client.upsert(
                    collection_name=self.PLATFORM_DOCS_COLLECTION,
                    points=points
                )

                indexed_count += len(points)
                logger.info(
                    f"✅ Проиндексировано {indexed_count}/{total_docs} документов"
                )
                if progress:
                    await progress(indexed_count, total_docs)

            result = {
                "indexed": indexed_count,
                "errors": len(parsed_hbk.errors),
                "stats": parsed_hbk.stats,
                "platform_version": platform_version,
                "collection": self.PLATFORM_DOCS_COLLECTION,
                "first_point_id": first_point_id,
                "last_point_id": last_point_id
            }

            # Обновляем статус файла на "ready" после успешной индексации
            await self._update_file_status(
                file_id=file_id,
                status="ready",
                documents_count=indexed_count
            )

            logger.info(f"🎉 Индексация завершена: {indexed_count} документов")
            return result

        except Exception as e:
            logger.error(f"❌ Ошибка индексации: {e}", exc_info=True)
            # Обновляем статус на failed при ошибке
            await self._update_file_status(
                file_id=file_id,
                status="failed",
                error_message=str(e)
            )
            raise

    async def search_documentation(
        self,
        query: str,
        platform_version: Optional[str] = None,
        category: Optional[str] = None,
        limit: int = 10
    ) -> List[Dict]:
        """
        Поиск по документации платформы

        Args:
            query: Поисковый запрос
            platform_version: Версия платформы (опционально)
            category: Категория (опционально)
            limit: Максимальное количество результатов

        Returns:
            Список найденных документов
        """
        # Валидируем query
        if not query or not query.strip():
            logger.warning("Пустой поисковый запрос")
            return []

        # Векторы другой модели несравнимы с запросом: понятная ошибка вместо мусорной выдачи
        self.guard.check(self.PLATFORM_DOCS_COLLECTION)

        # Генерируем эмбединг для запроса
        embeddings = await self.generate_embeddings([query.strip()], input_type="query")
        query_vector = embeddings[0]

        # Подготавливаем фильтры (только для category, версию игнорируем)
        filter_conditions = []
        if category:
            filter_conditions.append(
                FieldCondition(
                    key="category",
                    match=MatchValue(value=category)
                )
            )

        query_filter = Filter(must=filter_conditions) if filter_conditions else None

        # Выполняем поиск (версия платформы не учитывается - возвращаем документацию из любой версии)
        search_result = self.qdrant_client.query_points(
            collection_name=self.PLATFORM_DOCS_COLLECTION,
            query=query_vector,
            query_filter=query_filter,
            limit=limit
        ).points

        # Форматируем результаты
        results = []
        for hit in search_result:
            results.append({
                "score": hit.score,
                "name": hit.payload.get("name"),
                "name_en": hit.payload.get("name_en"),
                "description": hit.payload.get("description"),
                "syntax": hit.payload.get("syntax_ru") or hit.payload.get("syntax_en"),
                "category": hit.payload.get("category"),
                "return_type": hit.payload.get("return_type"),
                "parameters": hit.payload.get("parameters", []),
                "examples": hit.payload.get("examples", []),
                "platform_version": hit.payload.get("platform_version")
            })

        return results

    # Типы документов, среди которых ищутся методы по имени
    METHOD_DOC_TYPES = ["global_function", "global_procedure", "object_method", "object_constructor"]
    SCROLL_BATCH = 1000

    def _scroll_points(self, scroll_filter: Optional[Filter], with_payload) -> List:
        """Полный обход точек коллекции по фильтру (scroll без векторного поиска)."""
        points: List = []
        offset = None
        while True:
            batch, offset = self.qdrant_client.scroll(
                collection_name=self.PLATFORM_DOCS_COLLECTION,
                scroll_filter=scroll_filter,
                limit=self.SCROLL_BATCH,
                offset=offset,
                with_payload=with_payload,
                with_vectors=False,
            )
            points.extend(batch)
            if offset is None:
                break
        return points

    @staticmethod
    def _format_doc_payload(payload: Dict) -> Dict:
        """Формат документа как в search_documentation (без score)."""
        return {
            "name": payload.get("name"),
            "name_en": payload.get("name_en"),
            "description": payload.get("description"),
            "syntax": payload.get("syntax_ru") or payload.get("syntax_en"),
            "category": payload.get("category"),
            "doc_type": payload.get("doc_type"),
            "return_type": payload.get("return_type"),
            "parameters": payload.get("parameters", []),
            "examples": payload.get("examples", []),
            "platform_version": payload.get("platform_version"),
        }

    async def find_docs_by_name_prefix(
        self,
        prefix: str,
        doc_types: List[str],
        platform_version: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict]:
        """Документы, чье имя (ru или en) начинается с prefix, среди заданных doc_type.

        В Qdrant нет текстового «starts-with» по payload, поэтому обход идет по
        doc_type-фильтру с клиентской проверкой имени. С payload читаются только
        имена, полные документы подгружаются через retrieve для совпавших."""
        from qdrant_client.models import MatchAny

        must = [FieldCondition(key="doc_type", match=MatchAny(any=doc_types))]
        if platform_version:
            must.append(FieldCondition(key="platform_version", match=MatchValue(value=platform_version)))

        prefix_lower = prefix.lower()
        matched_ids = []
        for point in self._scroll_points(Filter(must=must), with_payload=["name", "name_en"]):
            name = (point.payload.get("name") or "").lower()
            name_en = (point.payload.get("name_en") or "").lower()
            if name.startswith(prefix_lower) or name_en.startswith(prefix_lower):
                matched_ids.append(point.id)
                if len(matched_ids) >= limit:
                    break
        if not matched_ids:
            return []
        records = self.qdrant_client.retrieve(
            collection_name=self.PLATFORM_DOCS_COLLECTION,
            ids=matched_ids,
            with_payload=True,
            with_vectors=False,
        )
        unique: Dict = {}
        for record in records:
            unique.setdefault((record.payload.get("name"), record.payload.get("platform_version")), record.payload)
        return [self._format_doc_payload(p) for p in unique.values()]

    async def find_method_by_name(
        self,
        name: str,
        platform_version: Optional[str] = None,
        limit: int = 20,
    ) -> List[Dict]:
        """Точный поиск метода по имени (без эмбеддингов).

        Принимает короткое имя («Сообщить»), «Объект.Метод» или полное имя
        («Глобальный контекст.Сообщить»). Сортировка: (0) точное имя ru/en,
        (1) методы глобального контекста, (2) остальные."""
        from qdrant_client.models import MatchAny

        name = (name or "").split("(")[0].strip()
        if not name:
            return []
        name_lower = name.lower()
        qualifier, _, last = name.rpartition(".")
        qualifier_lower = qualifier.lower()
        last_lower = last.lower()

        version_cond = (
            [FieldCondition(key="platform_version", match=MatchValue(value=platform_version))]
            if platform_version else []
        )

        # 1. Точное совпадение по name / name_en (оба варианта в одном фильтре)
        exact_filter = Filter(
            must=version_cond,
            should=[
                FieldCondition(key="name", match=MatchValue(value=name)),
                FieldCondition(key="name_en", match=MatchValue(value=name)),
            ],
        )
        found: Dict = {}
        for point in self._scroll_points(exact_filter, with_payload=True):
            found[point.id] = point.payload

        # 2. Совпадение по последней части имени: «Сообщить» → «Глобальный контекст.Сообщить»,
        # «ДокументОбъект.Записать» → «ДокументОбъект.<Имя документа>.Записать»
        suffix_filter = Filter(must=version_cond + [
            FieldCondition(key="doc_type", match=MatchAny(any=self.METHOD_DOC_TYPES))
        ])
        suffix_ids = []
        for point in self._scroll_points(suffix_filter, with_payload=["name", "name_en"]):
            if point.id in found:
                continue
            for candidate in (point.payload.get("name") or "", point.payload.get("name_en") or ""):
                candidate_lower = candidate.lower()
                if candidate_lower.endswith("." + last_lower) and (
                    not qualifier or candidate_lower.startswith(qualifier_lower + ".")
                ):
                    suffix_ids.append(point.id)
                    break
        if suffix_ids:
            for record in self.qdrant_client.retrieve(
                collection_name=self.PLATFORM_DOCS_COLLECTION,
                ids=suffix_ids,
                with_payload=True,
                with_vectors=False,
            ):
                found[record.id] = record.payload

        def priority(payload: Dict) -> int:
            ru = (payload.get("name") or "").strip().lower()
            en = (payload.get("name_en") or "").strip().lower()
            if name_lower in (ru, en):
                return 0
            if ru.startswith("глобальный контекст.") or en.startswith("global context."):
                return 1
            return 2

        # Документ может быть записан несколькими чанками — оставляем по одному на (имя, версию)
        unique: Dict = {}
        for payload in sorted(found.values(), key=priority):
            unique.setdefault((payload.get("name"), payload.get("platform_version")), payload)
        ordered = list(unique.values())[:limit]
        results = []
        for payload in ordered:
            item = self._format_doc_payload(payload)
            item["matched_by"] = "name"
            results.append(item)
        logger.info(f"🔎 Поиск метода по имени '{name}': найдено {len(results)}")
        return results

    async def delete_version(self, platform_version: str) -> Dict:
        """
        Удаление всех документов версии платформы из Qdrant

        Args:
            platform_version: Версия платформы (например, "8.3.24")

        Returns:
            Результат удаления с количеством удаленных документов
        """
        logger.info(f"🗑️  Удаление документации версии {platform_version}")

        try:
            # Сначала подсчитываем количество документов для удаления
            count_result = self.qdrant_client.count(
                collection_name=self.PLATFORM_DOCS_COLLECTION,
                count_filter=Filter(
                    must=[
                        FieldCondition(
                            key="platform_version",
                            match=MatchValue(value=platform_version)
                        )
                    ]
                )
            )
            documents_count = count_result.count

            logger.info(f"📊 Найдено {documents_count} документов для версии {platform_version}")

            # Удаляем по фильтру platform_version
            delete_result = self.qdrant_client.delete(
                collection_name=self.PLATFORM_DOCS_COLLECTION,
                points_selector=Filter(
                    must=[
                        FieldCondition(
                            key="platform_version",
                            match=MatchValue(value=platform_version)
                        )
                    ]
                )
            )

            logger.info(f"✅ Документация версии {platform_version} удалена из Qdrant ({documents_count} документов)")

            return {
                "success": True,
                "platform_version": platform_version,
                "deleted_count": documents_count,
                "message": f"Deleted {documents_count} documents for version {platform_version}"
            }

        except Exception as e:
            logger.error(f"❌ Ошибка удаления версии {platform_version}: {e}")
            raise

    async def get_object_methods(
        self,
        object_name: str,
        element_type: str = "all",
        limit: int = 100
    ) -> Dict:
        """
        Получение всех методов и свойств объекта платформы

        Args:
            object_name: Имя объекта (например, "ДокументОбъект")
            element_type: Тип элемента: "method", "property" или "all"
            limit: Максимальное количество результатов

        Returns:
            Словарь с методами и свойствами объекта
        """
        logger.info(f"🔍 Получение методов объекта: {object_name}, тип: {element_type}")

        try:
            # Подготавливаем фильтры
            filter_conditions = []

            # Фильтр по имени объекта - используем prefix match
            # Методы объекта имеют формат: "ДокументОбъект.Метод"
            # Поэтому ищем документы, где name начинается с "ДокументОбъект."
            from qdrant_client.models import MatchAny

            # Фильтруем по типу документа
            if element_type == "method":
                filter_conditions.append(
                    FieldCondition(
                        key="doc_type",
                        match=MatchValue(value="object_method")
                    )
                )
            elif element_type == "property":
                filter_conditions.append(
                    FieldCondition(
                        key="doc_type",
                        match=MatchValue(value="object_property")
                    )
                )
            else:  # "all"
                filter_conditions.append(
                    FieldCondition(
                        key="doc_type",
                        match=MatchAny(any=["object_method", "object_property"])
                    )
                )

            # Используем scroll для получения всех точек с фильтром
            # Scroll API позволяет получить все документы без векторного поиска
            all_points = []
            offset = None

            while True:
                # Получаем батч документов
                remaining = max(1, limit - len(all_points))
                scroll_result = self.qdrant_client.scroll(
                    collection_name=self.PLATFORM_DOCS_COLLECTION,
                    scroll_filter=Filter(must=filter_conditions) if filter_conditions else None,
                    limit=min(100, remaining),  # Батч размером до 100
                    offset=offset,
                    with_payload=True,
                    with_vectors=False  # Векторы не нужны
                )

                points, offset = scroll_result

                # Фильтруем точки по имени объекта (prefix match)
                # Проверяем, что name начинается с "object_name."
                for point in points:
                    name = point.payload.get("name", "")
                    # Проверяем точное совпадение префикса
                    if name.startswith(f"{object_name}."):
                        all_points.append(point)

                # Если достигли лимита или больше нет точек
                if offset is None or len(all_points) >= limit:
                    break

            # Обрезаем до лимита
            all_points = all_points[:limit]

            logger.info(f"📊 Найдено {len(all_points)} элементов для объекта {object_name}")

            # Разделяем на методы и свойства
            methods = []
            properties = []

            for point in all_points:
                payload = point.payload
                item = {
                    "name": payload.get("name"),
                    "name_en": payload.get("name_en"),
                    "type": payload.get("doc_type"),
                    "syntax": payload.get("syntax_ru") or payload.get("syntax_en"),
                    "description": payload.get("description"),
                    "category": payload.get("category"),
                    "return_type": payload.get("return_type"),
                    "parameters": payload.get("parameters", []),
                    "examples": payload.get("examples", []),
                    "platform_version": payload.get("platform_version")
                }

                if payload.get("doc_type") == "object_method":
                    methods.append(item)
                elif payload.get("doc_type") == "object_property":
                    properties.append(item)

            # Определяем версию платформы (берем из первого элемента)
            platform_version = None
            if all_points:
                platform_version = all_points[0].payload.get("platform_version")

            result = {
                "object_name": object_name,
                "total_count": len(all_points),
                "methods": methods,
                "properties": properties,
                "platform_version": platform_version
            }

            logger.info(
                f"✅ Результат: {len(methods)} методов, {len(properties)} свойств"
            )

            return result

        except Exception as e:
            logger.error(f"❌ Ошибка получения методов объекта {object_name}: {e}")
            raise

    async def get_type_methods(
        self,
        type_name: str,
        platform_version: Optional[str] = None,
        limit: int = 50
    ) -> Dict:
        """
        Получение методов типа данных платформы

        Args:
            type_name: Имя типа данных (например, "ТаблицаЗначений", "Строка", "Массив")
            platform_version: Фильтр по версии платформы (опционально)
            limit: Максимальное количество результатов

        Returns:
            Словарь с информацией о типе и его методах
        """
        # Векторы другой модели несравнимы с запросом
        self.guard.check(self.PLATFORM_DOCS_COLLECTION)

        logger.info(f"🔍 Получение методов типа: {type_name}")

        try:
            # Сначала попробуем найти через семантический поиск
            embeddings = await self.generate_embeddings(
                [f"тип данных {type_name} методы свойства"],
                input_type="query"
            )
            query_vector = embeddings[0]

            # Подготавливаем фильтры
            filter_conditions = [
                FieldCondition(
                    key="doc_type",
                    match=MatchValue(value="data_type")
                )
            ]

            if platform_version:
                filter_conditions.append(
                    FieldCondition(
                        key="platform_version",
                        match=MatchValue(value=platform_version)
                    )
                )

            # Поиск типа данных
            search_result = self.qdrant_client.query_points(
                collection_name=self.PLATFORM_DOCS_COLLECTION,
                query=query_vector,
                query_filter=Filter(must=filter_conditions),
                limit=limit
            ).points

            # Ищем точное совпадение имени
            found_type = None
            for hit in search_result:
                name = hit.payload.get("name", "")
                if name.lower() == type_name.lower() or name.lower().startswith(type_name.lower()):
                    found_type = hit
                    break

            # Если не нашли по DATA_TYPE, попробуем поискать среди объектов
            if not found_type:
                # Поиск среди OBJECT типов
                filter_conditions_obj = [
                    FieldCondition(
                        key="doc_type",
                        match=MatchValue(value="object")
                    )
                ]
                search_result_obj = self.qdrant_client.query_points(
                    collection_name=self.PLATFORM_DOCS_COLLECTION,
                    query=query_vector,
                    query_filter=Filter(must=filter_conditions_obj),
                    limit=limit
                ).points

                for hit in search_result_obj:
                    name = hit.payload.get("name", "")
                    if name.lower() == type_name.lower():
                        found_type = hit
                        break

            if not found_type:
                logger.info(f"⚠️ Тип данных '{type_name}' не найден")
                return {
                    "found": False,
                    "type_name": type_name,
                    "description": None,
                    "methods": [],
                    "properties": [],
                    "examples": [],
                    "platform_version": platform_version
                }

            payload = found_type.payload

            # Извлекаем методы и свойства из payload
            type_methods = payload.get("type_methods", [])
            type_properties = payload.get("type_properties", [])

            # Если методов нет в payload, ищем методы объекта
            if not type_methods:
                methods_result = await self.get_object_methods(
                    object_name=type_name,
                    element_type="method",
                    limit=limit
                )
                type_methods = [m.get("name", "").replace(f"{type_name}.", "") for m in methods_result.get("methods", [])]

            result = {
                "found": True,
                "type_name": payload.get("name"),
                "name_en": payload.get("name_en"),
                "description": payload.get("description"),
                "methods": type_methods,
                "properties": type_properties,
                "examples": payload.get("examples", []),
                "platform_version": payload.get("platform_version")
            }

            logger.info(f"✅ Найден тип '{type_name}': {len(type_methods)} методов, {len(type_properties)} свойств")
            return result

        except Exception as e:
            logger.error(f"❌ Ошибка получения методов типа {type_name}: {e}")
            raise

    async def _collect_enum_values_by_prefix(
        self, enum_name: str, platform_version: Optional[str] = None
    ) -> List[Dict]:
        """Значения перечисления из страниц «<Перечисление>.<Значение>» (doc_type=object_property)."""
        if not enum_name:
            return []
        prefix = f"{enum_name}."
        docs = await self.find_docs_by_name_prefix(
            prefix, ["object_property"], platform_version, limit=200
        )
        values: List[Dict] = []
        seen = set()
        for doc in docs:
            full_name = doc.get("name") or ""
            if not full_name.lower().startswith(prefix.lower()):
                continue
            short = full_name[len(prefix):].strip()
            # Вложенные свойства («Перечисление.Значение.Свойство») значениями не являются
            if not short or "." in short or short.lower() in seen:
                continue
            seen.add(short.lower())
            values.append({
                "name": short,
                "name_en": (doc.get("name_en") or "").split(".")[-1].strip(),
                "description": doc.get("description") or "",
            })
        return values

    async def get_enumeration(
        self,
        enum_name: str,
        platform_version: Optional[str] = None
    ) -> Dict:
        """
        Получение значений перечисления платформы

        Args:
            enum_name: Имя перечисления (например, "РежимЗаписиДокумента", "ВидСравнения")
            platform_version: Фильтр по версии платформы (опционально)

        Returns:
            Словарь с информацией о перечислении и его значениях
        """
        # Векторы другой модели несравнимы с запросом
        self.guard.check(self.PLATFORM_DOCS_COLLECTION)

        logger.info(f"🔍 Получение перечисления: {enum_name}")

        try:
            # Семантический поиск перечисления
            embeddings = await self.generate_embeddings(
                [f"перечисление {enum_name} значения"],
                input_type="query"
            )
            query_vector = embeddings[0]

            # Фильтр по типу документа
            filter_conditions = [
                FieldCondition(
                    key="doc_type",
                    match=MatchValue(value="enumeration")
                )
            ]

            if platform_version:
                filter_conditions.append(
                    FieldCondition(
                        key="platform_version",
                        match=MatchValue(value=platform_version)
                    )
                )

            # Поиск перечисления
            search_result = self.qdrant_client.query_points(
                collection_name=self.PLATFORM_DOCS_COLLECTION,
                query=query_vector,
                query_filter=Filter(must=filter_conditions),
                limit=20
            ).points

            # Ищем точное или близкое совпадение
            found_enum = None
            for hit in search_result:
                name = hit.payload.get("name", "")
                # Проверяем точное совпадение или включение имени
                if name.lower() == enum_name.lower() or enum_name.lower() in name.lower():
                    found_enum = hit
                    break

            # Если не нашли среди ENUMERATION, ищем среди всех документов
            if not found_enum:
                search_result_all = self.qdrant_client.query_points(
                    collection_name=self.PLATFORM_DOCS_COLLECTION,
                    query=query_vector,
                    limit=20
                ).points

                for hit in search_result_all:
                    name = hit.payload.get("name", "")
                    if name.lower() == enum_name.lower() or enum_name.lower() in name.lower():
                        found_enum = hit
                        break

            # В shcntx значения системных перечислений — отдельные страницы
            # «<Перечисление>.<Значение>»; на странице самого перечисления они
            # могут отсутствовать, а сама страница — быть не проиндексирована
            prefix_enum_name = found_enum.payload.get("name") if found_enum else enum_name
            prefix_values = await self._collect_enum_values_by_prefix(prefix_enum_name, platform_version)

            if not found_enum and prefix_values:
                logger.info(f"✅ Перечисление '{enum_name}': страницы нет, значения собраны по префиксу ({len(prefix_values)})")
                return {
                    "found": True,
                    "enum_name": enum_name,
                    "name_en": None,
                    "description": None,
                    "values": prefix_values,
                    "platform_version": platform_version
                }

            if not found_enum:
                logger.info(f"⚠️ Перечисление '{enum_name}' не найдено")
                return {
                    "found": False,
                    "enum_name": enum_name,
                    "description": None,
                    "values": [],
                    "platform_version": platform_version
                }

            payload = found_enum.payload

            # Извлекаем значения перечисления
            enum_values = list(payload.get("enum_values", []))
            known = {(v.get("name") or "").lower() for v in enum_values if isinstance(v, dict)}
            enum_values.extend(v for v in prefix_values if v["name"].lower() not in known)

            result = {
                "found": True,
                "enum_name": payload.get("name"),
                "name_en": payload.get("name_en"),
                "description": payload.get("description"),
                "values": enum_values,
                "platform_version": payload.get("platform_version")
            }

            logger.info(f"✅ Найдено перечисление '{enum_name}': {len(enum_values)} значений")
            return result

        except Exception as e:
            logger.error(f"❌ Ошибка получения перечисления {enum_name}: {e}")
            raise

    async def get_constant(
        self,
        constant_name: str,
        platform_version: Optional[str] = None
    ) -> Dict:
        """
        Получение информации о константе глобального контекста

        Args:
            constant_name: Имя константы (например, "Символы.ПС", "КодВозвратаДиалога.Да")
            platform_version: Фильтр по версии платформы (опционально)

        Returns:
            Словарь с информацией о константе
        """
        # Векторы другой модели несравнимы с запросом
        self.guard.check(self.PLATFORM_DOCS_COLLECTION)

        logger.info(f"🔍 Получение константы: {constant_name}")

        try:
            # Семантический поиск константы
            embeddings = await self.generate_embeddings(
                [f"константа {constant_name}"],
                input_type="query"
            )
            query_vector = embeddings[0]

            # Фильтр по типу документа
            filter_conditions = [
                FieldCondition(
                    key="doc_type",
                    match=MatchValue(value="constant")
                )
            ]

            if platform_version:
                filter_conditions.append(
                    FieldCondition(
                        key="platform_version",
                        match=MatchValue(value=platform_version)
                    )
                )

            # Поиск константы
            search_result = self.qdrant_client.query_points(
                collection_name=self.PLATFORM_DOCS_COLLECTION,
                query=query_vector,
                query_filter=Filter(must=filter_conditions),
                limit=20
            ).points

            # Ищем точное или близкое совпадение
            found_const = None
            for hit in search_result:
                name = hit.payload.get("name", "")
                if name.lower() == constant_name.lower() or constant_name.lower() in name.lower():
                    found_const = hit
                    break

            # Если не нашли среди констант, ищем среди глобальных свойств
            if not found_const:
                filter_conditions_props = [
                    FieldCondition(
                        key="doc_type",
                        match=MatchValue(value="global_property")
                    )
                ]

                search_result_props = self.qdrant_client.query_points(
                    collection_name=self.PLATFORM_DOCS_COLLECTION,
                    query=query_vector,
                    query_filter=Filter(must=filter_conditions_props),
                    limit=20
                ).points

                for hit in search_result_props:
                    name = hit.payload.get("name", "")
                    if name.lower() == constant_name.lower() or constant_name.lower() in name.lower():
                        found_const = hit
                        break

            if not found_const:
                logger.info(f"⚠️ Константа '{constant_name}' не найдена")
                return {
                    "found": False,
                    "constant_name": constant_name,
                    "type": None,
                    "description": None,
                    "examples": [],
                    "platform_version": platform_version
                }

            payload = found_const.payload

            result = {
                "found": True,
                "constant_name": payload.get("name"),
                "name_en": payload.get("name_en"),
                "type": payload.get("return_type") or payload.get("type"),
                "description": payload.get("description"),
                "examples": payload.get("examples", []),
                "platform_version": payload.get("platform_version")
            }

            logger.info(f"✅ Найдена константа '{constant_name}'")
            return result

        except Exception as e:
            logger.error(f"❌ Ошибка получения константы {constant_name}: {e}")
            raise

    async def close(self):
        """Закрытие HTTP клиента, Chonkie service и пула БД"""
        if self.http_client is not None:
            await self.http_client.aclose()
            self.http_client = None
        if self.chonkie_service is not None:
            await self.chonkie_service.close()
            self.chonkie_service = None
        if self.db_pool is not None:
            await self.db_pool.close()
            self.db_pool = None
            logger.info("✅ Database pool closed for platform_indexer")
