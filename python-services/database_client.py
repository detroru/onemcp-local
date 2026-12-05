"""
Клиент PostgreSQL для indexing_api: конфигурации и задачи индексации.

Схема принадлежит indexing_api (migrations/001_init.sql). «Кто загрузил» хранится
именем токена в configurations.uploaded_by.
"""

import json
import logging
import uuid
from typing import Any, Dict, List, Optional

import asyncpg

logger = logging.getLogger(__name__)

# Статусы задач, в которых индексация «в работе»: после перезапуска сервиса они уже не выполняются
ACTIVE_JOB_STATUSES = ("pending", "processing")

_CONFIG_SELECT = """
    SELECT c.id, c.team_id, c.uploaded_by, c.name, c.display_name, c.version, c.vendor,
           c.is_extension, c.file_size_bytes, c.objects_count, c.indexed_at,
           c.qdrant_collection_name, c.created_at, c.updated_at,
           j.id AS job_id, j.status AS job_status, j.documents_processed AS job_documents_processed,
           j.total_documents AS job_total_documents, j.error_message AS job_error_message,
           j.created_at AS job_created_at, j.completed_at AS job_completed_at
    FROM configurations c
    LEFT JOIN LATERAL (
        SELECT * FROM indexing_jobs WHERE config_id = c.id ORDER BY created_at DESC LIMIT 1
    ) j ON TRUE
"""


class ConfigurationExists(Exception):
    """Конфигурация с таким именем уже есть."""


