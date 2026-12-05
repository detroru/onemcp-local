"""
Справочники (PLAN.md, п. 6): состояние коллекций и задачи загрузки.

Справочник — коллекция Qdrant, одна на всех. Здесь:
  * состояние коллекции (есть ли, сколько документов, какой моделью собрана) — из самого Qdrant;
  * проверка «справочник загружен и пригоден» для поисковых эндпоинтов (`require_ready`);
  * сборка задач загрузки (`ReferenceTask`) для четырёх справочников; запускает их IndexingService
    под тем же замком «одна индексация за раз», что и конфигурации.

Загрузка заменяет коллекцию целиком. Прежняя коллекция удаляется не заранее, а когда файл уже
разобран и в нём нашлись данные: непригодный файл не уничтожает рабочий справочник.
"""

import asyncio
import json
import logging
import shutil
import urllib.error
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from common.embedding import META_DIM, META_MODEL, META_PROFILE, EmbeddingModelMismatch, mismatch_message
from common.references import BSP_DOCS, CODE_PATTERNS, PLATFORM_DOCS, REFERENCE_TITLES, V8STD_DOCS
from indexing_api import settings
from indexing_api.archive import extract_common_modules
from indexing_api.jobs import ProgressFn, ReferenceResult, ReferenceTask
from indexing_api.state import state

logger = logging.getLogger(__name__)

# Подкаталог загрузок для файлов справочников (рядом с выгрузками конфигураций, на том же томе)
REFERENCE_UPLOADS_SUBDIR = "_references"
PATTERNS_BATCH = 32          # паттернов на один запрос эмбеддингов
PATTERN_EMBED_EXAMPLE_CHARS = 500


class ReferenceNotLoaded(Exception):
    """Справочник недоступен для поиска: коллекции нет, либо её сейчас заменяют (loading_percent).
    message — текст для ответа; URL страницы добавляет mcp_server."""

    def __init__(self, kind: str, loading_percent: Optional[int] = None):
        self.kind = kind
        self.loading_percent = loading_percent
        if loading_percent is None:
            self.message = f"Справочник «{REFERENCE_TITLES[kind]}» не загружен"
        else:
            self.message = f"Справочник «{REFERENCE_TITLES[kind]}» сейчас загружается ({loading_percent} %)"
        super().__init__(self.message)


def _indexer_and_collection(kind: str) -> Tuple[Any, str]:
    if kind == PLATFORM_DOCS:
        return state.platform_indexer, state.platform_indexer.PLATFORM_DOCS_COLLECTION
    if kind == BSP_DOCS:
        return state.bsp_indexer, state.bsp_indexer.BSP_DOCS_COLLECTION
    if kind == V8STD_DOCS:
        return state.v8std_indexer, state.v8std_indexer.V8STD_COLLECTION
    if kind == CODE_PATTERNS:
        return state.hybrid_indexer, CODE_PATTERNS
    raise KeyError(kind)


# ----------------------------------------------------------------------
# Состояние коллекции
# ----------------------------------------------------------------------

def collection_info_sync(kind: str) -> Dict[str, Any]:
    """Состояние коллекции справочника из Qdrant: {exists, documents, model, dimension, prefix_profile,
    reindex_reason}. reindex_reason — почему коллекцию нельзя использовать (другая модель), иначе None."""
    indexer, name = _indexer_and_collection(kind)
    client = indexer.qdrant_client
    if not client.collection_exists(name):
        return {"exists": False}
    collection = client.get_collection(name)
    metadata = getattr(collection.config, "metadata", None) or {}
    return {
        "exists": True,
        "documents": client.count(name, exact=True).count,
        "model": metadata.get(META_MODEL),
        "dimension": metadata.get(META_DIM),
        "prefix_profile": metadata.get(META_PROFILE),
        "reindex_reason": indexer.embedding_info.mismatch(metadata),
    }


async def collection_info(kind: str) -> Dict[str, Any]:
    return await asyncio.to_thread(collection_info_sync, kind)


async def require_ready(kind: str) -> None:
    """Для поисковых эндпоинтов: справочник загружен и собран текущей моделью.

    ReferenceNotLoaded — коллекции нет или её сейчас заменяют (поиск по недостроенной коллекции дал бы
    неполный ответ без предупреждения); EmbeddingModelMismatch — собрана другой моделью (нужна загрузка заново)."""
    active = state.service.active if state.service else None
    if active and active.reference_kind == kind:
        raise ReferenceNotLoaded(kind, loading_percent=active.percent)
    info = await collection_info(kind)
    if not info["exists"]:
        raise ReferenceNotLoaded(kind)
    if info["reindex_reason"]:
        _, name = _indexer_and_collection(kind)
        raise EmbeddingModelMismatch(mismatch_message(name, info["reindex_reason"]), [name])


