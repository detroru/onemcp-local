"""Утилиты для работы с библиотекой Chonkie"""

import logging
from typing import List, Dict, Tuple
import httpx
from chonkie import SentenceChunker, CodeChunker

logger = logging.getLogger(__name__)


def _make_chunker(cls, key: Tuple, **kwargs):
    """Возвращает чанкер из кэша или создаёт новый."""
    if key not in _chunker_cache:
        _chunker_cache[key] = cls(tokenizer="character", **kwargs)
    return _chunker_cache[key]

_chunker_cache: Dict[Tuple, object] = {}


class ChonkieChunkingService:
    """Сервис чанкинга документации и кода через Chonkie."""

    def __init__(self, embedding_service_url: str):
        self._http_client: httpx.AsyncClient | None = None
        self._embedding_service_url = embedding_service_url.rstrip("/")
        logger.info("✅ ChonkieChunkingService initialized")

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=600.0)
        return self._http_client

    async def chunk_sentences(
        self,
        text: str,
        chunk_size: int = 512,
        chunk_overlap: int = 50,
    ) -> List[Dict]:
        if not text or not text.strip():
            return []
        chunker = _make_chunker(
            SentenceChunker,
            (SentenceChunker, chunk_size, chunk_overlap),
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
        result = [
            {
                "text": c.text,
                "start_index": c.start_index,
                "end_index": c.end_index,
                "token_count": c.token_count,
                "chunk_id": i,
            }
            for i, c in enumerate(chunker.chunk(text))
        ]
        logger.info(f"✅ Sentence chunking: {len(result)} чанков из {len(text)} символов")
        return result

    async def chunk_code(
        self,
        code: str,
        language: str = "bsl",
        chunk_size: int = 1000,
    ) -> List[Dict]:
        # CodeChunker режет по границам узлов AST (процедуры/функции), перекрытия у него нет.
        # Грамматики — из tree-sitter-language-pack (extra chonkie[code]).
        if not code or not code.strip():
            return []
        chunker = _make_chunker(
            CodeChunker,
            (CodeChunker, language, chunk_size),
            language=language,
            chunk_size=chunk_size,
        )
        result = [
            {
                "text": c.text,
                "start_index": c.start_index,
                "end_index": c.end_index,
                "token_count": c.token_count,
                "chunk_id": i,
            }
            for i, c in enumerate(chunker.chunk(code))
        ]
        logger.info(f"✅ Code chunking: {len(result)} чанков из {len(code)} символов")
        return result

    async def close(self):
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
        logger.info("✅ ChonkieChunkingService closed")
