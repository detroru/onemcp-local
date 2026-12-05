"""
Публичный API конфигураций и задач индексации (под авторизацией, префикс /api).

Заменяет Next.js-маршруты OneMCP `api/configurations/*`: загрузка выгрузки, список,
удаление, переиндексация, прогресс и отмена индексации.
"""

import logging
import re
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile

from common.embedding import mismatch_message
from database_client import ConfigurationExists
from indexing_api import settings
from indexing_api.jobs import IndexingBusy
from indexing_api.state import state

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["configurations"])

ALLOWED_SUFFIXES = (".zip", ".txt")
_UNSAFE_NAME_CHARS = re.compile(r"[^\w.\- ]", re.UNICODE)
_UPLOAD_CHUNK = 1024 * 1024


def _safe_filename(filename: Optional[str]) -> str:
    """Имя файла без каталогов и служебных символов."""
    base = Path(filename or "").name
    base = _UNSAFE_NAME_CHARS.sub("_", base).strip(" .")
    return base or "upload"


def _caller(request: Request) -> str:
    """Имя токена из middleware авторизации (LOCAL_CALLER без авторизации)."""
    return getattr(request.state, "caller", "local")


def _percent(processed: Optional[int], total: Optional[int]) -> int:
    return int((processed or 0) * 100 / total) if total else 0


def _job_view(job: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": job["id"],
        "config_id": job["config_id"],
        "reference_kind": job.get("reference_kind"),
        "status": job["status"],
        "documents_processed": job["documents_processed"],
        "total_documents": job["total_documents"],
        "progress_percent": _percent(job["documents_processed"], job["total_documents"]),
        "error_message": job["error_message"],
        "created_at": job["created_at"],
        "started_at": job["started_at"],
        "completed_at": job["completed_at"],
    }


def _config_view(row: Dict[str, Any]) -> Dict[str, Any]:
    job = None
    if row.get("job_id"):
        job = {
            "id": row["job_id"],
            "status": row["job_status"],
            "documents_processed": row["job_documents_processed"],
            "total_documents": row["job_total_documents"],
            "progress_percent": _percent(row["job_documents_processed"], row["job_total_documents"]),
            "error_message": row["job_error_message"],
            "created_at": row["job_created_at"],
            "completed_at": row["job_completed_at"],
        }
    return {
        "id": row["id"],
        "name": row["name"],
        "display_name": row["display_name"],
        "version": row["version"],
        "vendor": row["vendor"],
        "is_extension": row["is_extension"],
        "uploaded_by": row["uploaded_by"],
        "file_size_bytes": row["file_size_bytes"],
        "objects_count": row["objects_count"],
        "indexed_at": row["indexed_at"],
        "created_at": row["created_at"],
        "last_job": job,
    }


