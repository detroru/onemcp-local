"""Индексатор исходного кода модулей 1С в Qdrant"""

import logging
import uuid
from typing import List, Dict, Optional
from pathlib import Path
import httpx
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

# Попытка импортировать Chonkie (опционально)
try:
    from indexers.chonkie_utils import ChonkieChunkingService
    CHONKIE_AVAILABLE = True
except ImportError:
    CHONKIE_AVAILABLE = False

logger = logging.getLogger(__name__)


class CodeIndexer:
    """Индексатор исходного кода модулей 1С в Qdrant"""

    # Имя коллекции для исходного кода (multi-tenant)
    CODE_COLLECTION_PREFIX = "code_team_"

    def __init__(
        self,
        qdrant_url: str,
        embedding_service_url: str,
        embedding_info: EmbeddingInfo,
    ):
        """
        Инициализация индексатора кода

        Args:
            qdrant_url: URL Qdrant сервера
            embedding_service_url: URL Embedding Service
            embedding_info: Модель эмбеддингов (из GET /health embedding_service)
        """
        self.qdrant_client = QdrantClient(url=qdrant_url)
        self.embedding_service_url = embedding_service_url.rstrip('/')
        self.embedding_info = embedding_info
        self.embedding_dimension = embedding_info.dimension
        self.guard = CollectionGuard(self.qdrant_client, embedding_info)
        self.http_client = None

        # Инициализируем Chonkie для чанкинга кода
        self.chonkie_service = None
        if CHONKIE_AVAILABLE:
            self.chonkie_service = ChonkieChunkingService(
                embedding_service_url=embedding_service_url,
            )
            logger.info("✅ Code chunking enabled (Chonkie CodeChunker)")
        else:
            logger.warning("⚠️ Chonkie not available, code chunking will use simple splitting")

        logger.info(
            f"✅ CodeIndexer initialized: "
            f"Qdrant={qdrant_url}, Embeddings={embedding_service_url}, "
            f"CodeChunking={CHONKIE_AVAILABLE}"
        )

    def _get_collection_name(self, team_id: str) -> str:
        """Получение имени коллекции для команды"""
        return f"{self.CODE_COLLECTION_PREFIX}{team_id}"

    async def ensure_code_collection(self, team_id: str) -> bool:
        """
        Создает коллекцию для кода команды если ее еще нет

        Args:
            team_id: ID команды

        Returns:
            True если коллекция создана или уже существует
        """
        collection_name = self._get_collection_name(team_id)

        try:
            # Проверяем существование коллекции
            collections = self.qdrant_client.get_collections().collections
            if any(c.name == collection_name for c in collections):
                logger.info(f"📦 Коллекция {collection_name} уже существует")
                self.guard.check(collection_name)
                return True

            # Создаем новую коллекцию
            self.qdrant_client.create_collection(
                collection_name=collection_name,
                vectors_config=VectorParams(
                    size=self.embedding_dimension,
                    distance=Distance.COSINE
                ),
                metadata=self.embedding_info.to_metadata(),
            )
            self.guard.invalidate(collection_name)

            # Создаем индексы для эффективного поиска
            index_fields = [
                ("team_id", "keyword"),
                ("config_id", "keyword"),
                ("module_type", "keyword"),  # CommonModule, ManagerModule, FormModule, etc.
                ("module_name", "keyword"),
                ("object_type", "keyword"),  # Document, Catalog, etc.
                ("object_name", "keyword"),
                ("language", "keyword")  # 1c-bsl
            ]

            for field_name, field_schema in index_fields:
                try:
                    self.qdrant_client.create_payload_index(
                        collection_name,
                        field_name=field_name,
                        field_schema=field_schema
                    )
                    logger.debug(f"✅ Создан индекс для поля {field_name}")
                except Exception as e:
                    logger.debug(f"Индекс {field_name} уже существует или ошибка создания: {e}")

            logger.info(f"✅ Создана коллекция {collection_name}")
            return True

        except Exception as e:
            logger.error(f"❌ Ошибка создания коллекции {collection_name}: {e}")
            raise

    async def _ensure_http_client(self):
        """Обеспечивает наличие HTTP клиента"""
        if self.http_client is None:
            self.http_client = httpx.AsyncClient(timeout=300.0)

    async def generate_embeddings(
        self,
        texts: List[str],
        input_type: str = "document"
    ) -> List[List[float]]:
        """
        Генерация эмбедингов через Embedding Service

        Args:
            texts: Список текстов
            input_type: "document" (индексация) или "query" (запрос); префикс ставит сервис

        Returns:
            Список векторов эмбедингов
        """
        await self._ensure_http_client()

        # Разбиваем на батчи по 10
        batch_size = 10
        all_embeddings = []

        for i in range(0, len(texts), batch_size):
            batch = texts[i:i+batch_size]

            try:
                response = await self.http_client.post(
                    f"{self.embedding_service_url}/v1/embeddings",
                    json={"input": batch, "input_type": input_type}
                )
                response.raise_for_status()
                data = response.json()
                embeddings = [item["embedding"] for item in data["data"]]
                all_embeddings.extend(embeddings)
                logger.debug(f"✅ Сгенерировано {len(embeddings)} эмбедингов для кода")
            except Exception as e:
                logger.error(f"❌ Ошибка генерации эмбедингов: {e}")
                raise

        return all_embeddings

    async def _chunk_code(self, code: str, language: str = "bsl") -> List[str]:
        """
        Разбиение кода на чанки

        Args:
            code: Исходный код
            language: Язык программирования

        Returns:
            Список чанков кода
        """
        # Если Chonkie доступен, используем CodeChunker
        if self.chonkie_service and CHONKIE_AVAILABLE:
            try:
                chunks_data = await self.chonkie_service.chunk_code(
                    code=code,
                    language=language,
                    chunk_size=1000,
                )
                return [chunk["text"] for chunk in chunks_data]
            except Exception as e:
                logger.warning(f"⚠️ Ошибка CodeChunker, используем простое разбиение: {e}")

        # Простое разбиение по строкам (fallback)
        lines = code.split('\n')
        chunks = []
        current_chunk = []
        current_size = 0
        max_size = 50  # Максимум 50 строк на чанк

        for line in lines:
            current_chunk.append(line)
            current_size += 1

            if current_size >= max_size:
                chunks.append('\n'.join(current_chunk))
                # Перекрытие 5 строк
                current_chunk = current_chunk[-5:]
                current_size = len(current_chunk)

        # Добавляем последний чанк
        if current_chunk:
            chunks.append('\n'.join(current_chunk))

        return chunks if chunks else [code]

    async def index_module_code(
        self,
        team_id: str,
        config_id: str,
        module_name: str,
        module_type: str,
        code: str,
        object_type: Optional[str] = None,
        object_name: Optional[str] = None,
        metadata: Optional[Dict] = None
    ) -> Dict:
        """
        Индексация исходного кода модуля

        Args:
            team_id: ID команды
            config_id: ID конфигурации
            module_name: Имя модуля
            module_type: Тип модуля (CommonModule, ManagerModule, FormModule, etc.)
            code: Исходный код
            object_type: Тип объекта (Document, Catalog, etc.) - опционально
            object_name: Имя объекта - опционально
            metadata: Дополнительные метаданные - опционально

        Returns:
            Статистика индексации
        """
        logger.info(f"🚀 Индексация модуля {module_name} ({module_type})")

        try:
            # Создаем коллекцию если нужно
            await self.ensure_code_collection(team_id)

            # Разбиваем код на чанки по грамматике BSL (есть в tree-sitter-language-pack)
            code_chunks = await self._chunk_code(code, language="bsl")
            logger.info(f"📚 Код разбит на {len(code_chunks)} чанков")

            # Генерируем эмбединги
            embeddings = await self.generate_embeddings(code_chunks, input_type="document")

            # Подготавливаем точки для Qdrant
            points = []
            collection_name = self._get_collection_name(team_id)

            for idx, (chunk, embedding) in enumerate(zip(code_chunks, embeddings)):
                point_id = str(uuid.uuid4())

                payload = {
                    "team_id": team_id,
                    "config_id": config_id,
                    "module_name": module_name,
                    "module_type": module_type,
                    "language": "1c-bsl",
                    "chunk_index": idx,
                    "total_chunks": len(code_chunks),
                    "code": chunk
                }

                # Добавляем опциональные поля
                if object_type:
                    payload["object_type"] = object_type
                if object_name:
                    payload["object_name"] = object_name
                if metadata:
                    payload["metadata"] = metadata

                points.append(
                    PointStruct(
                        id=point_id,
                        vector=embedding,
                        payload=payload
                    )
                )

            # Загружаем в Qdrant
            self.qdrant_client.upsert(
                collection_name=collection_name,
                points=points
            )

            logger.info(f"✅ Проиндексировано {len(points)} чанков кода")

            return {
                "indexed_chunks": len(points),
                "module_name": module_name,
                "module_type": module_type,
                "collection": collection_name
            }

        except Exception as e:
            logger.error(f"❌ Ошибка индексации модуля {module_name}: {e}", exc_info=True)
            raise

    async def search_code(
        self,
        team_id: str,
        query: str,
        config_id: Optional[str] = None,
        module_type: Optional[str] = None,
        object_type: Optional[str] = None,
        limit: int = 10
    ) -> List[Dict]:
        """
        Поиск по исходному коду

        Args:
            team_id: ID команды
            query: Поисковый запрос
            config_id: ID конфигурации (опционально)
            module_type: Тип модуля (опционально)
            object_type: Тип объекта (опционально)
            limit: Максимальное количество результатов

        Returns:
            Список найденных фрагментов кода
        """
        collection_name = self._get_collection_name(team_id)

        # Валидируем query
        if not query or not query.strip():
            logger.warning("Пустой поисковый запрос")
            return []

        # Векторы другой модели несравнимы с запросом
        self.guard.check(collection_name)

        # Генерируем эмбединг для запроса
        embeddings = await self.generate_embeddings([query.strip()], input_type="query")
        query_vector = embeddings[0]

        # Подготавливаем фильтры
        filter_conditions = [
            FieldCondition(
                key="team_id",
                match=MatchValue(value=team_id)
            )
        ]

        if config_id:
            filter_conditions.append(
                FieldCondition(
                    key="config_id",
                    match=MatchValue(value=config_id)
                )
            )

        if module_type:
            filter_conditions.append(
                FieldCondition(
                    key="module_type",
                    match=MatchValue(value=module_type)
                )
            )

        if object_type:
            filter_conditions.append(
                FieldCondition(
                    key="object_type",
                    match=MatchValue(value=object_type)
                )
            )

        query_filter = Filter(must=filter_conditions)

        # Выполняем поиск
        search_result = self.qdrant_client.query_points(
            collection_name=collection_name,
            query=query_vector,
            query_filter=query_filter,
            limit=limit
        ).points

        # Форматируем результаты
        results = []
        for hit in search_result:
            results.append({
                "score": hit.score,
                "module_name": hit.payload.get("module_name"),
                "module_type": hit.payload.get("module_type"),
                "object_type": hit.payload.get("object_type"),
                "object_name": hit.payload.get("object_name"),
                "code": hit.payload.get("code"),
                "chunk_index": hit.payload.get("chunk_index"),
                "total_chunks": hit.payload.get("total_chunks"),
                "language": hit.payload.get("language")
            })

        return results

    async def delete_module(
        self,
        team_id: str,
        config_id: str,
        module_name: str
    ) -> Dict:
        """
        Удаление индексированного модуля

        Args:
            team_id: ID команды
            config_id: ID конфигурации
            module_name: Имя модуля

        Returns:
            Результат удаления
        """
        collection_name = self._get_collection_name(team_id)

        logger.info(f"🗑️  Удаление модуля {module_name}")

        try:
            # Подсчитываем количество чанков
            count_result = self.qdrant_client.count(
                collection_name=collection_name,
                count_filter=Filter(
                    must=[
                        FieldCondition(key="team_id", match=MatchValue(value=team_id)),
                        FieldCondition(key="config_id", match=MatchValue(value=config_id)),
                        FieldCondition(key="module_name", match=MatchValue(value=module_name))
                    ]
                )
            )
            chunks_count = count_result.count

            # Удаляем по фильтру
            self.qdrant_client.delete(
                collection_name=collection_name,
                points_selector=Filter(
                    must=[
                        FieldCondition(key="team_id", match=MatchValue(value=team_id)),
                        FieldCondition(key="config_id", match=MatchValue(value=config_id)),
                        FieldCondition(key="module_name", match=MatchValue(value=module_name))
                    ]
                )
            )

            logger.info(f"✅ Модуль {module_name} удален ({chunks_count} чанков)")

            return {
                "success": True,
                "module_name": module_name,
                "deleted_chunks": chunks_count
            }

        except Exception as e:
            logger.error(f"❌ Ошибка удаления модуля {module_name}: {e}")
            raise

    async def close(self):
        """Закрытие HTTP клиента и Chonkie service"""
        if self.http_client is not None:
            await self.http_client.aclose()
            self.http_client = None
            logger.info("✅ HTTP client closed")

        if self.chonkie_service is not None:
            await self.chonkie_service.close()
            logger.info("✅ Chonkie service closed")
