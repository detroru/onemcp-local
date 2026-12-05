"""
Hybrid Indexer для OneMCP
Индексация конфигураций 1С в Qdrant (векторный поиск) + PostgreSQL JSONB (связи)
Поддерживает мультитенантность: одна коллекция Qdrant на команду (team)

Стратегия поиска:
- Новые коллекции: hybrid search (BM25 sparse + dense) с Fusion.RRF
- Старые коллекции: dense-only (backward compatible)
BM25 отлично ловит точные имена методов/объектов 1С (ПолучитьСтруктуруХраненияБазыДанных и т.д.)
"""

import json
import logging
import time
import uuid
import asyncio
from typing import List, Dict, Any, Optional, Callable, TypedDict
from dataclasses import dataclass
import httpx
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
)
from qdrant_client import QdrantClient
from common.embedding import CollectionGuard, EmbeddingInfo, EmbeddingModelMismatch
from qdrant_client.models import (
    Distance,
    VectorParams,
    PointStruct,
    Filter,
    FieldCondition,
    MatchValue,
    SparseVectorParams,
    SparseIndexParams,
    SparseVector,
    Prefetch,
    FusionQuery,
    Fusion,
)


# Именованные векторы в hybrid-коллекциях
DENSE_VECTOR_NAME = "dense"
SPARSE_VECTOR_NAME = "bm25"
BM25_MODEL_NAME = "Qdrant/bm25"

# Коэффициент расширения кандидатов для RRF (top_k * PREFETCH_MULTIPLIER)
PREFETCH_MULTIPLIER = 4

# Режимы поиска: гибрид (BM25 + dense, RRF) или только вектор
SEARCH_MODE_HYBRID = "hybrid"
SEARCH_MODE_DENSE = "dense"


# Типы для улучшенной типизации
@dataclass
class IndexingStats:
    """Статистика индексации"""

    indexed_count: int
    collection_name: str
    config_id: Optional[str] = None
    config_name: Optional[str] = None
    embedding_tokens: Optional[int] = None
    error: Optional[str] = None


class SearchResult(TypedDict):
    """Результат поиска"""

    score: float
    object_name: Optional[str]
    object_type: Optional[str]
    synonym: Optional[str]
    comment: Optional[str]
    config_name: Optional[str]
    subsystem_path: Optional[str]


class DocumentPayload(TypedDict):
    """Payload документа для индексации"""

    team_id: str
    config_id: str
    config_name: str
    object_type: str
    object_name: str
    object_full_name: str
    synonym: str
    comment: str
    subsystem_path: str


logger = logging.getLogger(__name__)


class HybridIndexerError(Exception):
    """Базовое исключение для ошибок индексации"""

    pass


