"""Модель эмбеддингов на стороне клиентов сервиса: параметры из `GET /health` и защита от смены модели.

* `EmbeddingInfo` — что сообщает embedding_service: имя модели, размер вектора, лимит токенов,
  версия профиля префиксов. Размер вектора больше нигде не задаётся вручную.
* Метаданные коллекции Qdrant (`metadata` при создании коллекции) хранят те же значения.
  Если они не совпадают с текущей моделью, векторы в коллекции получены другой моделью:
  поиск по ней не выполняется (`EmbeddingModelMismatch`), коллекцию надо переиндексировать.

Метаданные лежат в самой коллекции, а не в отдельной служебной: они не расходятся с данными
(удалили или пересоздали коллекцию — исчезли и метаданные) и не требуют второго источника правды.
Коллекция без метаданных (создана до этапа 3) считается несовпадающей: модель, которой её
индексировали, неизвестна.
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import httpx
from qdrant_client.http.exceptions import UnexpectedResponse

logger = logging.getLogger(__name__)

# Приблизительно символов на токен для русского текста и кода 1С: по ним лимит модели в токенах
# переводится в лимит в символах, чтобы обрезать текст до отправки в сервис
CHARS_PER_TOKEN = 3

META_MODEL = "embedding_model"
META_DIM = "embedding_dim"
META_PROFILE = "prefix_profile"


class EmbeddingServiceUnavailable(RuntimeError):
    """embedding_service не ответил на /health за отведённое время."""


class EmbeddingModelMismatch(Exception):
    """Коллекция проиндексирована другой моделью: поиск по ней невозможен. message — текст для пользователя."""

    def __init__(self, message: str, collections: Optional[List[str]] = None):
        super().__init__(message)
        self.message = message
        self.collections = collections or []


@dataclass(frozen=True)
class EmbeddingInfo:
    model: str
    dimension: int
    max_seq_length: int
    prefix_profile: str

    @property
    def max_text_chars(self) -> int:
        """Лимит длины текста перед эмбеддингом, символов (из max_seq_length модели)."""
        return self.max_seq_length * CHARS_PER_TOKEN

    def to_metadata(self) -> Dict[str, Any]:
        return {META_MODEL: self.model, META_DIM: self.dimension, META_PROFILE: self.prefix_profile}

    def mismatch(self, metadata: Optional[Dict[str, Any]]) -> Optional[str]:
        """Причина несовпадения метаданных коллекции с текущей моделью; None — совпадают."""
        if not metadata or META_MODEL not in metadata:
            return "в коллекции не записана модель эмбеддингов (создана до проверки моделей)"
        saved = (metadata.get(META_MODEL), metadata.get(META_DIM), metadata.get(META_PROFILE))
        current = (self.model, self.dimension, self.prefix_profile)
        if saved == current:
            return None
        return (
            f"проиндексирована моделью {saved[0]} (вектор {saved[1]}, префиксы {saved[2]}), "
            f"а сейчас работает {current[0]} (вектор {current[1]}, префиксы {current[2]})"
        )

    @classmethod
    def from_health(cls, payload: Dict[str, Any]) -> "EmbeddingInfo":
        if payload.get("status") != "ok" or not payload.get("dimension"):
            raise EmbeddingServiceUnavailable(f"embedding_service ещё не загрузил модель: {payload}")
        return cls(
            model=payload["model"],
            dimension=int(payload["dimension"]),
            max_seq_length=int(payload.get("max_seq_length") or 512),
            prefix_profile=payload.get("prefix_profile") or "none@1",
        )


async def fetch_embedding_info(url: str, timeout: float = 300.0, interval: float = 3.0) -> EmbeddingInfo:
    """Читает параметры модели из `GET {url}/health`; ждёт, пока сервис загрузит модель (до timeout секунд)."""
    deadline = time.monotonic() + timeout
    last_error: Optional[Exception] = None
    async with httpx.AsyncClient(timeout=10.0) as client:
        while True:
            try:
                response = await client.get(f"{url.rstrip('/')}/health")
                response.raise_for_status()
                return EmbeddingInfo.from_health(response.json())
            except (httpx.HTTPError, EmbeddingServiceUnavailable, ValueError) as e:
                last_error = e
            if time.monotonic() >= deadline:
                raise EmbeddingServiceUnavailable(
                    f"embedding_service {url} не готов за {int(timeout)} с: {last_error}"
                ) from last_error
            await asyncio.sleep(interval)


def mismatch_message(name: str, reason: str) -> str:
    return (
        f"Поиск по коллекции «{name}» отключён: она {reason}. Векторы разных моделей несравнимы. "
        "Переиндексируйте данные (конфигурации — POST /api/reindex-all, справочники — загрузите заново)."
    )


class CollectionGuard:
    """Проверка коллекций Qdrant на совпадение с текущей моделью. Результат кэшируется до `invalidate`."""

    def __init__(self, qdrant_client: Any, info: EmbeddingInfo):
        self.qdrant_client = qdrant_client
        self.info = info
        self._verdicts: Dict[str, Optional[str]] = {}

    def reason(self, collection_name: str) -> Optional[str]:
        """Причина несовпадения или None. Для несуществующей коллекции — None (проверять нечего)."""
        if collection_name in self._verdicts:
            return self._verdicts[collection_name]
        try:
            collection = self.qdrant_client.get_collection(collection_name)
        except UnexpectedResponse as e:
            if e.status_code == 404:
                return None  # коллекции нет: не кэшируем, она может появиться
            raise
        # Прочие ошибки (таймаут, обрыв связи) пробрасываются: раньше они молча
        # считались «коллекции нет», и проверка модели пропускалась
        verdict = self.info.mismatch(getattr(collection.config, "metadata", None))
        self._verdicts[collection_name] = verdict
        return verdict

    def check(self, collection_name: str) -> None:
        """EmbeddingModelMismatch, если коллекция проиндексирована другой моделью."""
        reason = self.reason(collection_name)
        if reason:
            raise EmbeddingModelMismatch(mismatch_message(collection_name, reason), [collection_name])

    def drop_if_mismatched(self, collection_name: str) -> bool:
        """Удаляет коллекцию справочника, проиндексированную другой моделью.

        Вызывается перед полной загрузкой справочника: старые векторы всё равно непригодны
        для поиска, а смешивать их с новыми нельзя. True — коллекция была удалена."""
        reason = self.reason(collection_name)
        if not reason:
            return False
        logger.warning("Коллекция %s %s: удаляется и создаётся заново", collection_name, reason)
        self.qdrant_client.delete_collection(collection_name)
        self.invalidate(collection_name)
        return True

    def invalidate(self, collection_name: Optional[str] = None) -> None:
        if collection_name is None:
            self._verdicts.clear()
        else:
            self._verdicts.pop(collection_name, None)

    def scan(self) -> List[Dict[str, str]]:
        """Все коллекции Qdrant, не совпадающие с текущей моделью: [{collection, reason}]."""
        self.invalidate()
        found = []
        for collection in self.qdrant_client.get_collections().collections:
            reason = self.reason(collection.name)
            if reason:
                found.append({"collection": collection.name, "reason": reason})
        return found
