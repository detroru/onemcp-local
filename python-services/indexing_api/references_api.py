"""
Публичный API справочников (под авторизацией, префикс /api/references), PLAN.md, п. 6.

  GET    /api/references                 состояние четырёх справочников
  POST   /api/references/platform_docs   shcntx_ru.hbk (multipart: file, platform_version)
  POST   /api/references/bsp_docs        ZIP с XML-выгрузкой конфигурации или только с CommonModules
  POST   /api/references/v8std_docs      без файла: сервер сам скачивает pages.jsonl с v8std.ru
  POST   /api/references/code_patterns   JSON {metadata, patterns}
  DELETE /api/references/{kind}          удалить справочник

Загрузка запускает фоновую задачу: ответ 202 с job_id, прогресс и отмена — как у конфигураций
(GET /api/jobs/{id}, POST /api/jobs/{id}/cancel). Индексация одна за раз на весь сервис: пока идёт
другая (конфигурация или справочник), ответ 409 с её названием и прогрессом.
"""

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile

from common.references import BSP_DOCS, CODE_PATTERNS, PLATFORM_DOCS, REFERENCE_TITLES, V8STD_DOCS
from indexing_api import references, settings
from indexing_api.archive import NO_COMMON_MODULES_MESSAGE, count_common_modules
from indexing_api.code_patterns import MAX_CODE_PATTERNS_BYTES, CodePatternsFormatError, parse_code_patterns
from indexing_api.configurations_api import _busy_409, _caller, _percent, _require_ready, _safe_filename, _save_upload
from indexing_api.jobs import IndexingBusy
from indexing_api.state import state
from parsers.config_parser import ConfigParserError
from v8std_docs.v8std_indexer import DEFAULT_PAGES_URL

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/references", tags=["references"])

# Адрес для POST /api/references/v8std_docs; в отчётах об ошибках показывается как есть
V8STD_PAGES_URL = DEFAULT_PAGES_URL


