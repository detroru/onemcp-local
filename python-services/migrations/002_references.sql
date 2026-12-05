-- 002_references.sql: справочники (справка платформы, БСП, стандарты v8std, паттерны кода) — этап 4.
--
-- 1. reference_sources: что и когда загружено в каждый справочник (одна строка на справочник;
--    повторная загрузка заменяет строку). Данные самих справочников лежат в коллекциях Qdrant,
--    а модель эмбеддингов — в метаданных коллекций (этап 3); здесь только то, чего в Qdrant нет:
--    дата, имя файла, кто загрузил.
-- 2. indexing_jobs: задача индексации справочника не принадлежит конфигурации, поэтому config_id
--    становится необязательным, а справочник указывается в reference_kind. Статусы и механизм
--    (одна индексация за раз, отмена, перевод processing -> failed при старте) общие.

CREATE TABLE "reference_sources" (
    "kind" TEXT NOT NULL,
    "source_name" TEXT,
    "source_size_bytes" BIGINT,
    "label" TEXT,
    "documents_count" INTEGER NOT NULL DEFAULT 0,
    "details" JSONB NOT NULL DEFAULT '{}'::jsonb,
    "uploaded_by" TEXT,
    "loaded_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "reference_sources_pkey" PRIMARY KEY ("kind"),
    CONSTRAINT "reference_sources_kind_check"
        CHECK ("kind" IN ('platform_docs', 'bsp_docs', 'v8std_docs', 'code_patterns'))
);

ALTER TABLE "indexing_jobs" ALTER COLUMN "config_id" DROP NOT NULL;
ALTER TABLE "indexing_jobs" ADD COLUMN "reference_kind" TEXT;
ALTER TABLE "indexing_jobs" ADD CONSTRAINT "indexing_jobs_owner_check"
    CHECK ("config_id" IS NOT NULL OR "reference_kind" IS NOT NULL);
CREATE INDEX "indexing_jobs_reference_kind_idx" ON "indexing_jobs"("reference_kind", "created_at");
