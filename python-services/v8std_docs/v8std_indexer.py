"""Индексатор стандартов разработки v8std.ru в Qdrant."""

import json
import logging
import uuid
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Sequence
from urllib.request import Request, urlopen

import httpx
from qdrant_client import QdrantClient
from common.embedding import CollectionGuard, EmbeddingInfo
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchAny,
    MatchValue,
    PointStruct,
    VectorParams,
)

try:
    from indexers.chonkie_utils import ChonkieChunkingService
    CHONKIE_AVAILABLE = True
except ImportError:
    CHONKIE_AVAILABLE = False

logger = logging.getLogger(__name__)


DEFAULT_PAGES_URL = "https://v8std.ru/ai/pages.jsonl"


class V8StdDocumentationIndexer:
    """Индексатор страниц стандартов v8std.ru в коллекцию Qdrant."""

    V8STD_COLLECTION = "v8std_docs"

    def __init__(
        self,
        qdrant_url: str,
        embedding_service_url: str,
        embedding_info: EmbeddingInfo,
        use_sentence_chunking: bool = True,
    ):
        self.qdrant_client = QdrantClient(url=qdrant_url)
        self.embedding_service_url = embedding_service_url.rstrip("/")
        self.embedding_info = embedding_info
        self.embedding_dimension = embedding_info.dimension
        self.guard = CollectionGuard(self.qdrant_client, embedding_info)
        self.http_client: Optional[httpx.AsyncClient] = None

        self.use_sentence_chunking = use_sentence_chunking and CHONKIE_AVAILABLE
        self.chonkie_service = None
        if self.use_sentence_chunking:
            self.chonkie_service = ChonkieChunkingService(
                embedding_service_url=embedding_service_url,
            )
            logger.info("✅ v8std: sentence chunking enabled (Chonkie)")
        elif use_sentence_chunking and not CHONKIE_AVAILABLE:
            logger.warning("⚠️ v8std: Chonkie unavailable, using whole-page passages")

        logger.info(
            f"✅ V8StdDocumentationIndexer initialized: Qdrant={qdrant_url}, "
            f"Embeddings={embedding_service_url}, SentenceChunking={self.use_sentence_chunking}"
        )

    async def _ensure_http_client(self):
        if self.http_client is None:
            self.http_client = httpx.AsyncClient(timeout=600.0)

    async def ensure_v8std_collection(self) -> bool:
        """Создаёт коллекцию v8std_docs если ещё нет."""
        try:
            # Коллекция от другой модели непригодна: страницы загружаются целиком заново
            self.guard.drop_if_mismatched(self.V8STD_COLLECTION)
            collections = self.qdrant_client.get_collections().collections
            exists = any(c.name == self.V8STD_COLLECTION for c in collections)

            if not exists:
                self.qdrant_client.create_collection(
                    collection_name=self.V8STD_COLLECTION,
                    vectors_config=VectorParams(
                        size=self.embedding_dimension,
                        distance=Distance.COSINE,
                    ),
                    metadata=self.embedding_info.to_metadata(),
                )
                self.guard.invalidate(self.V8STD_COLLECTION)
                logger.info(f"✅ Создана коллекция {self.V8STD_COLLECTION}")

            for field_name, field_schema in [
                ("page_id", "keyword"),
                ("page_type", "keyword"),
            ]:
                try:
                    self.qdrant_client.create_payload_index(
                        self.V8STD_COLLECTION,
                        field_name=field_name,
                        field_schema=field_schema,
                    )
                except Exception as e:
                    logger.debug(f"Индекс {field_name} уже существует: {e}")

            return True
        except Exception as e:
            logger.error(f"❌ Ошибка создания коллекции {self.V8STD_COLLECTION}: {e}")
            raise

    async def generate_embeddings(
        self,
        texts: List[str],
        input_type: str = "document",
    ) -> List[List[float]]:
        """Получает эмбеддинги от embedding_service."""
        await self._ensure_http_client()

        batch_size = 10
        all_embeddings: List[List[float]] = []

        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
            try:
                response = await self.http_client.post(
                    f"{self.embedding_service_url}/v1/embeddings",
                    json={"input": batch, "input_type": input_type},
                )
                response.raise_for_status()
                data = response.json()
                embeddings = [item["embedding"] for item in data["data"]]
                all_embeddings.extend(embeddings)
                logger.info(
                    f"✅ v8std: embeddings batch {i // batch_size + 1}/"
                    f"{(len(texts) + batch_size - 1) // batch_size}"
                )
            except Exception as e:
                logger.error(f"❌ v8std embeddings batch failed: {e}")
                raise
        return all_embeddings

    @staticmethod
    def _download_jsonl(url: str, dest: Path) -> None:
        """Скачивает JSONL-файл на диск (используется в reindex CLI)."""
        logger.info(f"⬇️  v8std: downloading {url} → {dest}")
        request = Request(url, headers={"User-Agent": "OneMCP-v8std-indexer/1.0"})
        with urlopen(request, timeout=120) as response, open(dest, "wb") as f:
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                f.write(chunk)
        logger.info(f"✅ v8std: downloaded {dest.stat().st_size} bytes")

    @staticmethod
    def _build_page_text(page: Dict) -> str:
        """Конкатенирует поля страницы в один текст для эмбеддинга."""
        title = page.get("title") or ""
        description = page.get("description") or ""
        body = page.get("body_markdown") or ""
        aliases = ", ".join(page.get("aliases") or [])

        parts: List[str] = []
        if title:
            parts.append(f"Заголовок: {title}")
        if description:
            parts.append(f"Описание: {description}")
        if aliases:
            parts.append(f"Псевдонимы: {aliases}")
        if body:
            parts.append(body)
        return "\n\n".join(parts)

    async def _prepare_chunks(self, full_text: str) -> List[str]:
        """Возвращает список текстовых чанков (Chonkie если доступен)."""
        if not self.use_sentence_chunking or len(full_text) < 1500:
            return [full_text[:self.embedding_info.max_text_chars]] if full_text else []

        try:
            chunks = await self.chonkie_service.chunk_sentences(
                text=full_text,
                chunk_size=512,
                chunk_overlap=50,
            )
            return [c["text"] for c in chunks if c.get("text")]
        except Exception as e:
            logger.warning(f"⚠️ v8std chunking failed, fallback to whole text: {e}")
            return [full_text[:self.embedding_info.max_text_chars]]

    @staticmethod
    def _collect_diagnostics(page: Dict) -> List[str]:
        """Извлекает диагностические коды из related[].id.

        В JSONL v8std diagnostic-ID имеет формат `<scope>:<name>` (acc:1245,
        bslls:UsingModalWindows, v8cs:*). Двоеточие — надёжный маркер,
        обычные страницы-стандарты имеют id вида `std437`.
        """
        result: List[str] = []
        for related in page.get("related") or []:
            rid = (related.get("id") or "").strip()
            if rid and (":" in rid):
                result.append(rid)
        return result

    async def index_pages_jsonl(
        self,
        jsonl_path: Path,
        batch_size: int = 32,
        recreate: bool = True,
        progress: Optional[Callable[[int, int], Awaitable[None]]] = None,
        on_recreate: Optional[Callable[[], None]] = None,
    ) -> Dict:
        """Индексирует JSONL-файл со страницами v8std в Qdrant.

        Args:
            jsonl_path: Путь к pages.jsonl (скачивается отдельно через CLI).
            batch_size: Размер батча для эмбеддингов и upsert.
            recreate: Если True — удалить и пересоздать коллекцию перед индексацией
                (после того, как файл прочитан и в нём нашлись страницы).
            progress: async (проиндексировано, всего чанков) — вызывается после каждого батча.
            on_recreate: вызывается сразу после удаления прежней коллекции (дальше при сбое остаются
                частичные данные, которые должен убрать вызывающий).
        """
        logger.info(f"🚀 v8std: индексация {jsonl_path}")

        with open(jsonl_path, "r", encoding="utf-8") as f:
            pages = [json.loads(line) for line in f if line.strip()]
        logger.info(f"📚 v8std: загружено {len(pages)} страниц")
        if not pages:
            raise ValueError("В файле нет страниц v8std")

        if recreate:
            try:
                self.qdrant_client.delete_collection(self.V8STD_COLLECTION)
                self.guard.invalidate(self.V8STD_COLLECTION)
                logger.info(f"🗑️  Коллекция {self.V8STD_COLLECTION} удалена")
            except Exception as e:
                logger.debug(f"Удаление коллекции пропущено: {e}")
            if on_recreate:
                on_recreate()
        await self.ensure_v8std_collection()

        # Собираем все чанки (page, chunk_text, section_index)
        chunk_entries: List[Dict] = []
        for page in pages:
            full_text = self._build_page_text(page)
            if not full_text:
                continue
            chunks = await self._prepare_chunks(full_text)
            for idx, chunk_text in enumerate(chunks):
                chunk_entries.append(
                    {
                        "page": page,
                        "text": chunk_text,
                        "chunk_index": idx,
                    }
                )
        logger.info(f"📚 v8std: подготовлено {len(chunk_entries)} чанков")

        indexed = 0
        for i in range(0, len(chunk_entries), batch_size):
            batch = chunk_entries[i : i + batch_size]
            texts = [b["text"] for b in batch]
            embeddings = await self.generate_embeddings(texts, input_type="document")

            points: List[PointStruct] = []
            for entry, embedding in zip(batch, embeddings):
                page = entry["page"]
                payload = {
                    "page_id": page.get("id") or "",
                    "title": page.get("title") or "",
                    "url": page.get("url") or "",
                    "page_type": page.get("type") or "standard",
                    "description": page.get("description") or "",
                    "aliases": list(page.get("aliases") or []),
                    "diagnostics": self._collect_diagnostics(page),
                    "source_urls": list(page.get("source_urls") or []),
                    "chunk_index": entry["chunk_index"],
                    "content_chunk": entry["text"][:4000],
                }
                points.append(
                    PointStruct(
                        id=str(uuid.uuid4()),
                        vector=embedding,
                        payload=payload,
                    )
                )

            self.qdrant_client.upsert(
                collection_name=self.V8STD_COLLECTION,
                points=points,
            )
            indexed += len(points)
            logger.info(f"✅ v8std: проиндексировано {indexed}/{len(chunk_entries)} чанков")
            if progress:
                await progress(indexed, len(chunk_entries))

        result = {
            "indexed": indexed,
            "pages": len(pages),
            "chunks": len(chunk_entries),
            "collection": self.V8STD_COLLECTION,
        }
        logger.info(f"✅ v8std: готово {result}")
        return result

    async def search(
        self,
        query: str,
        top_k: int = 8,
        page_types: Optional[Sequence[str]] = None,
    ) -> List[Dict]:
        """Семантический поиск по коллекции v8std_docs."""
        if not query or not query.strip():
            return []

        await self._ensure_http_client()

        # Векторы другой модели несравнимы с запросом
        self.guard.check(self.V8STD_COLLECTION)

        embeddings = await self.generate_embeddings([query.strip()[:1000]], input_type="query")
        query_vector = embeddings[0]

        must_conditions = []
        if page_types:
            must_conditions.append(
                FieldCondition(key="page_type", match=MatchAny(any=list(page_types)))
            )
        filter_obj = Filter(must=must_conditions) if must_conditions else None

        # Запрашиваем больше — потом дедуплицируем по page_id.
        raw_limit = max(top_k * 4, 16)
        search_results = self.qdrant_client.query_points(
            collection_name=self.V8STD_COLLECTION,
            query=query_vector,
            query_filter=filter_obj,
            limit=raw_limit,
        ).points

        # Дедупликация по page_id — оставляем лучший чанк каждой страницы.
        seen: Dict[str, Dict] = {}
        for point in search_results:
            payload = dict(point.payload or {})
            page_id = payload.get("page_id") or ""
            if not page_id:
                continue
            if page_id in seen:
                continue
            seen[page_id] = {**payload, "score": point.score}
            if len(seen) >= top_k:
                break
        return list(seen.values())

    async def lookup_by_diagnostic_codes(
        self,
        codes: Sequence[str],
        limit_per_code: int = 3,
    ) -> List[Dict]:
        """Точный поиск по коду диагностики (acc:*, bslls:*) в payload.diagnostics."""
        if not codes:
            return []

        unique_codes = list({c.strip() for c in codes if c and c.strip()})
        if not unique_codes:
            return []

        results: List[Dict] = []
        seen_pages: set = set()
        for code in unique_codes:
            try:
                scroll_result, _ = self.qdrant_client.scroll(
                    collection_name=self.V8STD_COLLECTION,
                    scroll_filter=Filter(
                        must=[FieldCondition(key="diagnostics", match=MatchValue(value=code))]
                    ),
                    limit=limit_per_code,
                    with_payload=True,
                    with_vectors=False,
                )
            except Exception as e:
                logger.debug(f"v8std diagnostic lookup failed for {code}: {e}")
                continue

            for point in scroll_result:
                payload = dict(point.payload or {})
                page_id = payload.get("page_id") or ""
                if not page_id or page_id in seen_pages:
                    continue
                seen_pages.add(page_id)
                results.append({**payload, "matched_code": code})

        return results

    async def close(self):
        if self.http_client:
            await self.http_client.aclose()
            logger.info("✅ v8std HTTP client closed")
        if self.chonkie_service:
            await self.chonkie_service.close()
            logger.info("✅ v8std Chonkie service closed")