def _job_brief(job: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not job:
        return None
    return {
        "id": job["id"],
        "status": job["status"],
        "documents_processed": job["documents_processed"],
        "total_documents": job["total_documents"],
        "progress_percent": _percent(job["documents_processed"], job["total_documents"]),
        "error_message": job["error_message"],
        "created_at": job["created_at"],
        "completed_at": job["completed_at"],
    }


@router.get("")
async def list_references():
    """Состояние справочников: загружен ли, сколько документов, когда и откуда, какой моделью собран,
    нужна ли переиндексация и идёт ли сейчас задача."""
    _require_ready()
    sources = await state.db.list_reference_sources()
    last_jobs = await state.db.last_reference_jobs()
    active = state.service.active
    current_model = state.hybrid_indexer.embedding_info
    items = []
    for kind, title in REFERENCE_TITLES.items():
        info = await references.collection_info(kind)
        source = sources.get(kind) if info["exists"] else None   # запись без коллекции устарела
        current = None
        if active and active.reference_kind == kind:
            current = {
                "job_id": active.job_id,
                "status": "processing",
                "documents_processed": active.processed,
                "total_documents": active.total,
                "progress_percent": active.percent,
                "cancel_requested": active.cancel_requested,
            }
        items.append({
            "kind": kind,
            "title": title,
            "loaded": info["exists"],
            "documents_count": info.get("documents"),
            "loaded_at": source["loaded_at"] if source else None,
            "source_name": source["source_name"] if source else None,
            "source_size_bytes": source["source_size_bytes"] if source else None,
            "label": source["label"] if source else None,
            "uploaded_by": source["uploaded_by"] if source else None,
            "details": source["details"] if source else None,
            "embedding_model": info.get("model"),
            "embedding_dimension": info.get("dimension"),
            "reindex_required": bool(info.get("reindex_reason")),
            "reindex_reason": info.get("reindex_reason"),
            "current_job": current,
            "last_job": _job_brief(last_jobs.get(kind)),
        })
    return {
        "embedding": {"model": current_model.model, "dimension": current_model.dimension},
        "references": items,
    }


async def _start(kind: str, make_task, work_dir: Optional[Path], prepare=None) -> Dict[str, Any]:
    """Общий порядок загрузки: слот -> подготовка (приём файла, проверки) -> запись задачи -> запуск.
    При любой ошибке до запуска слот освобождается, файлы убираются."""
    service = state.service
    try:
        await service.reserve(REFERENCE_TITLES[kind])
    except IndexingBusy as e:
        if work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
        raise _busy_409(e)
    started = False
    try:
        if prepare:
            await prepare()
        task = make_task()
        job_id = await state.db.create_reference_job(kind)
        service.start_reference(job_id, task)
        started = True
        logger.info("Справочник %s: задача %s запущена (%s)", kind, job_id, task.uploaded_by)
        return {"job_id": job_id, "kind": kind, "status": "pending"}
    finally:
        if not started:
            service.release()
            if work_dir:
                shutil.rmtree(work_dir, ignore_errors=True)


@router.post("/platform_docs", status_code=202)
async def upload_platform_docs(
    request: Request,
    file: UploadFile = File(...),
    platform_version: Optional[str] = Form(None),
):
    """Справка платформы: файл shcntx_ru.hbk из каталога установленной платформы.
    platform_version необязательна (в самом файле версии нет) — например, «8.3.24»."""
    _require_ready()
    filename = _safe_filename(file.filename)
    if not filename.lower().endswith(".hbk"):
        raise HTTPException(status_code=400, detail="Нужен файл .hbk (shcntx_ru.hbk из каталога платформы)")
    version = (platform_version or "").strip()
    if len(version) > 64:
        raise HTTPException(status_code=400, detail="Версия платформы длиннее 64 символов")
    work_dir = references.new_upload_dir()
    target = work_dir / filename
    box: Dict[str, int] = {}

    async def prepare():
        box["size"] = await _save_upload(file, target, limit=settings.MAX_REFERENCE_UPLOAD_FILE_SIZE)

    return await _start(
        PLATFORM_DOCS,
        lambda: references.platform_task(target, version, _caller(request), box["size"], work_dir),
        work_dir, prepare,
    )


@router.post("/bsp_docs", status_code=202)
async def upload_bsp_docs(
    request: Request,
    file: UploadFile = File(...),
    bsp_version: Optional[str] = Form(None),
):
    """БСП: ZIP с XML-выгрузкой конфигурации («Выгрузить конфигурацию в файлы») или только с папкой
    CommonModules. Из архива читаются лишь CommonModules/*/Ext/Module.bsl."""
    _require_ready()
    filename = _safe_filename(file.filename)
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Нужен ZIP-архив с выгрузкой конфигурации или папкой CommonModules")
    version = (bsp_version or "").strip()
    if len(version) > 64:
        raise HTTPException(status_code=400, detail="Версия БСП длиннее 64 символов")
    work_dir = references.new_upload_dir()
    target = work_dir / filename
    box: Dict[str, int] = {}

    async def prepare():
        import zipfile
        box["size"] = await _save_upload(file, target, limit=settings.MAX_REFERENCE_UPLOAD_FILE_SIZE)
        if not zipfile.is_zipfile(target):
            raise HTTPException(status_code=400, detail="Файл не является ZIP-архивом")
        # Список имён читается без распаковки: ошибка видна сразу, а не после задачи
        try:
            found = await asyncio.to_thread(count_common_modules, str(target))
        except ConfigParserError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not found:
            raise HTTPException(status_code=400, detail=NO_COMMON_MODULES_MESSAGE)

    return await _start(
        BSP_DOCS,
        lambda: references.bsp_task(target, version, _caller(request), box["size"], work_dir),
        work_dir, prepare,
    )


@router.post("/v8std_docs", status_code=202)
async def load_v8std_docs(request: Request):
    """Стандарты v8std.ru: файла нет, сервер сам скачивает pages.jsonl (нужен интернет на сервере).
    Повторный вызов обновляет справочник."""
    _require_ready()
    work_dir = references.new_upload_dir()
    return await _start(
        V8STD_DOCS,
        lambda: references.v8std_task(V8STD_PAGES_URL, _caller(request), work_dir),
        work_dir,
    )


@router.post("/code_patterns", status_code=202)
async def upload_code_patterns(request: Request, file: UploadFile = File(...)):
    """Паттерны кода: JSON пользователя в формате {metadata, patterns} (см. indexing_api/code_patterns.py)."""
    _require_ready()
    filename = _safe_filename(file.filename)
    if not filename.lower().endswith(".json"):
        raise HTTPException(status_code=400, detail="Нужен файл .json")
    box: Dict[str, Any] = {}

    async def prepare():
        content = await file.read(MAX_CODE_PATTERNS_BYTES + 1)
        if not content:
            raise HTTPException(status_code=400, detail="Файл пустой")
        if len(content) > MAX_CODE_PATTERNS_BYTES:
            raise HTTPException(
                status_code=413, detail=f"Файл слишком большой: максимум {MAX_CODE_PATTERNS_BYTES // (1024 * 1024)} МБ")
        try:
            box["metadata"], box["patterns"] = parse_code_patterns(content)
        except CodePatternsFormatError as e:
            raise HTTPException(status_code=400, detail=str(e))
        box["size"] = len(content)

    return await _start(
        CODE_PATTERNS,
        lambda: references.patterns_task(
            box["metadata"], box["patterns"], _caller(request), filename, box["size"]),
        None, prepare,
    )


@router.delete("/{kind}")
async def delete_reference(kind: str):
    """Удаляет справочник: коллекцию Qdrant, запись о загрузке и (для паттернов) строки PostgreSQL."""
    _require_ready()
    if kind not in REFERENCE_TITLES:
        raise HTTPException(status_code=404, detail=f"Нет такого справочника: {kind}")
    active = state.service.active
    if active and active.reference_kind == kind:
        raise HTTPException(status_code=409, detail="Идёт загрузка этого справочника: сначала отмените её")
    await references.discard_reference(kind)
    return {"success": True, "kind": kind}
