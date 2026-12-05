"""
Раннер SQL-миграций (PLAN.md, п. 4.6): владелец схемы БД — indexing_api.

Файлы `migrations/*.sql` применяются по имени по порядку. Применённые записываются в
`schema_migrations(migration_name, applied_at)`. Параллельный запуск (два контейнера,
рестарт) защищён `pg_advisory_lock`; каждая миграция идёт в своей транзакции вместе
с записью о применении.
"""

import logging
from pathlib import Path
from typing import List

import asyncpg

logger = logging.getLogger(__name__)

# Произвольная константа для pg_advisory_lock (ASCII "onemcpmg")
MIGRATION_LOCK_KEY = 0x6F6E656D63706D67

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    migration_name VARCHAR(255) PRIMARY KEY,
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


def list_migration_files(migrations_dir: Path) -> List[Path]:
    """SQL-файлы каталога в порядке применения (по имени)."""
    if not migrations_dir.is_dir():
        raise RuntimeError(f"Каталог миграций не найден: {migrations_dir}")
    files = sorted(migrations_dir.glob("*.sql"), key=lambda p: p.name)
    if not files:
        raise RuntimeError(f"В каталоге миграций нет .sql файлов: {migrations_dir}")
    return files


async def apply_migrations(database_url: str, migrations_dir: Path) -> List[str]:
    """Применяет непримённые миграции. Возвращает имена применённых в этом запуске.

    Ошибка в миграции откатывает её транзакцию и пробрасывается: сервис не должен
    стартовать на частично применённой схеме.
    """
    files = list_migration_files(migrations_dir)
    conn = await asyncpg.connect(database_url)
    applied_now: List[str] = []
    try:
        await conn.execute("SELECT pg_advisory_lock($1)", MIGRATION_LOCK_KEY)
        try:
            await conn.execute(_CREATE_TABLE_SQL)
            done = {r["migration_name"] for r in await conn.fetch("SELECT migration_name FROM schema_migrations")}
            for path in files:
                if path.name in done:
                    continue
                logger.info("Применяется миграция %s", path.name)
                sql = path.read_text(encoding="utf-8")
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute("INSERT INTO schema_migrations (migration_name) VALUES ($1)", path.name)
                applied_now.append(path.name)
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", MIGRATION_LOCK_KEY)
    finally:
        await conn.close()
    if applied_now:
        logger.info("Применено миграций: %d (%s)", len(applied_now), ", ".join(applied_now))
    else:
        logger.info("Схема БД актуальна, новых миграций нет")
    return applied_now
