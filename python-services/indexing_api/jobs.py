"""
Оркестрация индексации конфигураций (PLAN.md, п. 4.2).

Заменяет Node-воркер BullMQ: загруженный файл парсится, старые данные конфигурации
удаляются, связи группируются по объектам, объекты индексируются батчами по 100,
прогресс пишется в `indexing_jobs`. Всё — прямыми вызовами функций в фоновой asyncio-задаче.

В каждый момент идёт ОДНА индексация (asyncio.Lock): эмбеддинги на CPU — узкое место,
параллельная индексация только замедлит обе. Очереди нет: вторая загрузка получает 409.
"""

import asyncio
import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from database_client import DatabaseClient
from indexers.hybrid_indexer import HybridIndexer
from indexing_api.archive import prepare_source_file
from parsers.config_parser import ConfigParser
from parsers.metadata import MetadataObject, MetadataRelation

logger = logging.getLogger(__name__)

STALE_JOB_REASON = "Индексация прервана перезапуском сервиса"
CANCELLED_REASON = "Отменено пользователем"


class IndexingBusy(Exception):
    """Индексация уже идёт; message — готовый текст для ответа 409."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class IndexingCancelled(Exception):
    """Пользователь отменил индексацию."""


STORED_SUFFIXES = (".zip", ".txt")


@dataclass
class BatchItem:
    """Конфигурация в общей переиндексации: задача уже создана (pending), файл сохранён."""
    job_id: str
    config_id: str
    name: str
    path: Path


ProgressFn = Callable[[int, int], Awaitable[None]]


@dataclass
class ReferenceResult:
    """Итог загрузки справочника: сколько документов в коллекции и что показать в статусе."""
    documents: int
    label: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ReferenceTask:
    """Загрузка справочника (справка платформы, БСП, v8std, паттерны) под тем же замком и теми же
    статусами, что и индексация конфигурации.

    Что именно делать, знают references.py: `run` индексирует и возвращает итог, `discard` убирает
    данные справочника (частичные после сбоя или все — по запросу пользователя), `cleanup_files`
    удаляет загруженные файлы. `replaced` выставляет `run`, когда прежние данные уже заменены:
    до этого сбой оставляет прежний справочник нетронутым."""
    kind: str
    title: str
    uploaded_by: str
    source_name: Optional[str]
    source_size: Optional[int]
    run: Optional[Callable[[ProgressFn], Awaitable[ReferenceResult]]] = None
    discard: Optional[Callable[[], Awaitable[None]]] = None
    cleanup_files: Callable[[], None] = lambda: None
    replaced: bool = False


@dataclass
class ActiveJob:
    job_id: str
    config_id: str
    config_name: str
    processed: int = 0
    total: int = 0
    cancel_requested: bool = False
    task: Optional["asyncio.Task[None]"] = field(default=None, repr=False)
    reference_kind: Optional[str] = None   # задача загрузки справочника, а не конфигурации
    cancel_hook: Optional[Callable[[], None]] = field(default=None, repr=False)   # прерывает работу задачи

    @property
    def percent(self) -> int:
        return int(self.processed * 100 / self.total) if self.total > 0 else 0


def group_relations_by_object(relations: List[MetadataRelation]) -> Dict[str, List[MetadataRelation]]:
    """Связи по именам объектов: связь попадает и к источнику, и к цели (как в воркере)."""
    grouped: Dict[str, List[MetadataRelation]] = {}
    for rel in relations:
        if not rel.source_object or not rel.target_object or not rel.relation_type:
            logger.warning("Связь пропущена: нет source_object/target_object/relation_type")
            continue
        grouped.setdefault(rel.source_object, []).append(rel)
        grouped.setdefault(rel.target_object, []).append(rel)
    return grouped


def batch_relations(batch: List[MetadataObject], grouped: Dict[str, List[MetadataRelation]]) -> List[MetadataRelation]:
    """Связи объектов батча без дублей."""
    unique: Dict[tuple, MetadataRelation] = {}
    for obj in batch:
        for rel in grouped.get(obj.full_name, ()):
            unique[(rel.source_object, rel.target_object, rel.relation_type)] = rel
    return list(unique.values())


class IndexingService:
    def __init__(
        self,
        db: DatabaseClient,
        indexer: HybridIndexer,
        parser: ConfigParser,
        workspace_id: str,
        uploads_dir: Path,
        keep_uploads: bool,
        parsing_timeout: int,
        batch_size: int = 100,
    ):
        self.db = db
        self.indexer = indexer
        self.parser = parser
        self.workspace_id = workspace_id
        self.uploads_dir = uploads_dir
        self.keep_uploads = keep_uploads
        self.parsing_timeout = parsing_timeout
        self.batch_size = batch_size
        self._lock = asyncio.Lock()
        self.active: Optional[ActiveJob] = None

    # ------------------------------------------------------------------
    # Запуск при старте сервиса
    # ------------------------------------------------------------------
    async def recover_after_restart(self) -> int:
        """Задачи в статусе pending/processing не могут выполняться после рестарта — помечаются failed.
        Заменяет cron cleanup-stuck-jobs из OneMCP."""
        count = await self.db.fail_stale_jobs(STALE_JOB_REASON)
        if count:
            logger.warning("Задач индексации помечено failed после рестарта: %d", count)
        return count

    # ------------------------------------------------------------------
    # Занятость
    # ------------------------------------------------------------------
    def busy_message(self) -> Optional[str]:
        """Текст 409, если индексация идёт, иначе None."""
        if not self._lock.locked():
            return None
        a = self.active
        if a is None:
            return "идёт индексация"
        return f"идёт индексация {a.config_name} ({a.percent} %)"

    async def reserve(self, config_name: str) -> None:
        """Занимает единственный слот индексации. IndexingBusy, если он занят.
        До start() в active лежит заглушка с именем: так 409 называет конфигурацию и во время приёма файла.

        Между проверкой и захватом нет точек переключения (Lock свободен — acquire
        возвращается сразу), поэтому два запроса не пройдут одновременно.
        """
        message = self.busy_message()
        if message is not None:
            raise IndexingBusy(message)
        await self._lock.acquire()
        self.active = ActiveJob(job_id="", config_id="", config_name=config_name)

    def release(self) -> None:
        """Освобождает слот, если запуск задачи не состоялся."""
        if self._lock.locked():
            self.active = None
            self._lock.release()

    def start(self, job_id: str, config_id: str, config_name: str, file_path: Path) -> ActiveJob:
        """Запускает фоновую задачу. Слот должен быть занят через reserve()."""
        active = ActiveJob(job_id=job_id, config_id=config_id, config_name=config_name)
        self.active = active
        active.task = asyncio.create_task(self._run(active, file_path), name=f"indexing-{job_id}")
        return active

    def start_reference(self, job_id: str, task: ReferenceTask) -> ActiveJob:
        """Запускает загрузку справочника фоновой задачей. Слот должен быть занят через reserve()."""
        active = ActiveJob(job_id=job_id, config_id="", config_name=task.title, reference_kind=task.kind)
        self.active = active
        active.task = asyncio.create_task(self._run_reference(active, task), name=f"reference-{task.kind}-{job_id}")
        return active

    def stored_file(self, config_id: str) -> Optional[Path]:
        """Сохранённая выгрузка конфигурации (KEEP_UPLOADS=true) или None."""
        config_dir = self.config_dir(config_id)
        if not config_dir.is_dir():
            return None
        candidates = sorted(p for p in config_dir.iterdir() if p.is_file() and p.suffix.lower() in STORED_SUFFIXES)
        return candidates[0] if candidates else None

    def start_many(self, items: List["BatchItem"]) -> None:
        """Переиндексация нескольких конфигураций подряд одной задачей. Слот должен быть занят через reserve()."""
        task = asyncio.create_task(self._run_many(items), name="reindex-all")
        self.active = ActiveJob(job_id="", config_id="", config_name="переиндексация всех конфигураций", task=task)

    async def _run_many(self, items: List["BatchItem"]) -> None:
        """Конфигурации по очереди, по одной (эмбеддинги на CPU — узкое место). Отмена текущей задачи
        останавливает всю переиндексацию: оставшиеся задачи помечаются cancelled."""
        task = asyncio.current_task()
        started = 0
        try:
            for item in items:
                started += 1
                active = ActiveJob(job_id=item.job_id, config_id=item.config_id, config_name=item.name, task=task)
                self.active = active
                await self._execute(active, item.path)
                if active.cancel_requested:
                    break
        finally:
            for item in items[started:]:
                try:
                    await self.db.finish_job(item.job_id, "cancelled", CANCELLED_REASON)
                except Exception as e:
                    logger.error("Не удалось пометить задачу %s отменённой: %s", item.job_id, e)
            self.active = None
            self.release()

    def request_cancel(self, job_id: str) -> bool:
        """Ставит флаг отмены; проверяется между батчами. False — это не текущая задача."""
        if self.active and self.active.job_id == job_id:
            self.active.cancel_requested = True
            if self.active.cancel_hook:
                self.active.cancel_hook()   # справочник: индексатор не проверяет флаг, его работу прерываем сразу
            return True
        return False

    async def wait_idle(self) -> None:
        """Дожидается окончания текущей задачи (для тестов и остановки сервиса)."""
        if self.active and self.active.task:
            await asyncio.shield(self.active.task)

    async def shutdown(self) -> None:
        """Остановка сервиса: задача отменяется, ниже по стеку она пометит job failed."""
        if self.active and self.active.task and not self.active.task.done():
            self.active.task.cancel()
            try:
                await self.active.task
            except asyncio.CancelledError:
                pass

    # ------------------------------------------------------------------
    # Файлы
    # ------------------------------------------------------------------
    def config_dir(self, config_id: str) -> Path:
        return self.uploads_dir / config_id

    def remove_config_files(self, config_id: str) -> None:
        shutil.rmtree(self.config_dir(config_id), ignore_errors=True)

    # ------------------------------------------------------------------
    # Данные конфигурации
    # ------------------------------------------------------------------
    async def purge_config_data(self, config_id: str) -> None:
        """Удаляет данные индексации конфигурации из Qdrant и PostgreSQL. Ошибка Qdrant только
        логируется (коллекции может не быть при первой индексации); ошибка PostgreSQL пробрасывается."""
        try:
            await self.indexer.delete_configuration(team_id=self.workspace_id, config_id=config_id)
        except Exception as e:
            logger.warning("Не удалось удалить точки конфигурации %s из Qdrant: %s", config_id, e)
        await self.db.delete_metadata_rows(config_id)

    # ------------------------------------------------------------------
    # Задача
    # ------------------------------------------------------------------
    async def _run(self, active: ActiveJob, file_path: Path) -> None:
        try:
            await self._execute(active, file_path)
        finally:
            self.active = None
            self.release()

    async def _execute(self, active: ActiveJob, file_path: Path) -> None:
        """Индексация одной конфигурации. Слот не освобождает: это делает вызывающий (_run, _run_many)."""
        job_id, config_id = active.job_id, active.config_id
        data_touched = False
        try:
            await self.db.mark_job_processing(job_id)
            logger.info("Индексация %s (job %s): парсинг %s", active.config_name, job_id, file_path)

            objects, relations, file_size = await self._parse(file_path)
            if not objects:
                raise RuntimeError(
                    "Парсер не нашёл объектов метаданных в файле. Проверьте формат: ожидается "
                    "текстовая выгрузка конфигурации (.txt) или ZIP с .txt внутри."
                )
            active.total = len(objects)
            await self.db.update_indexing_progress(job_id, 0, active.total)
            self._check_cancel(active)

            # Старые данные конфигурации удаляются перед переиндексацией, чтобы не дублировать
            data_touched = True
            await self.purge_config_data(config_id)

            grouped = group_relations_by_object(relations)
            total_batches = (len(objects) + self.batch_size - 1) // self.batch_size
            logger.info("Индексация %d объектов батчами по %d", len(objects), self.batch_size)

            indexed = 0      # проиндексировано документов (объекты, реквизиты, формы и т.д.)
            processed = 0    # обработано объектов метаданных — по ним считается прогресс
            collection_name = self.indexer.get_collection_name(self.workspace_id)
            for batch_index in range(total_batches):
                self._check_cancel(active)
                batch = objects[batch_index * self.batch_size:(batch_index + 1) * self.batch_size]
                batch_rels = batch_relations(batch, grouped)
                logger.info(
                    "Батч %d/%d: %d объектов, %d связей", batch_index + 1, total_batches, len(batch), len(batch_rels)
                )
                result = await self.indexer.index_configuration_detailed(
                    team_id=self.workspace_id,
                    config_id=config_id,
                    config_name=active.config_name,
                    metadata_objects=batch,
                    db_pool=self.db.pool,
                    relations=batch_rels or None,
                )
                indexed += result.indexed_count
                processed += len(batch)
                collection_name = result.collection_name or collection_name
                active.processed = processed
                await self.db.update_indexing_progress(job_id, processed, active.total)

            # objects_count — число объектов метаданных (так его показывают list_configurations
            # и ресурсы MCP); число документов в Qdrant (объекты + реквизиты, формы и т.д.) — только в лог
            await self.db.update_indexing_progress(job_id, processed, active.total)
            await self.db.update_configuration_indexed(config_id, len(objects), collection_name, file_size)
            await self.db.finish_job(job_id, "completed")
            logger.info(
                "Индексация %s завершена: %d объектов метаданных, %d документов в индексе",
                active.config_name, len(objects), indexed,
            )

            if not self.keep_uploads:
                self.remove_config_files(config_id)
        except IndexingCancelled:
            logger.info("Индексация %s отменена пользователем", active.config_name)
            await self._finish_unsuccessfully(active, "cancelled", CANCELLED_REASON, data_touched)
        except asyncio.CancelledError:
            # остановка сервиса посреди индексации
            await self._finish_unsuccessfully(active, "failed", "Индексация прервана остановкой сервиса", data_touched)
            raise
        except Exception as e:
            logger.error("Ошибка индексации %s: %s", active.config_name, e, exc_info=True)
            await self._finish_unsuccessfully(active, "failed", str(e) or type(e).__name__, data_touched)

    async def _run_reference(self, active: ActiveJob, task: ReferenceTask) -> None:
        try:
            await self._execute_reference(active, task)
        finally:
            task.cleanup_files()
            self.active = None
            self.release()

    async def _execute_reference(self, active: ActiveJob, task: ReferenceTask) -> None:
        """Загрузка справочника. Слот не освобождает: это делает _run_reference."""
        job_id = active.job_id
        try:
            await self.db.mark_job_processing(job_id)
            logger.info("Загрузка справочника %s (job %s) от %s", task.kind, job_id, task.uploaded_by)

            async def report(done: int, total: int) -> None:
                active.processed, active.total = done, total
                await self.db.update_indexing_progress(job_id, done, total)

            work = asyncio.ensure_future(task.run(report))
            active.cancel_hook = work.cancel
            try:
                result = await work
            except asyncio.CancelledError:
                if active.cancel_requested:
                    raise IndexingCancelled() from None
                raise   # остановка сервиса

            await self.db.save_reference_source(
                kind=task.kind, source_name=task.source_name, source_size_bytes=task.source_size,
                label=result.label, documents_count=result.documents, details=result.details,
                uploaded_by=task.uploaded_by,
            )
            await self.db.update_indexing_progress(job_id, result.documents, result.documents)
            await self.db.finish_job(job_id, "completed")
            logger.info("Справочник %s загружен: %d документов", task.kind, result.documents)
        except IndexingCancelled:
            logger.info("Загрузка справочника %s отменена пользователем", task.kind)
            await self._finish_reference_unsuccessfully(task, job_id, "cancelled", CANCELLED_REASON)
        except asyncio.CancelledError:
            await self._finish_reference_unsuccessfully(
                task, job_id, "failed", "Загрузка прервана остановкой сервиса")
            raise
        except Exception as e:
            logger.error("Ошибка загрузки справочника %s: %s", task.kind, e, exc_info=True)
            await self._finish_reference_unsuccessfully(task, job_id, "failed", str(e) or type(e).__name__)

    async def _finish_reference_unsuccessfully(self, task: ReferenceTask, job_id: str, status: str, message: str):
        """Прежние данные справочника уже заменены — остаток от неудачной загрузки убирается (прежнего
        справочника уже нет). Если замена не начиналась, прежний справочник остаётся рабочим."""
        if task.replaced and task.discard:
            try:
                await task.discard()
                message += ". Прежний справочник уже заменён: загрузите его заново"
            except Exception as e:
                logger.error("Не удалось убрать частичные данные справочника %s: %s", task.kind, e)
        try:
            await self.db.finish_job(job_id, status, message)
        except Exception as e:
            logger.error("Не удалось записать статус %s задачи %s: %s", status, job_id, e)

    @staticmethod
    def _check_cancel(active: ActiveJob) -> None:
        if active.cancel_requested:
            raise IndexingCancelled()

    async def _finish_unsuccessfully(self, active: ActiveJob, status: str, message: str, data_touched: bool) -> None:
        """Статус задачи и уборка частично проиндексированных данных.
        Исходный файл остаётся: его можно переиндексировать (или удалить вместе с конфигурацией)."""
        try:
            if data_touched:
                await self.purge_config_data(active.config_id)
        except Exception as e:
            logger.error("Не удалось убрать частичные данные %s: %s", active.config_id, e)
        try:
            await self.db.finish_job(active.job_id, status, message)
        except Exception as e:
            logger.error("Не удалось записать статус %s задачи %s: %s", status, active.job_id, e)

    async def _parse(self, file_path: Path):
        """Парсинг в потоке (ZIP распаковывается, объекты и связи возвращаются как модели)."""
        file_size = os.path.getsize(file_path)

        def work():
            source_path, extract_dir = prepare_source_file(str(file_path))
            try:
                _info, objects, relations, _subsystems = self.parser.parse_file(source_path)
                return objects, relations
            finally:
                if extract_dir:
                    shutil.rmtree(extract_dir, ignore_errors=True)

        try:
            objects, relations = await asyncio.wait_for(asyncio.to_thread(work), timeout=self.parsing_timeout)
        except asyncio.TimeoutError:
            raise RuntimeError(f"Парсинг не завершился за {self.parsing_timeout} с") from None
        logger.info("Парсинг завершён: %d объектов, %d связей", len(objects), len(relations))
        return objects, relations, file_size