class HybridIndexer:
    """
    Гибридный индексатор для OneMCP

    Архитектура согласно .docs/architecture.md:
    - Qdrant: одна коллекция на команду (team_{team_id})
    - PostgreSQL JSONB: связи между объектами метаданных
    - Embedding Service: локальный FastAPI сервис (dense vectors)
    - fastembed BM25: sparse vectors для точного поиска имён

    Hybrid search через Qdrant Query API:
    - Prefetch dense (cosine similarity) + sparse (BM25)
    - Fusion.RRF для объединения результатов
    """

    def __init__(
        self,
        qdrant_url: str,
        embedding_service_url: str,
        embedding_info: EmbeddingInfo,
    ):
        self.qdrant_client = QdrantClient(url=qdrant_url)
        self.embedding_service_url = embedding_service_url.rstrip("/")
        # Размер вектора и модель берутся из GET /health embedding_service
        self.embedding_info = embedding_info
        self.embedding_dimension = embedding_info.dimension
        self.guard = CollectionGuard(self.qdrant_client, embedding_info)
        self._http_client: Optional[httpx.AsyncClient] = None

        # BM25 sparse модель (lazy init, может не быть fastembed)
        self._bm25_model = None
        self._hybrid_enabled = False
        self._init_bm25()

        # Кэш типов коллекций: {collection_name: is_hybrid}
        # Исключает лишний GET /collections/{name} на каждый поиск
        self._hybrid_collection_cache: Dict[str, bool] = {}

        logger.info(
            f"✅ HybridIndexer initialized: Qdrant={qdrant_url}, "
            f"Embeddings={embedding_service_url}, "
            f"HybridSearch={'enabled (BM25+dense)' if self._hybrid_enabled else 'disabled (dense-only)'}"
        )

    def _init_bm25(self) -> None:
        """Инициализация BM25 модели через fastembed (не блокирует, если нет пакета)"""
        try:
            from fastembed import SparseTextEmbedding
            self._bm25_model = SparseTextEmbedding(model_name=BM25_MODEL_NAME)
            self._hybrid_enabled = True
            logger.info(f"✅ BM25 sparse model loaded: {BM25_MODEL_NAME}")
        except ImportError:
            logger.warning(
                "⚠️  fastembed не установлен — hybrid search отключён. "
                "Установите: pip install 'qdrant-client[fastembed]>=1.12.0' fastembed>=0.4.0"
            )
        except Exception as e:
            logger.warning(f"⚠️  Не удалось загрузить BM25 модель: {e} — будет dense-only поиск")

    def _encode_sparse(self, texts: List[str], is_query: bool = False) -> List[SparseVector]:
        """
        Кодирование текстов в BM25 sparse векторы.

        Args:
            texts: Список текстов
            is_query: True для запросов (query_embed), False для документов (embed)

        Returns:
            Список SparseVector готовых для Qdrant
        """
        if not self._bm25_model or not texts:
            return []

        try:
            if is_query:
                raw = list(self._bm25_model.query_embed(texts))
            else:
                raw = list(self._bm25_model.embed(texts))

            return [
                SparseVector(
                    indices=emb.indices.tolist(),
                    values=emb.values.tolist(),
                )
                for emb in raw
            ]
        except Exception as e:
            logger.warning(f"⚠️  BM25 encoding failed: {e} — будет использован только dense вектор")
            return []

    def _is_hybrid_collection(self, collection_name: str) -> bool:
        """
        Проверяет, поддерживает ли коллекция hybrid search.
        Hybrid = named vectors (dict) + sparse vectors config.
        Результат кэшируется: схема коллекции не меняется без переиндексации.
        """
        if collection_name in self._hybrid_collection_cache:
            return self._hybrid_collection_cache[collection_name]
        try:
            info = self.qdrant_client.get_collection(collection_name)
            vectors_cfg = info.config.params.vectors
            sparse_cfg = info.config.params.sparse_vectors
            result = isinstance(vectors_cfg, dict) and bool(sparse_cfg)
        except Exception:
            result = False
        self._hybrid_collection_cache[collection_name] = result
        return result

    def _invalidate_collection_cache(self, collection_name: str) -> None:
        """Сброс кэша типа коллекции (вызывать после пересоздания)"""
        self._hybrid_collection_cache.pop(collection_name, None)

    @property
    def http_client(self) -> httpx.AsyncClient:
        """Lazy initialization HTTP клиента"""
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(timeout=60.0)
        return self._http_client

    def get_collection_name(self, team_id: str) -> str:
        """Имя коллекции Qdrant (одна на команду)"""
        clean_id = team_id.replace("-", "")[:16]
        return f"team_{clean_id}"

    async def create_team_collection(self, team_id: str) -> bool:
        """
        Создаёт коллекцию Qdrant для команды если ещё нет.

        - Если fastembed доступен → hybrid коллекция (named dense + sparse BM25)
        - Иначе → dense-only (legacy)
        """
        collection_name = self.get_collection_name(team_id)

        try:
            collections = self.qdrant_client.get_collections().collections
            if any(c.name == collection_name for c in collections):
                logger.info(f"📦 Коллекция {collection_name} уже существует")
                # Дописывать векторы новой модели в коллекцию со старыми нельзя
                self.guard.check(collection_name)
                return True

            if self._hybrid_enabled:
                self.qdrant_client.create_collection(
                    collection_name=collection_name,
                    vectors_config={
                        DENSE_VECTOR_NAME: VectorParams(
                            size=self.embedding_dimension,
                            distance=Distance.COSINE,
                        )
                    },
                    sparse_vectors_config={
                        SPARSE_VECTOR_NAME: SparseVectorParams(
                            index=SparseIndexParams(on_disk=False)
                        )
                    },
                    metadata=self.embedding_info.to_metadata(),
                )
                logger.info(f"✅ Создана hybrid-коллекция {collection_name} (dense+BM25)")
            else:
                self.qdrant_client.create_collection(
                    collection_name=collection_name,
                    vectors_config=VectorParams(
                        size=self.embedding_dimension, distance=Distance.COSINE
                    ),
                    metadata=self.embedding_info.to_metadata(),
                )
                logger.info(f"✅ Создана dense-only коллекция {collection_name}")

            # Сбрасываем кэш — тип коллекции мог измениться
            self._invalidate_collection_cache(collection_name)
            self.guard.invalidate(collection_name)
            return True

        except EmbeddingModelMismatch:
            raise
        except Exception as e:
            logger.error(f"❌ Ошибка создания коллекции {collection_name}: {e}")
            raise HybridIndexerError(f"Failed to create collection: {e}") from e

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type((httpx.HTTPError, httpx.TimeoutException)),
        reraise=True,
    )
    async def _generate_embeddings_batch(
        self, batch: List[str], input_type: str = "document"
    ) -> List[List[float]]:
        """Генерация dense эмбедингов для одного батча с retry"""
        response = await self.http_client.post(
            f"{self.embedding_service_url}/v1/embeddings",
            json={"input": batch, "input_type": input_type},
        )
        response.raise_for_status()

        data = response.json()
        embeddings = [item["embedding"] for item in data["data"]]

        for i, embedding in enumerate(embeddings):
            if not embedding:
                raise ValueError(f"Empty embedding returned for batch item {i}")
            if len(embedding) != self.embedding_dimension:
                raise ValueError(
                    f"Invalid embedding dimension {len(embedding)} for batch item {i}, "
                    f"expected {self.embedding_dimension}"
                )
            if not all(isinstance(x, (int, float)) for x in embedding):
                raise ValueError(f"Invalid embedding data type for batch item {i}")

        return embeddings

    async def generate_embeddings(
        self, texts: List[str], input_type: str = "document"
    ) -> List[List[float]]:
        """
        Генерация dense эмбедингов через Embedding Service.

        Args:
            texts: Список текстов
            input_type: 'document' (индексация) или 'query' (поисковый запрос);
                префикс модели добавляет сам сервис
        """
        if not texts:
            return []

        try:
            batch_size = 20
            all_embeddings = []

            for i in range(0, len(texts), batch_size):
                batch = texts[i : i + batch_size]
                try:
                    batch_embeddings = await self._generate_embeddings_batch(batch, input_type)
                    all_embeddings.extend(batch_embeddings)
                    logger.info(
                        f"🔄 Сгенерировано {len(batch_embeddings)} эмбедингов "
                        f"(батч {i // batch_size + 1})"
                    )
                except Exception as e:
                    logger.error(f"❌ Ошибка генерации батча {i // batch_size + 1}: {e}")
                    raise

            logger.info(f"✅ Всего сгенерировано {len(all_embeddings)} эмбедингов")
            return all_embeddings

        except httpx.HTTPError as e:
            logger.error(f"❌ HTTP ошибка при генерации эмбедингов: {e}")
            raise HybridIndexerError(f"Embedding service error: {e}") from e
        except Exception as e:
            logger.error(f"❌ Ошибка генерации эмбедингов: {e}")
            raise HybridIndexerError(f"Failed to generate embeddings: {e}") from e

    async def search(
        self,
        team_id: str,
        query: str,
        config_name: Optional[str] = None,
        top_k: int = 5,
        filters: Optional[Dict[str, Any]] = None,
        search_mode: str = SEARCH_MODE_HYBRID,
    ) -> List[SearchResult]:
        """
        Поиск по коллекции команды.

        Для hybrid-коллекций (BM25 + dense + RRF), для legacy — dense-only.
        Hybrid search существенно улучшает точные совпадения имён методов и объектов 1С.

        Args:
            team_id: UUID команды
            query: Поисковый запрос
            config_name: Опционально — фильтр по имени конфигурации
            top_k: Количество результатов
            filters: Дополнительные фильтры (object_type, subsystem_path и т.д.)
            search_mode: 'hybrid' (по умолчанию: BM25 + dense, если коллекция это поддерживает)
                или 'dense' (только вектор; нужен для замера качества, см. docs/embeddings.md)

        Raises:
            EmbeddingModelMismatch: коллекция проиндексирована другой моделью эмбеддингов
        """
        if search_mode not in (SEARCH_MODE_HYBRID, SEARCH_MODE_DENSE):
            raise ValueError(f"Неизвестный режим поиска: {search_mode}")
        if not query or not query.strip():
            logger.warning("⚠️  Пустой поисковый запрос")
            return []

        query = query.strip()
        collection_name = self.get_collection_name(team_id)

        # Проверка существования коллекции
        collections = self.qdrant_client.get_collections().collections
        if not any(c.name == collection_name for c in collections):
            logger.warning(f"⚠️  Коллекция {collection_name} не найдена")
            return []

        # Векторы другой модели несравнимы с запросом: вместо мусорной выдачи — понятная ошибка
        self.guard.check(collection_name)

        # Dense embedding (всегда нужен)
        query_embedding = (await self.generate_embeddings([query], input_type="query"))[0]

        # Построение фильтра
        must_conditions = [
            FieldCondition(key="team_id", match=MatchValue(value=team_id))
        ]
        if config_name:
            must_conditions.append(
                FieldCondition(key="config_name", match=MatchValue(value=config_name))
            )
        filters = dict(filters or {})
        # Только сами объекты метаданных: документы реквизитов/форм/ресурсов
        # выглядели бы в выдаче дублями родительского объекта
        # (явный entity_type от клиента имеет приоритет)
        filters.setdefault("entity_type", "metadata_object")
        for key, value in filters.items():
            must_conditions.append(
                FieldCondition(key=key, match=MatchValue(value=value))
            )
        search_filter = Filter(must=must_conditions) if must_conditions else None

        # Тип коллекции — определяем один раз, используем в двух ветках
        collection_is_hybrid = self._is_hybrid_collection(collection_name)
        use_hybrid = (
            self._hybrid_enabled and collection_is_hybrid and search_mode == SEARCH_MODE_HYBRID
        )

        if use_hybrid:
            search_results = self._search_hybrid(
                collection_name=collection_name,
                query=query,
                dense_vector=query_embedding,
                search_filter=search_filter,
                top_k=top_k,
            )
            logger.info(
                f"🔍 Hybrid search (BM25+dense+RRF): {len(search_results)} результатов "
                f"для '{query}'"
            )
        elif collection_is_hybrid:
            # Коллекция hybrid (named vectors), но поиск только по вектору (search_mode=dense)
            # или fastembed недоступен.
            # Явно указываем using=DENSE_VECTOR_NAME — в named-vector коллекции
            # нет unnamed default vector и без using Qdrant вернёт ошибку.
            search_results = self.qdrant_client.query_points(
                collection_name=collection_name,
                query=query_embedding,
                using=DENSE_VECTOR_NAME,
                limit=top_k,
                query_filter=search_filter,
            ).points
            logger.info(
                f"🔍 Dense fallback (hybrid-col, fastembed недоступен): "
                f"{len(search_results)} результатов для '{query}'"
            )
        else:
            # Legacy dense-only коллекция (unnamed default vector)
            search_results = self.qdrant_client.query_points(
                collection_name=collection_name,
                query=query_embedding,
                limit=top_k,
                query_filter=search_filter,
            ).points
            logger.info(
                f"🔍 Dense-only: {len(search_results)} результатов для '{query}'"
            )

        return self._format_search_results(search_results)

    def _search_hybrid(
        self,
        collection_name: str,
        query: str,
        dense_vector: List[float],
        search_filter: Optional[Filter],
        top_k: int,
    ) -> list:
        """
        Hybrid search: BM25 sparse + dense, объединение через Fusion.RRF.

        Каждый prefetch выбирает top_k * PREFETCH_MULTIPLIER кандидатов,
        RRF объединяет списки по формуле 1/(k + rank).

        Если BM25 encoding упал — деградирует до прямого dense-запроса
        (без FusionQuery, чтобы не тратить лишний round-trip).
        """
        prefetch_limit = top_k * PREFETCH_MULTIPLIER

        # BM25 sparse вектор для запроса
        sparse_vectors = self._encode_sparse([query], is_query=True)

        if not sparse_vectors:
            # BM25 encoding упал: деградируем до прямого dense-запроса.
            # Использовать FusionQuery с одним Prefetch — валидно, но создаёт
            # лишний round-trip и overhead без улучшения качества.
            logger.warning(
                "⚠️  BM25 encoding вернул пустой результат — "
                "hybrid search деградирует до dense-only"
            )
            return self.qdrant_client.query_points(
                collection_name=collection_name,
                query=dense_vector,
                using=DENSE_VECTOR_NAME,
                limit=top_k,
                query_filter=search_filter,
            ).points

        results = self.qdrant_client.query_points(
            collection_name=collection_name,
            prefetch=[
                Prefetch(
                    query=dense_vector,
                    using=DENSE_VECTOR_NAME,
                    limit=prefetch_limit,
                    filter=search_filter,
                ),
                Prefetch(
                    query=sparse_vectors[0],
                    using=SPARSE_VECTOR_NAME,
                    limit=prefetch_limit,
                    filter=search_filter,
                ),
            ],
            query=FusionQuery(fusion=Fusion.RRF),
            limit=top_k,
            # Фильтр применён внутри каждого Prefetch, здесь не дублируем
        ).points

        return results

    def _format_search_results(self, hits: list) -> List[SearchResult]:
        """Форматирование результатов Qdrant в SearchResult"""
        results = []
        for hit in hits:
            subsystem_path = hit.payload.get("subsystem_path", "")
            subsystems = (
                [s.strip() for s in subsystem_path.split("/") if s.strip()]
                if subsystem_path
                else []
            )
            results.append(
                {
                    "score": hit.score,
                    "object_type": hit.payload.get("object_type") or "",
                    "object_name": hit.payload.get("object_name") or "",
                    "full_name": hit.payload.get("object_full_name") or "",
                    "synonym": hit.payload.get("synonym"),
                    "comment": hit.payload.get("comment"),
                    "subsystems": subsystems,
                    "config_name": hit.payload.get("config_name") or "",
                }
            )
        return results

    async def delete_configuration(self, team_id: str, config_id: str) -> int:
        """Удаление всех точек конфигурации из коллекции"""
        collection_name = self.get_collection_name(team_id)

        result = self.qdrant_client.delete(
            collection_name=collection_name,
            points_selector=Filter(
                must=[
                    FieldCondition(key="config_id", match=MatchValue(value=config_id))
                ]
            ),
        )

        logger.info(
            f"🗑️  Удалено точек конфигурации {config_id}: "
            f"operation_id={result.operation_id} status={result.status}"
        )
        return 0

    def _create_document_payload(
        self,
        team_id: str,
        config_id: str,
        config_name: str,
        object_type: str,
        object_name: str,
        object_full_name: str,
        entity_type: str,
        entity_name: str,
        **additional_fields,
    ) -> Dict[str, Any]:
        """Создаёт payload для документа Qdrant"""
        payload = {
            "team_id": team_id,
            "config_id": config_id,
            "config_name": config_name,
            "object_type": object_type,
            "object_name": object_name,
            "object_full_name": object_full_name,
            "entity_type": entity_type,
            "entity_name": entity_name,
        }
        payload.update(additional_fields)
        return payload

    def _build_points(
        self,
        documents: List[Dict[str, Any]],
        dense_embeddings: List[List[float]],
        is_hybrid: bool,
    ) -> List[PointStruct]:
        """
        Создаёт список PointStruct для upsert в Qdrant.

        Для hybrid-коллекций — named vector dict + sparse (BM25).
        Для legacy — single unnamed dense vector.
        """
        points = []

        if is_hybrid:
            texts = [doc["text"] for doc in documents]
            sparse_vectors = self._encode_sparse(texts, is_query=False)
            # Если BM25 не сработал (пустой список), используем dense-only
            has_sparse = len(sparse_vectors) == len(documents)

            for idx, (doc, dense) in enumerate(zip(documents, dense_embeddings)):
                vector: Any
                if has_sparse:
                    vector = {
                        DENSE_VECTOR_NAME: dense,
                        SPARSE_VECTOR_NAME: sparse_vectors[idx],
                    }
                else:
                    vector = {DENSE_VECTOR_NAME: dense}

                points.append(
                    PointStruct(
                        id=str(uuid.uuid4()),
                        vector=vector,
                        payload=doc["payload"],
                    )
                )
        else:
            for doc, dense in zip(documents, dense_embeddings):
                points.append(
                    PointStruct(
                        id=str(uuid.uuid4()),
                        vector=dense,
                        payload=doc["payload"],
                    )
                )

        return points

    async def _notify_progress(
        self,
        progress_callback: Optional[Callable[[str, int, int], Any]],
        stage: str,
        current: int,
        total: int,
    ) -> None:
        """Безопасный вызов progress_callback (sync или async)."""
        if not progress_callback:
            return
        try:
            if asyncio.iscoroutinefunction(progress_callback):
                await progress_callback(stage, current, total)
            else:
                progress_callback(stage, current, total)
        except Exception as e:
            logger.warning(f"⚠️  Ошибка вызова progress_callback: {e}")

    async def index_configuration_detailed(
        self,
        team_id: str,
        config_id: str,
        config_name: str,
        metadata_objects: List[Any],
        db_pool: Any,
        relations: Optional[List[Any]] = None,
        progress_callback: Optional[Callable[[str, int, int], Any]] = None,
    ) -> IndexingStats:
        """
        Индексация конфигурации с детальными метаданными.

        Индексирует:
        1. Основные объекты метаданных
        2. Реквизиты как отдельные документы
        3. Табличные части как отдельные документы
        4. Реквизиты табличных частей
        5. Формы, команды, макеты
        6. Ресурсы и измерения (для регистров)
        7. Значения перечислений
        8. Предопределенные элементы
        9. Связи между объектами метаданных (relations)
        """
        start_time = time.time()
        collection_name = self.get_collection_name(team_id)

        logger.info(
            f"🚀 Начало детальной индексации конфигурации {config_name} для команды {team_id}"
        )

        input_objects_by_type: Dict[str, int] = {}
        for obj in metadata_objects:
            t = obj.object_type
            input_objects_by_type[t] = input_objects_by_type.get(t, 0) + 1

        logger.info(
            f"📊 Объектов на вход: {len(metadata_objects)} "
            f"({', '.join(f'{t}: {c}' for t, c in sorted(input_objects_by_type.items()))})"
        )

        performance_stats: Dict[str, Any] = {
            "total_objects": len(metadata_objects),
            "documents_generated": 0,
            "qdrant_points": 0,
            "postgres_objects": 0,
            "postgres_details": 0,
            "processing_time_seconds": 0,
        }

        # Создаём коллекцию (если нужна — hybrid или legacy)
        await self.create_team_collection(team_id)

        # Тип коллекции определяем после создания
        is_hybrid = self._is_hybrid_collection(collection_name)
        logger.info(
            f"📦 Тип коллекции {collection_name}: "
            f"{'hybrid (BM25+dense)' if is_hybrid else 'legacy (dense-only)'}"
        )

        documents: List[Dict[str, Any]] = []
        metadata_objects_data: List[Dict[str, Any]] = []
        metadata_details: List[Dict[str, Any]] = []
        total_objects = len(metadata_objects)

        for idx, obj in enumerate(metadata_objects):
            # 1. ОСНОВНОЙ ОБЪЕКТ
            documents.append(
                {
                    "text": (
                        f"{obj.object_type} {obj.name} "
                        f"{obj.synonym or ''} {obj.comment or ''}"
                    ),
                    "payload": self._create_document_payload(
                        team_id,
                        config_id,
                        config_name,
                        obj.object_type,
                        obj.name,
                        obj.full_name,
                        "metadata_object",
                        obj.name,
                        synonym=obj.synonym or "",
                        comment=obj.comment or "",
                        subsystem_path=obj.subsystem_path or "",
                        guid=obj.guid or "",
                    ),
                }
            )
            performance_stats["documents_generated"] += 1

            try:
                obj_data = {
                    "config_id": config_id,
                    "object_type": obj.object_type,
                    "object_name": obj.name,
                    "full_name": obj.full_name,
                    "synonym": obj.synonym,
                    "comment": obj.comment,
                    "guid": obj.guid,
                    "uuid": getattr(obj, "uuid", None),
                    "subsystem_path": obj.subsystem_path,
                    "metadata": {
                        "attributes_count": len(obj.attributes),
                        "tabular_sections_count": len(obj.tabular_sections),
                        "forms_count": len(obj.forms),
                        "commands_count": len(obj.commands),
                    },
                }
                if getattr(obj, "type_composition", None):
                    obj_data["metadata"]["type_composition"] = obj.type_composition
                metadata_objects_data.append(obj_data)
            except Exception as e:
                logger.error(
                    f"   ❌ Ошибка подготовки объекта {obj.object_type}.{obj.name}: {e}",
                    exc_info=True,
                )

            # 2. РЕКВИЗИТЫ ОБЪЕКТА
            for attr in obj.attributes.values():
                documents.append(
                    {
                        "text": (
                            f"Реквизит {attr.name} {attr.synonym or ''} "
                            f"объекта {obj.name} {obj.object_type} "
                            f"тип {attr.type_description or ''}"
                        ),
                        "payload": {
                            "team_id": team_id,
                            "config_id": config_id,
                            "config_name": config_name,
                            "object_type": obj.object_type,
                            "object_name": obj.name,
                            "object_full_name": obj.full_name,
                            "entity_type": "attribute",
                            "entity_name": attr.name,
                            "attribute_name": attr.name,
                            "attribute_synonym": attr.synonym or "",
                            "attribute_type": attr.type_description or "",
                            "guid": attr.guid or "",
                        },
                    }
                )
                metadata_details.append(
                    {
                        "config_id": config_id,
                        "object_full_name": obj.full_name,
                        "entity_type": "attribute",
                        "entity_name": attr.name,
                        "parent_entity_name": None,
                        "metadata": {
                            "name": attr.name,
                            "synonym": attr.synonym,
                            "comment": attr.comment,
                            "type_description": attr.type_description,
                            "usage": attr.usage,
                            "indexing": attr.indexing,
                            "full_text_search": attr.full_text_search,
                            "check_filling": attr.check_filling,
                        },
                        "guid": attr.guid,
                    }
                )

            # 3. ТАБЛИЧНЫЕ ЧАСТИ
            for ts in obj.tabular_sections.values():
                documents.append(
                    {
                        "text": (
                            f"Табличная часть {ts.name} {ts.synonym or ''} "
                            f"объекта {obj.name}"
                        ),
                        "payload": {
                            "team_id": team_id,
                            "config_id": config_id,
                            "config_name": config_name,
                            "object_type": obj.object_type,
                            "object_name": obj.name,
                            "object_full_name": obj.full_name,
                            "entity_type": "tabular_section",
                            "entity_name": ts.name,
                            "tabular_section_name": ts.name,
                            "tabular_section_synonym": ts.synonym or "",
                            "guid": ts.guid or "",
                        },
                    }
                )
                metadata_details.append(
                    {
                        "config_id": config_id,
                        "object_full_name": obj.full_name,
                        "entity_type": "tabular_section",
                        "entity_name": ts.name,
                        "parent_entity_name": None,
                        "metadata": {
                            "name": ts.name,
                            "synonym": ts.synonym,
                            "comment": ts.comment,
                            "usage": ts.usage,
                            "attributes_count": len(ts.attributes),
                        },
                        "guid": ts.guid,
                    }
                )

                # 3.1 РЕКВИЗИТЫ ТАБЛИЧНОЙ ЧАСТИ
                for ts_attr in ts.attributes.values():
                    documents.append(
                        {
                            "text": (
                                f"Реквизит {ts_attr.name} табличной части {ts.name} "
                                f"объекта {obj.name} тип {ts_attr.type_description or ''}"
                            ),
                            "payload": {
                                "team_id": team_id,
                                "config_id": config_id,
                                "config_name": config_name,
                                "object_type": obj.object_type,
                                "object_full_name": obj.full_name,
                                "entity_type": "tabular_section_attribute",
                                "entity_name": ts_attr.name,
                                "parent_entity_name": ts.name,
                                "tabular_section_name": ts.name,
                                "attribute_name": ts_attr.name,
                                "attribute_type": ts_attr.type_description or "",
                                "guid": ts_attr.guid or "",
                            },
                        }
                    )
                    metadata_details.append(
                        {
                            "config_id": config_id,
                            "object_full_name": obj.full_name,
                            "entity_type": "tabular_section_attribute",
                            "entity_name": ts_attr.name,
                            "parent_entity_name": ts.name,
                            "metadata": {
                                "name": ts_attr.name,
                                "synonym": ts_attr.synonym,
                                "comment": ts_attr.comment,
                                "type_description": ts_attr.type_description,
                                "usage": ts_attr.usage,
                            },
                            "guid": ts_attr.guid,
                        }
                    )

            # 4. ФОРМЫ
            for form in obj.forms.values():
                documents.append(
                    {
                        "text": (
                            f"Форма {form.name} {form.synonym or ''} объекта {obj.name}"
                        ),
                        "payload": {
                            "team_id": team_id,
                            "config_id": config_id,
                            "config_name": config_name,
                            "object_full_name": obj.full_name,
                            "entity_type": "form",
                            "entity_name": form.name,
                            "guid": form.guid or "",
                        },
                    }
                )
                metadata_details.append(
                    {
                        "config_id": config_id,
                        "object_full_name": obj.full_name,
                        "entity_type": "form",
                        "entity_name": form.name,
                        "parent_entity_name": None,
                        "metadata": {
                            "name": form.name,
                            "synonym": form.synonym,
                            "comment": form.comment,
                            "form_type": form.form_type,
                        },
                        "guid": form.guid,
                    }
                )

            # 5. КОМАНДЫ
            for cmd in obj.commands.values():
                documents.append(
                    {
                        "text": (
                            f"Команда {cmd.name} {cmd.synonym or ''} объекта {obj.name}"
                        ),
                        "payload": {
                            "team_id": team_id,
                            "config_id": config_id,
                            "config_name": config_name,
                            "object_full_name": obj.full_name,
                            "entity_type": "command",
                            "entity_name": cmd.name,
                            "guid": cmd.guid or "",
                        },
                    }
                )
                metadata_details.append(
                    {
                        "config_id": config_id,
                        "object_full_name": obj.full_name,
                        "entity_type": "command",
                        "entity_name": cmd.name,
                        "parent_entity_name": None,
                        "metadata": {
                            "name": cmd.name,
                            "synonym": cmd.synonym,
                            "comment": cmd.comment,
                            "command_group": getattr(cmd, "command_group", None),
                        },
                        "guid": cmd.guid,
                    }
                )

            # 6. МАКЕТЫ
            for layout in obj.layouts.values():
                metadata_details.append(
                    {
                        "config_id": config_id,
                        "object_full_name": obj.full_name,
                        "entity_type": "layout",
                        "entity_name": layout.name,
                        "parent_entity_name": None,
                        "metadata": {
                            "name": layout.name,
                            "synonym": layout.synonym,
                            "layout_type": getattr(layout, "layout_type", None),
                        },
                        "guid": layout.guid,
                    }
                )

            # 7. РЕСУРСЫ и ИЗМЕРЕНИЯ (для регистров)
            if obj.object_type in [
                "РегистрНакопления", "РегистрСведений", "РегистрБухгалтерии",
                "РегистрРасчета", "РегистрыНакопления", "РегистрыСведений",
                "РегистрыБухгалтерии", "РегистрыРасчета",
            ]:
                logger.info(
                    f"   🔬 Регистр {obj.full_name}: resources={len(obj.resources)}, "
                    f"dimensions={len(obj.dimensions)}"
                )
                for resource in obj.resources.values():
                    documents.append(
                        {
                            "text": (
                                f"Ресурс {resource.name} {resource.synonym or ''} "
                                f"регистра {obj.name} {obj.object_type} "
                                f"тип {resource.type_description or ''}"
                            ),
                            "payload": {
                                "team_id": team_id,
                                "config_id": config_id,
                                "config_name": config_name,
                                "object_type": obj.object_type,
                                "object_name": obj.name,
                                "object_full_name": obj.full_name,
                                "entity_type": "resource",
                                "entity_name": resource.name,
                                "attribute_name": resource.name,
                                "attribute_synonym": resource.synonym or "",
                                "attribute_type": resource.type_description or "",
                                "guid": resource.guid or "",
                            },
                        }
                    )
                    metadata_details.append(
                        {
                            "config_id": config_id,
                            "object_full_name": obj.full_name,
                            "entity_type": "resource",
                            "entity_name": resource.name,
                            "parent_entity_name": None,
                            "metadata": {
                                "name": resource.name,
                                "synonym": resource.synonym,
                                "type_description": resource.type_description,
                                "balance": getattr(resource, "balance", None),
                            },
                            "guid": resource.guid,
                        }
                    )

                for dimension in obj.dimensions.values():
                    documents.append(
                        {
                            "text": (
                                f"Измерение {dimension.name} {dimension.synonym or ''} "
                                f"регистра {obj.name} {obj.object_type} "
                                f"тип {dimension.type_description or ''}"
                            ),
                            "payload": {
                                "team_id": team_id,
                                "config_id": config_id,
                                "config_name": config_name,
                                "object_type": obj.object_type,
                                "object_name": obj.name,
                                "object_full_name": obj.full_name,
                                "entity_type": "dimension",
                                "entity_name": dimension.name,
                                "attribute_name": dimension.name,
                                "attribute_synonym": dimension.synonym or "",
                                "attribute_type": dimension.type_description or "",
                                "guid": dimension.guid or "",
                            },
                        }
                    )
                    metadata_details.append(
                        {
                            "config_id": config_id,
                            "object_full_name": obj.full_name,
                            "entity_type": "dimension",
                            "entity_name": dimension.name,
                            "parent_entity_name": None,
                            "metadata": {
                                "name": dimension.name,
                                "synonym": dimension.synonym,
                                "type_description": dimension.type_description,
                                "master": getattr(dimension, "master", None),
                            },
                            "guid": dimension.guid,
                        }
                    )

            # 8. ЗНАЧЕНИЯ ПЕРЕЧИСЛЕНИЙ
            if (
                obj.object_type in ("Перечисление", "Перечисления")
                and hasattr(obj, "enum_values")
                and obj.enum_values
            ):
                for enum_value in obj.enum_values:
                    if isinstance(enum_value, dict):
                        documents.append(
                            {
                                "text": (
                                    f"Значение перечисления {enum_value.get('name', '')} "
                                    f"{enum_value.get('synonym', '')} "
                                    f"перечисления {obj.name}"
                                ),
                                "payload": {
                                    "team_id": team_id,
                                    "config_id": config_id,
                                    "config_name": config_name,
                                    "object_type": obj.object_type,
                                    "object_name": obj.name,
                                    "object_full_name": obj.full_name,
                                    "entity_type": "enum_value",
                                    "entity_name": enum_value.get("name", ""),
                                    "attribute_name": enum_value.get("name", ""),
                                    "attribute_synonym": enum_value.get("synonym", ""),
                                    "guid": enum_value.get("uuid", ""),
                                },
                            }
                        )
                        metadata_details.append(
                            {
                                "config_id": config_id,
                                "object_full_name": obj.full_name,
                                "entity_type": "enum_value",
                                "entity_name": enum_value.get("name", ""),
                                "parent_entity_name": None,
                                "metadata": {
                                    "name": enum_value.get("name", ""),
                                    "synonym": enum_value.get("synonym", ""),
                                    "comment": enum_value.get("comment", ""),
                                    "uuid": enum_value.get("uuid", ""),
                                },
                                "guid": None,
                            }
                        )

            # 9. ПРЕДОПРЕДЕЛЕННЫЕ ЭЛЕМЕНТЫ
            if (
                obj.object_type in [
                    "Справочник", "ПланСчетов", "ПланВидовХарактеристик",
                    "Справочники", "ПланыСчетов", "ПланыВидовХарактеристик",
                ]
                and hasattr(obj, "predefined_items")
                and obj.predefined_items
            ):
                for predefined in obj.predefined_items:
                    if isinstance(predefined, dict):
                        documents.append(
                            {
                                "text": (
                                    f"Предопределённый элемент {predefined.get('name', '')} "
                                    f"{predefined.get('description', '')} объекта {obj.name}"
                                ),
                                "payload": {
                                    "team_id": team_id,
                                    "config_id": config_id,
                                    "config_name": config_name,
                                    "object_type": obj.object_type,
                                    "object_name": obj.name,
                                    "object_full_name": obj.full_name,
                                    "entity_type": "predefined_item",
                                    "entity_name": predefined.get("name", ""),
                                    "attribute_name": predefined.get("name", ""),
                                    "attribute_synonym": predefined.get("description", ""),
                                    "guid": "",
                                },
                            }
                        )
                        metadata_details.append(
                            {
                                "config_id": config_id,
                                "object_full_name": obj.full_name,
                                "entity_type": "predefined_item",
                                "entity_name": predefined.get("name", ""),
                                "parent_entity_name": None,
                                "metadata": {
                                    "name": predefined.get("name", ""),
                                    "description": predefined.get("description", ""),
                                    "code": predefined.get("code", ""),
                                    "parent": predefined.get("parent", ""),
                                    "properties": predefined.get("properties", {}),
                                },
                                "guid": None,
                            }
                        )

            await self._notify_progress(
                progress_callback, "Подготовка документов", idx + 1, total_objects
            )

        # Генерация dense эмбедингов
        logger.info(f"🔄 Генерация dense эмбедингов для {len(documents)} документов...")
        texts = [doc["text"] for doc in documents]

        total_embedding_tokens = sum(int(len(t.split()) * 0.75) for t in texts)
        logger.info(f"📊 Использовано токенов эмбеддинга: {total_embedding_tokens:,}")

        embeddings = await self.generate_embeddings(texts, input_type="document")

        # Создание PointStruct (с sparse если hybrid-коллекция)
        logger.info(
            f"⚡ Создание точек Qdrant "
            f"({'hybrid BM25+dense' if is_hybrid else 'dense-only'})..."
        )
        points = self._build_points(documents, embeddings, is_hybrid=is_hybrid)

        # Загрузка в Qdrant батчами
        logger.info(f"📥 Загрузка {len(points)} точек в Qdrant...")
        batch_size = 100
        for i in range(0, len(points), batch_size):
            batch = points[i : i + batch_size]
            self.qdrant_client.upsert(collection_name=collection_name, points=batch)
            await self._notify_progress(
                progress_callback, "Индексация в Qdrant", i + len(batch), len(points)
            )

        # Сохранение в PostgreSQL
        logger.info(
            f"💾 Сохранение {len(metadata_objects_data)} объектов и "
            f"{len(metadata_details)} деталей в PostgreSQL..."
        )

        objects_by_type: Dict[str, int] = {}
        details_by_type: Dict[str, int] = {}
        for obj in metadata_objects_data:
            t = obj.get("object_type", "Unknown")
            objects_by_type[t] = objects_by_type.get(t, 0) + 1
        for detail in metadata_details:
            t = detail.get("entity_type", "Unknown")
            details_by_type[t] = details_by_type.get(t, 0) + 1

        logger.info(
            f"📊 Подготовлено: объектов {len(metadata_objects_data)} "
            f"({', '.join(f'{t}: {c}' for t, c in sorted(objects_by_type.items()))})"
        )
        logger.info(
            f"📊 Подготовлено: деталей {len(metadata_details)} "
            f"({', '.join(f'{t}: {c}' for t, c in sorted(details_by_type.items()))})"
        )

        try:
            async with db_pool.acquire() as conn:
                async with conn.transaction():
                    object_id_mapping: Dict[str, str] = {}

                    if metadata_objects_data:
                        logger.info(
                            f"📥 Вставка {len(metadata_objects_data)} объектов метаданных..."
                        )
                        object_values = []
                        for obj_data in metadata_objects_data:
                            object_values.append(
                                (
                                    str(uuid.uuid4()),
                                    config_id,
                                    obj_data["object_type"],
                                    obj_data["object_name"],
                                    obj_data["full_name"],
                                    obj_data["synonym"],
                                    obj_data["comment"],
                                    obj_data["guid"],
                                    obj_data["uuid"],
                                    obj_data["subsystem_path"],
                                    json.dumps(obj_data["metadata"]),
                                )
                            )

                        try:
                            await conn.executemany(
                                """
                                INSERT INTO metadata_objects (
                                    id, config_id, object_type, object_name, full_name,
                                    synonym, comment, guid, uuid, subsystem_path, metadata
                                )
                                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                            """,
                                object_values,
                            )
                            logger.info(
                                f"   ✓ Вставлено {len(object_values)} объектов метаданных"
                            )
                        except Exception as e:
                            logger.error(
                                f"   ❌ ОШИБКА при вставке объектов метаданных: {e}",
                                exc_info=True,
                            )
                            logger.error(f"   ❌ Примеры объектов (первые 5):")
                            for obj_data in metadata_objects_data[:5]:
                                logger.error(
                                    f"      - {obj_data['object_type']}.{obj_data['object_name']}"
                                )
                            if len(metadata_objects_data) > 5:
                                logger.error(
                                    f"      ... и еще {len(metadata_objects_data) - 5} объектов"
                                )
                            raise

                        inserted_check = await conn.fetchval(
                            "SELECT COUNT(*) FROM metadata_objects WHERE config_id = $1 AND id = ANY($2::text[])",
                            config_id,
                            [v[0] for v in object_values],
                        )
                        if inserted_check != len(object_values):
                            logger.error(
                                f"   ❌ РАСХОЖДЕНИЕ объектов: "
                                f"ожидалось {len(object_values)}, вставлено {inserted_check}"
                            )

                        for obj_data in metadata_objects_data:
                            result = await conn.fetchrow(
                                """
                                SELECT id FROM metadata_objects
                                WHERE config_id = $1 AND full_name = $2
                                LIMIT 1
                            """,
                                config_id,
                                obj_data["full_name"],
                            )
                            if result:
                                object_id_mapping[obj_data["full_name"]] = result["id"]
                        logger.info(
                            f"   ✓ Создан маппинг для {len(object_id_mapping)} объектов"
                        )

                    if metadata_details:
                        logger.info(
                            f"📥 Вставка {len(metadata_details)} деталей метаданных..."
                        )
                        batch_size_pg = 500
                        total_batches = (
                            len(metadata_details) + batch_size_pg - 1
                        ) // batch_size_pg
                        inserted_details_count = 0
                        failed_batches = 0

                        for batch_idx, i in enumerate(
                            range(0, len(metadata_details), batch_size_pg)
                        ):
                            batch = metadata_details[i : i + batch_size_pg]

                            if total_batches > 10:
                                await self._notify_progress(
                                    progress_callback,
                                    f"Вставка деталей в PostgreSQL (батч {batch_idx + 1}/{total_batches})",
                                    i + len(batch),
                                    len(metadata_details),
                                )

                            values = []
                            for detail in batch:
                                metadata_object_id = object_id_mapping.get(
                                    detail["object_full_name"]
                                )
                                values.append(
                                    (
                                        str(uuid.uuid4()),
                                        config_id,
                                        metadata_object_id,
                                        detail["object_full_name"],
                                        detail["entity_type"],
                                        detail["entity_name"],
                                        detail.get("parent_entity_name"),
                                        json.dumps(detail["metadata"]),
                                        detail.get("guid"),
                                    )
                                )

                            try:
                                await conn.executemany(
                                    """
                                    INSERT INTO metadata_details (
                                        id, config_id, metadata_object_id, object_full_name,
                                        entity_type, entity_name, parent_entity_name, metadata, guid
                                    )
                                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                                """,
                                    values,
                                )
                                inserted_details_count += len(values)
                            except Exception as e:
                                logger.error(
                                    f"❌ Ошибка вставки батча деталей "
                                    f"{batch_idx + 1}/{total_batches}: {e}",
                                    exc_info=True,
                                )
                                logger.error(f"   Примеры деталей (первые 3):")
                                for detail in batch[:3]:
                                    logger.error(
                                        f"      - {detail['object_full_name']}."
                                        f"{detail['entity_name']} "
                                        f"(type: {detail['entity_type']})"
                                    )
                                failed_batches += 1
                                continue

                        logger.info(
                            f"   ✓ Вставлено {inserted_details_count} деталей метаданных"
                        )
                        if failed_batches > 0:
                            logger.warning(
                                f"   ⚠️  Пропущено {failed_batches} батчей из-за ошибок"
                            )

                        details_count_by_type = await conn.fetch(
                            """
                            SELECT entity_type, COUNT(*) as count
                            FROM metadata_details
                            WHERE config_id = $1
                            GROUP BY entity_type
                            ORDER BY entity_type
                        """,
                            config_id,
                        )
                        details_summary = ", ".join(
                            f"{row['entity_type']}: {row['count']}"
                            for row in details_count_by_type
                        )
                        logger.info(f"   📊 Детали в БД: {details_summary}")

                        # СВЯЗИ МЕЖДУ ОБЪЕКТАМИ
                        if relations and len(relations) > 0:
                            logger.info(
                                f"3️⃣  Сохранение связей метаданных: {len(relations)}"
                            )

                            def normalize_relation(rel) -> Optional[dict]:
                                if hasattr(rel, "model_dump"):
                                    return rel.model_dump()
                                elif isinstance(rel, dict):
                                    return rel
                                else:
                                    logger.warning(
                                        f"Unsupported relation type: {type(rel)}, skipping"
                                    )
                                    return None

                            relations_by_object: Dict[str, Dict[str, list]] = {}
                            seen_relations: set = set()

                            for rel in relations:
                                rel_dict = normalize_relation(rel)
                                if not rel_dict:
                                    continue

                                source = rel_dict.get("source_object", "")
                                target = rel_dict.get("target_object", "")
                                rel_type = rel_dict.get("relation_type", "")
                                description = rel_dict.get("description") or ""

                                if not source or not target or not rel_type:
                                    continue

                                relation_key = f"{source}->{target}:{rel_type}"
                                if relation_key in seen_relations:
                                    continue
                                seen_relations.add(relation_key)

                                if source not in relations_by_object:
                                    relations_by_object[source] = {"incoming": [], "outgoing": []}
                                if target not in relations_by_object:
                                    relations_by_object[target] = {"incoming": [], "outgoing": []}

                                relations_by_object[source]["outgoing"].append(
                                    {"target": target, "type": rel_type, "description": description}
                                )
                                relations_by_object[target]["incoming"].append(
                                    {"source": source, "type": rel_type, "description": description}
                                )

                            relations_saved = 0
                            for obj_full_name, obj_relations in relations_by_object.items():
                                try:
                                    await conn.execute(
                                        """
                                        INSERT INTO metadata_relations
                                            (id, team_id, config_id, object_full_name, relations, updated_at)
                                        VALUES ($1, $2, $3, $4, $5, NOW())
                                        ON CONFLICT (team_id, config_id, object_full_name)
                                        DO UPDATE SET relations = $5, updated_at = NOW()
                                        """,
                                        str(uuid.uuid4()),
                                        team_id,
                                        config_id,
                                        obj_full_name,
                                        json.dumps(obj_relations),
                                    )
                                    relations_saved += 1
                                except Exception as e:
                                    logger.error(
                                        f"   ❌ Ошибка сохранения связей для {obj_full_name}: {e}"
                                    )

                            logger.info(
                                f"   ✓ Сохранено связей для {relations_saved} объектов"
                            )
                            performance_stats["postgres_relations"] = relations_saved
                        else:
                            logger.info("3️⃣  Связи метаданных отсутствуют (пропуск)")

        except Exception as e:
            logger.error(
                f"❌ Критическая ошибка при сохранении в PostgreSQL: {e}", exc_info=True
            )
            logger.error(
                f"⚠️  ВАЖНО: Данные проиндексированы в Qdrant ({len(points)} точек), "
                f"но НЕ сохранены в PostgreSQL!"
            )
            performance_stats["postgres_error"] = str(e)
            performance_stats["partial_data"] = True
            performance_stats["qdrant_indexed"] = len(points)
            performance_stats["postgres_failed"] = True
            raise HybridIndexerError(f"Database error during indexing: {e}") from e

        performance_stats["qdrant_points"] = len(points)
        performance_stats["postgres_objects"] = len(metadata_objects_data)
        performance_stats["postgres_details"] = len(metadata_details)
        performance_stats["processing_time_seconds"] = round(time.time() - start_time, 2)

        logger.info(f"📊 Метрики производительности индексации {config_name}:")
        logger.info(
            f"   ⏱️  Время обработки: {performance_stats['processing_time_seconds']}с"
        )
        logger.info(f"   📁 Объектов метаданных: {performance_stats['total_objects']}")
        logger.info(
            f"   📄 Документов сгенерировано: {performance_stats['documents_generated']}"
        )
        logger.info(
            f"   🎯 Точек в Qdrant ({'hybrid' if is_hybrid else 'dense'}): "
            f"{performance_stats['qdrant_points']}"
        )
        logger.info(
            f"   💾 Объектов в PostgreSQL: {performance_stats['postgres_objects']}"
        )
        logger.info(
            f"   🔍 Деталей в PostgreSQL: {performance_stats['postgres_details']}"
        )

        if performance_stats["processing_time_seconds"] > 0:
            docs_per_sec = (
                performance_stats["documents_generated"]
                / performance_stats["processing_time_seconds"]
            )
            logger.info(f"   ⚡ Производительность: {docs_per_sec:.1f} документов/сек")

        logger.info(
            f"✅ Детальная индексация завершена: {len(points)} документов в Qdrant "
            f"({'hybrid' if is_hybrid else 'dense-only'}), "
            f"{len(metadata_objects_data)} объектов и {len(metadata_details)} деталей в PostgreSQL"
        )

        return IndexingStats(
            indexed_count=len(points),
            collection_name=collection_name,
            config_id=config_id,
            config_name=config_name,
            embedding_tokens=total_embedding_tokens,
        )

    async def close(self):
        """Закрытие HTTP клиента"""
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
        logger.info("👋 HybridIndexer closed")