# ----------------------------------------------------------------------
# Удаление
# ----------------------------------------------------------------------

def _drop_collection_sync(kind: str) -> None:
    indexer, name = _indexer_and_collection(kind)
    if indexer.qdrant_client.collection_exists(name):
        indexer.qdrant_client.delete_collection(name)
        logger.warning("Коллекция %s удалена", name)
    indexer.guard.invalidate(name)


async def discard_reference(kind: str) -> None:
    """Удаляет справочник целиком: коллекцию Qdrant, запись о загрузке и (паттерны) строки PostgreSQL.
    Одна точка для «удалить» пользователя и для уборки после неудачной загрузки."""
    await asyncio.to_thread(_drop_collection_sync, kind)
    if kind == CODE_PATTERNS:
        await state.db.clear_code_patterns()
    await state.db.delete_reference_source(kind)


# ----------------------------------------------------------------------
# Файлы загрузки
# ----------------------------------------------------------------------

def new_upload_dir() -> Path:
    path = settings.UPLOADS_DIR / REFERENCE_UPLOADS_SUBDIR / str(uuid.uuid4())
    path.mkdir(parents=True, exist_ok=True)
    return path


def _remover(path: Path):
    return lambda: shutil.rmtree(path, ignore_errors=True)


# ----------------------------------------------------------------------
# Задачи загрузки
# ----------------------------------------------------------------------

def _task(kind: str, uploaded_by: str, source_name: Optional[str], source_size: Optional[int],
          work_dir: Optional[Path]) -> ReferenceTask:
    return ReferenceTask(
        kind=kind, title=REFERENCE_TITLES[kind], uploaded_by=uploaded_by, source_name=source_name,
        source_size=source_size, discard=lambda: discard_reference(kind),
        cleanup_files=_remover(work_dir) if work_dir else (lambda: None),
    )


def platform_task(hbk_path: Path, platform_version: str, uploaded_by: str, size: int, work_dir: Path) -> ReferenceTask:
    task = _task(PLATFORM_DOCS, uploaded_by, hbk_path.name, size, work_dir)

    async def run(progress: ProgressFn) -> ReferenceResult:
        def replaced() -> None:
            task.replaced = True

        result = await state.platform_indexer.index_hbk_file(
            hbk_file_path=hbk_path, platform_version=platform_version, batch_size=100,
            recreate=True, progress=progress, on_recreate=replaced,
        )
        if not result["indexed"]:
            raise RuntimeError(
                "В файле не найдена справка платформы. Нужен shcntx_ru.hbk из каталога установки платформы "
                "(…\\1cv8\\8.3.x.x\\bin\\)")
        return ReferenceResult(
            documents=result["indexed"], label=platform_version or None,
            details={"parse_errors": result["errors"], "stats": result["stats"]},
        )

    task.run = run
    return task


def _build_bsp_json(zip_path: Path, work_dir: Path) -> Tuple[Path, int, Optional[dict]]:
    """ZIP -> CommonModules/*/Ext/Module.bsl -> JSON скриптом process_modules. Выполняется в потоке."""
    from bsp_docs.process_modules import BSLModuleProcessor

    modules_dir = work_dir / "modules"
    modules_dir.mkdir()
    count, configuration = extract_common_modules(str(zip_path), str(modules_dir))
    data = BSLModuleProcessor(str(modules_dir)).process_all_modules()
    if not data["modules"]:
        raise RuntimeError(
            f"В архиве {count} общих модулей, но ни в одном нет экспортных процедур и функций: "
            "справочнику БСП нечего индексировать")
    json_path = work_dir / "bsp_modules.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    shutil.rmtree(modules_dir, ignore_errors=True)
    return json_path, count, configuration


def bsp_task(zip_path: Path, bsp_version: str, uploaded_by: str, size: int, work_dir: Path) -> ReferenceTask:
    task = _task(BSP_DOCS, uploaded_by, zip_path.name, size, work_dir)

    async def run(progress: ProgressFn) -> ReferenceResult:
        json_path, modules_found, configuration = await asyncio.to_thread(_build_bsp_json, zip_path, work_dir)

        def replaced() -> None:
            task.replaced = True

        result = await state.bsp_indexer.index_bsp_json(
            json_file_path=json_path, bsp_version=bsp_version, batch_size=100,
            recreate=True, progress=progress, on_recreate=replaced,
        )
        details: Dict[str, Any] = {
            "common_modules_in_archive": modules_found,
            "modules_with_exports": result["modules_count"],
            "methods": result["methods_count"],
        }
        if configuration:
            details["configuration"] = configuration
        return ReferenceResult(documents=result["indexed"], label=bsp_version or None, details=details)

    task.run = run
    return task


