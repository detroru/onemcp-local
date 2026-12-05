"""Модель эмбеддингов в публичном API (под авторизацией): состояние коллекций и переиндексация.

* `GET /api/status` — модель, флаг `reindex_required` и коллекции Qdrant, проиндексированные
  другой моделью (PLAN.md, п. 7.5).
* `POST /api/reindex-all` — пересоздаёт коллекцию конфигураций и переиндексирует все конфигурации,
  у которых сохранена выгрузка (KEEP_UPLOADS=true). Остальные конфигурации и справочники
  попадают в список «загрузите заново». Интерфейса пока нет — это этап 5.
"""

import asyncio
import logging
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException

from common.references import V8STD_DOCS
from indexing_api.jobs import BatchItem, IndexingBusy
from indexing_api.state import state

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["embeddings"])

# Имена коллекций справочников (по константам индексаторов) и их названия для пользователя
REFERENCE_KINDS = {
    "platform_docs": "справка платформы",
    "bsp_docs": "БСП",
    "v8std_docs": "стандарты v8std",
    "code_patterns": "паттерны кода",
}


def collection_kind(name: str) -> str:
    """Что хранится в коллекции: configurations | справочник | code | other."""
    if name == state.hybrid_indexer.get_collection_name(state.workspace_id):
        return "configurations"
    if name in REFERENCE_KINDS:
        return REFERENCE_KINDS[name]
    if name.startswith("code_team_"):
        return "code"
    return "other"


async def mismatched_collections() -> List[Dict[str, str]]:
    """Коллекции Qdrant, проиндексированные не текущей моделью: [{collection, kind, reason}]."""
    found = await asyncio.to_thread(state.hybrid_indexer.guard.scan)
    return [{**item, "kind": collection_kind(item["collection"])} for item in found]


def _embedding_view() -> Dict[str, Any]:
    info = state.hybrid_indexer.embedding_info
    return {
        "model": info.model,
        "dimension": info.dimension,
        "max_seq_length": info.max_seq_length,
        "prefix_profile": info.prefix_profile,
    }


@router.get("/status")
async def get_status():
    """Состояние индекса: модель эмбеддингов и коллекции, требующие переиндексации."""
    if not state.ready:
        raise HTTPException(status_code=503, detail="Сервис ещё запускается")
    collections = await mismatched_collections()
    return {
        "embedding": _embedding_view(),
        "reindex_required": bool(collections),
        "collections": collections,
        "indexing_active": bool(state.service.active),
    }


@router.post("/reindex-all", status_code=202)
async def reindex_all(force: bool = False):
    """Переиндексация всех конфигураций после смены модели эмбеддингов.

    Коллекция конфигураций пересоздаётся: старые векторы другой модели непригодны. Конфигурации с
    сохранённой выгрузкой индексируются заново по очереди (прогресс — GET /api/jobs/{job_id});
    остальные нужно загрузить заново, справочники — тоже (они пересоздаются при загрузке).
    Без `force` вызов отклоняется, если все коллекции совпадают с текущей моделью.
    """
    if not state.ready:
        raise HTTPException(status_code=503, detail="Сервис ещё запускается")
    service = state.service
    indexer = state.hybrid_indexer

    mismatched = await mismatched_collections()
    if not mismatched and not force:
        raise HTTPException(status_code=409, detail="Переиндексация не нужна: все коллекции соответствуют текущей модели")

    try:
        await service.reserve("переиндексация всех конфигураций")
    except IndexingBusy as e:
        raise HTTPException(status_code=409, detail=e.message)

    started = False
    try:
        team_collection = indexer.get_collection_name(state.workspace_id)
        configs_stale = force or any(item["collection"] == team_collection for item in mismatched)
        references = [
            {
                "collection": item["collection"], "name": item["kind"], "reason": item["reason"],
                # загрузка справочника заменяет коллекцию; v8std не требует файла (сервер скачивает сам)
                "reload": f"POST /api/references/{item['collection']}",
                "needs_file": item["collection"] != V8STD_DOCS,
            }
            for item in mismatched
            if item["kind"] not in ("configurations", "other")
        ]

        items: List[BatchItem] = []
        upload_again: List[Dict[str, Any]] = []
        if configs_stale:
            rows = await state.db.list_configurations(state.workspace_id)
            for row in rows:
                path = service.stored_file(row["id"])
                if path is None:
                    upload_again.append({
                        "configuration_id": row["id"], "name": row["name"],
                        "reason": "выгрузка не сохранена (KEEP_UPLOADS=false): загрузите её заново",
                    })
                else:
                    items.append(BatchItem(job_id="", config_id=row["id"], name=row["name"], path=path))

            # Старая коллекция удаляется целиком: смешивать векторы разных моделей нельзя
            await asyncio.to_thread(_drop_collection, team_collection)
            for entry in upload_again:
                await state.db.mark_configuration_unindexed(entry["configuration_id"])
            for item in items:
                item.job_id = await state.db.create_indexing_job(item.config_id)

        if items:
            service.start_many(items)
            started = True
        logger.warning(
            "Переиндексация всех конфигураций: в очереди %d, загрузить заново %d конфигураций и %d справочников",
            len(items), len(upload_again), len(references),
        )
        return {
            "reindexing": [
                {"configuration_id": i.config_id, "name": i.name, "job_id": i.job_id} for i in items
            ],
            "upload_again": {"configurations": upload_again, "references": references},
        }
    finally:
        if not started:
            service.release()


def _drop_collection(name: str) -> None:
    indexer = state.hybrid_indexer
    try:
        indexer.qdrant_client.delete_collection(name)
        logger.warning("Коллекция %s удалена: она проиндексирована другой моделью", name)
    except Exception as e:
        # Коллекции может не быть (конфигурации ещё не загружали)
        logger.info("Коллекция %s не удалена: %s", name, e)
    indexer.guard.invalidate(name)
    indexer._invalidate_collection_cache(name)