class DatabaseClient:
    """Асинхронный клиент для работы с PostgreSQL"""

    def __init__(self, database_url: str):
        self.database_url = database_url
        self.pool: Optional[asyncpg.Pool] = None

    async def connect(self):
        """Создание пула подключений"""
        try:
            self.pool = await asyncpg.create_pool(
                self.database_url, min_size=2, max_size=20, command_timeout=60
            )
            logger.info("✅ PostgreSQL pool created successfully")
        except Exception as e:
            logger.error(f"❌ Failed to create PostgreSQL pool: {e}")
            raise

    async def close(self):
        """Закрытие пула подключений"""
        if self.pool:
            await self.pool.close()
            logger.info("👋 PostgreSQL pool closed")

    # ==============================================
    # CONFIGURATIONS
    # ==============================================
    async def create_configuration(
        self,
        config_id: str,
        team_id: str,
        uploaded_by: str,
        name: str,
        display_name: Optional[str],
        version: Optional[str],
        is_extension: bool,
        qdrant_collection_name: str,
    ) -> Dict[str, Any]:
        """Создание записи конфигурации. ConfigurationExists, если имя занято."""
        try:
            async with self.pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    INSERT INTO configurations (
                        id, team_id, uploaded_by, name, display_name, version,
                        is_extension, qdrant_collection_name
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                    RETURNING id, team_id, name, display_name, created_at
                    """,
                    config_id, team_id, uploaded_by, name, display_name, version,
                    is_extension, qdrant_collection_name,
                )
        except asyncpg.UniqueViolationError as e:
            raise ConfigurationExists(name) from e
        return dict(row)

    async def get_configuration(self, config_id: str, team_id: str) -> Optional[Dict[str, Any]]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(_CONFIG_SELECT + " WHERE c.id = $1 AND c.team_id = $2", config_id, team_id)
        return dict(row) if row else None

    async def list_configurations(self, team_id: str) -> List[Dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(_CONFIG_SELECT + " WHERE c.team_id = $1 ORDER BY c.created_at DESC", team_id)
        return [dict(r) for r in rows]

    async def update_configuration_indexed(
        self, config_id: str, objects_count: int, collection_name: str, file_size_bytes: Optional[int]
    ):
        """Итог успешной индексации конфигурации"""
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE configurations
                SET indexed_at = NOW(), objects_count = $2, qdrant_collection_name = $3,
                    file_size_bytes = COALESCE($4, file_size_bytes), updated_at = NOW()
                WHERE id = $1
                """,
                config_id, objects_count, collection_name, file_size_bytes,
            )

    async def mark_configuration_unindexed(self, config_id: str):
        """Данных конфигурации нет в векторном индексе (коллекция пересоздана под другую модель):
        снимается отметка индексации, пока конфигурацию не загрузят заново."""
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE configurations SET indexed_at = NULL, objects_count = NULL, updated_at = NOW() WHERE id = $1",
                config_id,
            )

    async def delete_configuration_rows(self, config_id: str):
        """Удаляет конфигурацию; задачи, метаданные и связи уходят каскадом (ON DELETE CASCADE)."""
        async with self.pool.acquire() as conn:
            await conn.execute("DELETE FROM configurations WHERE id = $1", config_id)

    async def delete_metadata_rows(self, config_id: str):
        """Удаляет данные индексации конфигурации (метаданные, детали, связи), саму конфигурацию оставляет."""
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM metadata_details WHERE config_id = $1", config_id)
                await conn.execute("DELETE FROM metadata_objects WHERE config_id = $1", config_id)
                await conn.execute("DELETE FROM metadata_relations WHERE config_id = $1", config_id)

    # ==============================================
    # INDEXING JOBS
    # ==============================================
    async def create_indexing_job(self, config_id: str) -> str:
        """Создание задачи индексации (status=pending), возвращает id"""
        job_id = str(uuid.uuid4())
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO indexing_jobs (id, config_id, status) VALUES ($1, $2, 'pending')",
                job_id, config_id,
            )
        return job_id

    async def create_reference_job(self, reference_kind: str) -> str:
        """Задача индексации справочника (status=pending), возвращает id"""
        job_id = str(uuid.uuid4())
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO indexing_jobs (id, config_id, reference_kind, status) VALUES ($1, NULL, $2, 'pending')",
                job_id, reference_kind,
            )
        return job_id

    async def last_reference_jobs(self) -> Dict[str, Dict[str, Any]]:
        """Последняя задача по каждому справочнику: {kind: строка indexing_jobs}."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT DISTINCT ON (reference_kind) *
                FROM indexing_jobs
                WHERE reference_kind IS NOT NULL
                ORDER BY reference_kind, created_at DESC
                """
            )
        return {r["reference_kind"]: dict(r) for r in rows}

    # ==============================================
    # REFERENCES (справочники)
    # ==============================================
    async def save_reference_source(
        self,
        kind: str,
        source_name: Optional[str],
        source_size_bytes: Optional[int],
        label: Optional[str],
        documents_count: int,
        details: Dict[str, Any],
        uploaded_by: Optional[str],
    ):
        """Запись о загруженном справочнике; повторная загрузка заменяет прежнюю."""
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO reference_sources
                    (kind, source_name, source_size_bytes, label, documents_count, details, uploaded_by, loaded_at)
                VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, NOW())
                ON CONFLICT (kind) DO UPDATE SET
                    source_name = EXCLUDED.source_name, source_size_bytes = EXCLUDED.source_size_bytes,
                    label = EXCLUDED.label, documents_count = EXCLUDED.documents_count,
                    details = EXCLUDED.details, uploaded_by = EXCLUDED.uploaded_by, loaded_at = NOW()
                """,
                kind, source_name, source_size_bytes, label, documents_count,
                json.dumps(details, ensure_ascii=False), uploaded_by,
            )

    async def list_reference_sources(self) -> Dict[str, Dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM reference_sources")
        result = {}
        for r in rows:
            row = dict(r)
            if isinstance(row.get("details"), str):
                row["details"] = json.loads(row["details"])
            result[row["kind"]] = row
        return result

    async def delete_reference_source(self, kind: str):
        async with self.pool.acquire() as conn:
            await conn.execute("DELETE FROM reference_sources WHERE kind = $1", kind)

    async def replace_code_patterns(self, metadata: Dict[str, Any], patterns: Dict[str, Dict[str, Any]],
                                    uploaded_by: str, file_size_bytes: int):
        """Паттерны кода в PostgreSQL (их читает get_1c_code_pattern): прежний набор заменяется целиком, в одной транзакции."""
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM code_patterns")
                await conn.execute("DELETE FROM code_pattern_metadata")
                await conn.execute(
                    """
                    INSERT INTO code_pattern_metadata
                        (id, generated_at, total_patterns, generator, source, description, uploaded_by, file_size_bytes)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                    """,
                    str(uuid.uuid4()), metadata["generated_at"], len(patterns), metadata["generator"],
                    metadata["source"], metadata["description"], uploaded_by, file_size_bytes,
                )
                for task_type, p in patterns.items():
                    await conn.execute(
                        """
                        INSERT INTO code_patterns
                            (id, task_type, title, when_to_use, skeleton, example, key_points, common_mistakes,
                             related_patterns, api_calls, module_type, module_path, full_json, uploaded_by, indexed_at)
                        VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8::jsonb, $9::jsonb, $10::jsonb, $11, $12,
                                $13::jsonb, $14, NOW())
                        """,
                        str(uuid.uuid4()), task_type, p["title"], p["when_to_use"], p["skeleton"], p["example"],
                        json.dumps(p["key_points"], ensure_ascii=False),
                        json.dumps(p["common_mistakes"], ensure_ascii=False),
                        json.dumps(p["related_patterns"], ensure_ascii=False),
                        json.dumps(p["api_calls"], ensure_ascii=False),
                        p["module_type"], p["module_path"], json.dumps(p, ensure_ascii=False), uploaded_by,
                    )

    async def clear_code_patterns(self):
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM code_patterns")
                await conn.execute("DELETE FROM code_pattern_metadata")

    async def count_code_patterns(self) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval("SELECT COUNT(*) FROM code_patterns")

    async def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM indexing_jobs WHERE id = $1", job_id)
        return dict(row) if row else None

    async def mark_job_processing(self, job_id: str):
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE indexing_jobs SET status = 'processing', started_at = NOW() WHERE id = $1", job_id
            )

    async def update_indexing_progress(self, job_id: str, documents_processed: int, total_documents: int):
        """Обновление прогресса задачи индексации"""
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE indexing_jobs SET documents_processed = $2, total_documents = $3 WHERE id = $1",
                job_id, documents_processed, total_documents,
            )

    async def finish_job(self, job_id: str, status: str, error_message: Optional[str] = None):
        """Завершение задачи: completed, failed или cancelled"""
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE indexing_jobs SET status = $2, error_message = $3, completed_at = NOW() WHERE id = $1",
                job_id, status, error_message,
            )

    async def fail_stale_jobs(self, reason: str) -> int:
        """Задачи «в работе» после перезапуска сервиса помечаются failed. Возвращает их число."""
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE indexing_jobs
                SET status = 'failed', error_message = $1, completed_at = NOW()
                WHERE status = ANY($2::text[])
                """,
                reason, list(ACTIVE_JOB_STATUSES),
            )
        # result вида "UPDATE 3"
        return int(result.split()[-1])


async def get_database_client(database_url: Optional[str] = None) -> DatabaseClient:
    """Фабрика клиента БД (если URL не указан, берётся DATABASE_URL)"""
    import os

    database_url = database_url or os.getenv("DATABASE_URL")
    if not database_url:
        raise ValueError("DATABASE_URL not provided")
    client = DatabaseClient(database_url)
    await client.connect()
    return client