async def _save_upload(file: UploadFile, target: Path, limit: Optional[int] = None) -> int:
    """Пишет загрузку на диск кусками с проверкой лимита (по умолчанию MAX_UPLOAD_FILE_SIZE). Возвращает размер."""
    limit = limit or settings.MAX_UPLOAD_FILE_SIZE
    target.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with open(target, "wb") as out:
        while True:
            chunk = await file.read(_UPLOAD_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise HTTPException(
                    status_code=413,
                    detail=f"Файл слишком большой: максимум {limit // (1024 * 1024)} МБ",
                )
            out.write(chunk)
    if total == 0:
        raise HTTPException(status_code=400, detail="Файл пустой")
    return total


def _require_ready() -> None:
    if not state.ready:
        raise HTTPException(status_code=503, detail="Сервис ещё запускается")


def _require_index_compatible() -> None:
    """Коллекция конфигураций проиндексирована другой моделью: дописывать в неё нельзя, нужна POST /api/reindex-all."""
    name = state.hybrid_indexer.get_collection_name(state.workspace_id)
    reason = state.hybrid_indexer.guard.reason(name)
    if reason:
        raise HTTPException(status_code=409, detail=mismatch_message(name, reason))


def _busy_409(e: IndexingBusy) -> HTTPException:
    return HTTPException(status_code=409, detail=e.message)


@router.post("/configurations", status_code=202)
async def upload_configuration(
    request: Request,
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    display_name: Optional[str] = Form(None),
    version: Optional[str] = Form(None),
    is_extension: bool = Form(False),
):
    """Загрузка выгрузки конфигурации: создаёт записи и запускает индексацию. Ответ — job_id.

    Если индексация уже идёт — 409 с её именем и прогрессом (очереди нет).
    """
    _require_ready()
    _require_index_compatible()
    service = state.service
    filename = _safe_filename(file.filename)
    if not filename.lower().endswith(ALLOWED_SUFFIXES):
        raise HTTPException(status_code=400, detail="Допустимы файлы .zip (с .txt внутри) и .txt")
    config_name = (name or "").strip() or Path(filename).stem
    if len(config_name) > 255:
        raise HTTPException(status_code=400, detail="Имя конфигурации длиннее 255 символов")

    try:
        await service.reserve(config_name)
    except IndexingBusy as e:
        raise _busy_409(e)

    config_id = str(uuid.uuid4())
    target = service.config_dir(config_id) / filename
    started = False
    try:
        size = await _save_upload(file, target)
        try:
            await state.db.create_configuration(
                config_id=config_id,
                team_id=state.workspace_id,
                uploaded_by=_caller(request),
                name=config_name,
                display_name=(display_name or "").strip() or config_name,
                version=(version or "").strip() or None,
                is_extension=is_extension,
                qdrant_collection_name=state.hybrid_indexer.get_collection_name(state.workspace_id),
            )
        except ConfigurationExists:
            raise HTTPException(
                status_code=409,
                detail=f"Конфигурация «{config_name}» уже существует: используйте переиндексацию или удалите её",
            )
        job_id = await state.db.create_indexing_job(config_id)
        service.start(job_id, config_id, config_name, target)
        started = True
        logger.info("Загрузка %s (%d байт) от %s: config=%s job=%s", filename, size, _caller(request), config_id, job_id)
        return {"job_id": job_id, "configuration_id": config_id, "status": "pending"}
    finally:
        if not started:
            service.release()
            service.remove_config_files(config_id)
            try:
                await state.db.delete_configuration_rows(config_id)
            except Exception:
                logger.exception("Не удалось убрать запись конфигурации %s после ошибки загрузки", config_id)


@router.get("/configurations")
async def list_configurations():
    _require_ready()
    rows = await state.db.list_configurations(state.workspace_id)
    return {"configurations": [_config_view(r) for r in rows]}


@router.get("/configurations/{config_id}")
async def get_configuration(config_id: str):
    _require_ready()
    row = await state.db.get_configuration(config_id, state.workspace_id)
    if not row:
        raise HTTPException(status_code=404, detail="Конфигурация не найдена")
    return _config_view(row)


@router.delete("/configurations/{config_id}")
async def delete_configuration(config_id: str):
    """Удаляет конфигурацию: точки в Qdrant, строки в PostgreSQL (каскадом) и сохранённые файлы."""
    _require_ready()
    row = await state.db.get_configuration(config_id, state.workspace_id)
    if not row:
        raise HTTPException(status_code=404, detail="Конфигурация не найдена")
    active = state.service.active
    if active and active.config_id == config_id:
        raise HTTPException(status_code=409, detail="Идёт индексация этой конфигурации: сначала отмените её")
    try:
        await state.hybrid_indexer.delete_configuration(team_id=state.workspace_id, config_id=config_id)
    except Exception as e:
        # коллекции может не быть, если индексация не дошла до Qdrant
        logger.warning("Удаление точек конфигурации %s из Qdrant: %s", config_id, e)
    await state.db.delete_configuration_rows(config_id)
    state.service.remove_config_files(config_id)
    return {"success": True}


@router.post("/configurations/{config_id}/reindex", status_code=202)
async def reindex_configuration(config_id: str, file: Optional[UploadFile] = File(None)):
    """Переиндексация. Источник — приложенный файл или файл, сохранённый при KEEP_UPLOADS=true."""
    _require_ready()
    _require_index_compatible()
    service = state.service
    row = await state.db.get_configuration(config_id, state.workspace_id)
    if not row:
        raise HTTPException(status_code=404, detail="Конфигурация не найдена")

    stored = None
    config_dir = service.config_dir(config_id)
    if file is None and config_dir.is_dir():
        candidates = sorted(p for p in config_dir.iterdir() if p.is_file() and p.suffix.lower() in ALLOWED_SUFFIXES)
        stored = candidates[0] if candidates else None
    if file is None and stored is None:
        raise HTTPException(
            status_code=409,
            detail="Исходный файл не сохранён (KEEP_UPLOADS=false): приложите выгрузку к запросу",
        )
    if file is not None:
        filename = _safe_filename(file.filename)
        if not filename.lower().endswith(ALLOWED_SUFFIXES):
            raise HTTPException(status_code=400, detail="Допустимы файлы .zip (с .txt внутри) и .txt")

    try:
        await service.reserve(row["name"])
    except IndexingBusy as e:
        raise _busy_409(e)

    started = False
    try:
        if file is not None:
            service.remove_config_files(config_id)
            stored = config_dir / filename
            await _save_upload(file, stored)
        job_id = await state.db.create_indexing_job(config_id)
        service.start(job_id, config_id, row["name"], stored)
        started = True
        return {"job_id": job_id, "configuration_id": config_id, "status": "pending"}
    finally:
        if not started:
            service.release()


@router.get("/jobs/{job_id}")
async def get_job(job_id: str):
    _require_ready()
    job = await state.db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return _job_view(job)


@router.post("/jobs/{job_id}/cancel", status_code=202)
async def cancel_job(job_id: str):
    """Отмена индексации: ставит флаг, который проверяется между батчами."""
    _require_ready()
    job = await state.db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    if not state.service.request_cancel(job_id):
        raise HTTPException(status_code=409, detail=f"Задача не выполняется (статус {job['status']})")
    return {"job_id": job_id, "status": "cancelling"}