def v8std_task(url: str, uploaded_by: str, work_dir: Path) -> ReferenceTask:
    task = _task(V8STD_DOCS, uploaded_by, url, None, work_dir)

    async def run(progress: ProgressFn) -> ReferenceResult:
        jsonl = work_dir / "pages.jsonl"
        try:
            await asyncio.to_thread(state.v8std_indexer._download_jsonl, url, jsonl)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            reason = getattr(e, "reason", None) or e
            raise RuntimeError(
                f"Не удалось скачать {url}: {reason}. Сервер должен иметь доступ в интернет к v8std.ru"
            ) from e

        def replaced() -> None:
            task.replaced = True

        try:
            result = await state.v8std_indexer.index_pages_jsonl(
                jsonl_path=jsonl, recreate=True, progress=progress, on_recreate=replaced,
            )
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise RuntimeError(f"Скачанный файл не похож на pages.jsonl со страницами v8std: {e}") from e
        return ReferenceResult(
            documents=result["indexed"], label=None,
            details={"pages": result["pages"], "chunks": result["chunks"], "url": url},
        )

    task.run = run
    return task


def _pattern_embedding_text(pattern: Dict[str, Any], max_chars: int) -> str:
    key_points = " ".join(pattern["key_points"])[:PATTERN_EMBED_EXAMPLE_CHARS]
    text = (
        f"{pattern['title']}\n\n{pattern['when_to_use'][:800]}\n\n"
        f"Key points:\n{key_points}\n\nExample:\n{pattern['example'][:PATTERN_EMBED_EXAMPLE_CHARS]}"
    )
    return text[:max_chars]


async def _index_patterns_in_qdrant(patterns: Dict[str, Dict[str, Any]], progress: ProgressFn) -> int:
    from qdrant_client.models import Distance, PayloadSchemaType, PointStruct, VectorParams

    indexer = state.hybrid_indexer
    client = indexer.qdrant_client
    await asyncio.to_thread(_drop_collection_sync, CODE_PATTERNS)
    await asyncio.to_thread(
        lambda: client.create_collection(
            collection_name=CODE_PATTERNS,
            vectors_config=VectorParams(size=indexer.embedding_dimension, distance=Distance.COSINE),
            metadata=indexer.embedding_info.to_metadata(),
        ))
    indexer.guard.invalidate(CODE_PATTERNS)
    for field_name in ("task_type", "module_type"):
        await asyncio.to_thread(
            client.create_payload_index, collection_name=CODE_PATTERNS, field_name=field_name,
            field_schema=PayloadSchemaType.KEYWORD)

    items = list(patterns.items())
    max_chars = indexer.embedding_info.max_text_chars
    done = 0
    for start in range(0, len(items), PATTERNS_BATCH):
        batch = items[start:start + PATTERNS_BATCH]
        vectors = await indexer.generate_embeddings(
            [_pattern_embedding_text(p, max_chars) for _, p in batch], input_type="document")
        points = [
            PointStruct(id=start + i, vector=vector, payload={
                "task_type": task_type, "title": p["title"], "when_to_use": p["when_to_use"],
                "skeleton": p["skeleton"], "example": p["example"], "key_points": p["key_points"],
                "common_mistakes": p["common_mistakes"], "related_patterns": p["related_patterns"],
                "api_calls": p["api_calls"], "module_type": p["module_type"], "module_path": p["module_path"],
            })
            for i, ((task_type, p), vector) in enumerate(zip(batch, vectors))
        ]
        await asyncio.to_thread(client.upsert, collection_name=CODE_PATTERNS, points=points)
        done += len(points)
        await progress(done, len(items))
    return done


def patterns_task(metadata: Dict[str, Any], patterns: Dict[str, Dict[str, Any]], uploaded_by: str,
                  source_name: str, size: int) -> ReferenceTask:
    task = _task(CODE_PATTERNS, uploaded_by, source_name, size, None)

    async def run(progress: ProgressFn) -> ReferenceResult:
        # PostgreSQL (его читает get_1c_code_pattern) и Qdrant (search_1c_code_patterns) обновляются
        # вместе: сбой в любом из них убирает оба (discard), частичного набора не остаётся
        await state.db.replace_code_patterns(metadata, patterns, uploaded_by, size)
        task.replaced = True
        indexed = await _index_patterns_in_qdrant(patterns, progress)
        return ReferenceResult(
            documents=indexed, label=None,
            details={"generator": metadata["generator"], "source": metadata["source"],
                     "description": metadata["description"], "generated_at": metadata["generated_at"].isoformat()},
        )

    task.run = run
    return task
