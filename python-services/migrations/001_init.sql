-- 001_init.sql: начальная схема OneMCP Local.
--
-- Получена один раз командой `prisma migrate diff --from-empty --to-schema <урезанная schema.prisma> --script`
-- (Prisma 7.10.1) из схемы закрытого OneMCP, оставлены только таблицы, которые читает и пишет Python-код.
-- Дальше Prisma не используется: владелец схемы — indexing_api (раннер миграций, см. indexing_api/migrations.py).
--
-- Отличия от схемы OneMCP: нет teams/users и внешних ключей на них; team_id — обычная колонка
-- (значение WORKSPACE_ID); «кто загрузил» хранится именем токена в колонках uploaded_by (text);
-- убраны поля, нужные только коммерции (лимиты, токены эмбеддингов, s3_key).
-- Блок «Индексы, которые Prisma не выражает» перенесён вручную из миграции 20251206_add_metadata_tables.

-- CreateTable
CREATE TABLE "configurations" (
    "id" TEXT NOT NULL DEFAULT (gen_random_uuid())::text,
    "team_id" TEXT NOT NULL,
    "uploaded_by" TEXT,
    "name" TEXT NOT NULL,
    "display_name" TEXT,
    "version" TEXT,
    "version_number" INTEGER NOT NULL DEFAULT 1,
    "vendor" TEXT,
    "is_extension" BOOLEAN NOT NULL DEFAULT false,
    "parent_config_id" TEXT,
    "file_size_bytes" BIGINT,
    "objects_count" INTEGER,
    "indexed_at" TIMESTAMP(3),
    "qdrant_collection_name" TEXT,
    "created_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "configurations_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "indexing_jobs" (
    "id" TEXT NOT NULL DEFAULT (gen_random_uuid())::text,
    "config_id" TEXT NOT NULL,
    "status" TEXT NOT NULL,
    "documents_processed" INTEGER NOT NULL DEFAULT 0,
    "total_documents" INTEGER,
    "error_message" TEXT,
    "started_at" TIMESTAMP(3),
    "completed_at" TIMESTAMP(3),
    "created_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "indexing_jobs_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "metadata_relations" (
    "id" TEXT NOT NULL DEFAULT (gen_random_uuid())::text,
    "team_id" TEXT NOT NULL,
    "config_id" TEXT NOT NULL,
    "object_full_name" TEXT NOT NULL,
    "relations" JSONB NOT NULL,
    "created_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "metadata_relations_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "platform_doc_versions" (
    "id" TEXT NOT NULL DEFAULT (gen_random_uuid())::text,
    "version" TEXT NOT NULL,
    "uploaded_by" TEXT,
    "created_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "platform_doc_versions_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "platform_doc_files" (
    "id" TEXT NOT NULL DEFAULT (gen_random_uuid())::text,
    "version_id" TEXT NOT NULL,
    "file_name" TEXT NOT NULL,
    "file_size_bytes" BIGINT NOT NULL,
    "documents_count" INTEGER NOT NULL DEFAULT 0,
    "status" TEXT NOT NULL DEFAULT 'pending',
    "error_message" TEXT,
    "uploaded_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "indexed_at" TIMESTAMP(3),

    CONSTRAINT "platform_doc_files_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "bsp_doc_versions" (
    "id" TEXT NOT NULL DEFAULT (gen_random_uuid())::text,
    "version" TEXT NOT NULL,
    "uploaded_by" TEXT,
    "created_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "bsp_doc_versions_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "bsp_doc_files" (
    "id" TEXT NOT NULL DEFAULT (gen_random_uuid())::text,
    "version_id" TEXT NOT NULL,
    "file_name" TEXT NOT NULL,
    "file_size_bytes" BIGINT NOT NULL,
    "modules_count" INTEGER NOT NULL DEFAULT 0,
    "methods_count" INTEGER NOT NULL DEFAULT 0,
    "status" TEXT NOT NULL DEFAULT 'pending',
    "error_message" TEXT,
    "uploaded_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "indexed_at" TIMESTAMP(3),

    CONSTRAINT "bsp_doc_files_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "code_patterns" (
    "id" TEXT NOT NULL DEFAULT (gen_random_uuid())::text,
    "task_type" VARCHAR(255) NOT NULL,
    "title" VARCHAR(255) NOT NULL,
    "when_to_use" TEXT NOT NULL,
    "skeleton" TEXT NOT NULL,
    "example" TEXT NOT NULL,
    "key_points" JSONB NOT NULL,
    "common_mistakes" JSONB NOT NULL,
    "related_patterns" JSONB NOT NULL,
    "api_calls" JSONB NOT NULL,
    "module_type" VARCHAR(255) NOT NULL,
    "module_path" VARCHAR(255) NOT NULL,
    "full_json" JSONB NOT NULL,
    "uploaded_by" TEXT,
    "uploaded_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "indexed_at" TIMESTAMP(3),

    CONSTRAINT "code_patterns_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "code_pattern_metadata" (
    "id" TEXT NOT NULL DEFAULT (gen_random_uuid())::text,
    "generated_at" TIMESTAMP(3) NOT NULL,
    "total_patterns" INTEGER NOT NULL,
    "generator" VARCHAR(255) NOT NULL,
    "source" TEXT NOT NULL,
    "description" TEXT NOT NULL,
    "uploaded_by" TEXT,
    "uploaded_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "file_size_bytes" BIGINT NOT NULL,

    CONSTRAINT "code_pattern_metadata_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "metadata_objects" (
    "id" TEXT NOT NULL DEFAULT (gen_random_uuid())::text,
    "config_id" TEXT NOT NULL,
    "object_type" VARCHAR(100) NOT NULL,
    "object_name" VARCHAR(255) NOT NULL,
    "full_name" VARCHAR(500) NOT NULL,
    "synonym" VARCHAR(500),
    "comment" TEXT,
    "guid" VARCHAR(36),
    "uuid" VARCHAR(36),
    "subsystem_path" TEXT,
    "metadata" JSONB NOT NULL,
    "created_at" TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "metadata_objects_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "metadata_details" (
    "id" TEXT NOT NULL DEFAULT (gen_random_uuid())::text,
    "config_id" TEXT NOT NULL,
    "metadata_object_id" TEXT,
    "object_full_name" VARCHAR(500) NOT NULL,
    "entity_type" VARCHAR(100) NOT NULL,
    "entity_name" VARCHAR(255) NOT NULL,
    "parent_entity_name" VARCHAR(255),
    "metadata" JSONB NOT NULL,
    "guid" VARCHAR(36),
    "created_at" TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "metadata_details_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE INDEX "configurations_team_id_idx" ON "configurations"("team_id");

-- CreateIndex
CREATE UNIQUE INDEX "configurations_team_id_name_version_number_key" ON "configurations"("team_id", "name", "version_number");

-- CreateIndex
CREATE INDEX "indexing_jobs_config_id_idx" ON "indexing_jobs"("config_id");

-- CreateIndex
CREATE INDEX "indexing_jobs_status_idx" ON "indexing_jobs"("status");

-- CreateIndex
CREATE INDEX "metadata_relations_team_id_idx" ON "metadata_relations"("team_id");

-- CreateIndex
CREATE INDEX "metadata_relations_config_id_idx" ON "metadata_relations"("config_id");

-- CreateIndex
CREATE INDEX "metadata_relations_object_full_name_idx" ON "metadata_relations"("object_full_name");

-- CreateIndex
CREATE UNIQUE INDEX "metadata_relations_team_id_config_id_object_full_name_key" ON "metadata_relations"("team_id", "config_id", "object_full_name");

-- CreateIndex
CREATE INDEX "platform_doc_versions_version_idx" ON "platform_doc_versions"("version");

-- CreateIndex
CREATE INDEX "platform_doc_files_version_id_idx" ON "platform_doc_files"("version_id");

-- CreateIndex
CREATE INDEX "platform_doc_files_status_idx" ON "platform_doc_files"("status");

-- CreateIndex
CREATE INDEX "bsp_doc_versions_version_idx" ON "bsp_doc_versions"("version");

-- CreateIndex
CREATE INDEX "bsp_doc_files_version_id_idx" ON "bsp_doc_files"("version_id");

-- CreateIndex
CREATE INDEX "bsp_doc_files_status_idx" ON "bsp_doc_files"("status");

-- CreateIndex
CREATE UNIQUE INDEX "code_patterns_task_type_key" ON "code_patterns"("task_type");

-- CreateIndex
CREATE INDEX "idx_code_patterns_module_type" ON "code_patterns"("module_type");

-- CreateIndex
CREATE INDEX "idx_metadata_objects_config" ON "metadata_objects"("config_id");

-- CreateIndex
CREATE INDEX "idx_metadata_objects_full_name" ON "metadata_objects"("config_id", "full_name");

-- CreateIndex
CREATE INDEX "idx_metadata_objects_metadata" ON "metadata_objects" USING GIN ("metadata");

-- CreateIndex
CREATE INDEX "idx_metadata_objects_name" ON "metadata_objects"("object_name");

-- CreateIndex
CREATE INDEX "idx_metadata_objects_type" ON "metadata_objects"("object_type");

-- CreateIndex
CREATE UNIQUE INDEX "metadata_objects_config_id_full_name_key" ON "metadata_objects"("config_id", "full_name");

-- CreateIndex
CREATE INDEX "idx_metadata_details_config" ON "metadata_details"("config_id");

-- CreateIndex
CREATE INDEX "idx_metadata_details_entity_name" ON "metadata_details"("entity_name");

-- CreateIndex
CREATE INDEX "idx_metadata_details_entity_type" ON "metadata_details"("entity_type");

-- CreateIndex
CREATE INDEX "idx_metadata_details_lookup" ON "metadata_details"("config_id", "object_full_name", "entity_type", "entity_name");

-- CreateIndex
CREATE INDEX "idx_metadata_details_metadata" ON "metadata_details" USING GIN ("metadata");

-- CreateIndex
CREATE INDEX "idx_metadata_details_object" ON "metadata_details"("object_full_name");

-- CreateIndex
CREATE INDEX "idx_metadata_details_object_id" ON "metadata_details"("metadata_object_id");

-- AddForeignKey
ALTER TABLE "configurations" ADD CONSTRAINT "configurations_parent_config_id_fkey" FOREIGN KEY ("parent_config_id") REFERENCES "configurations"("id") ON DELETE SET NULL ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "indexing_jobs" ADD CONSTRAINT "indexing_jobs_config_id_fkey" FOREIGN KEY ("config_id") REFERENCES "configurations"("id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "metadata_relations" ADD CONSTRAINT "metadata_relations_config_id_fkey" FOREIGN KEY ("config_id") REFERENCES "configurations"("id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "platform_doc_files" ADD CONSTRAINT "platform_doc_files_version_id_fkey" FOREIGN KEY ("version_id") REFERENCES "platform_doc_versions"("id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "bsp_doc_files" ADD CONSTRAINT "bsp_doc_files_version_id_fkey" FOREIGN KEY ("version_id") REFERENCES "bsp_doc_versions"("id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "metadata_objects" ADD CONSTRAINT "metadata_objects_config_id_fkey" FOREIGN KEY ("config_id") REFERENCES "configurations"("id") ON DELETE CASCADE ON UPDATE NO ACTION;

-- AddForeignKey
ALTER TABLE "metadata_details" ADD CONSTRAINT "metadata_details_config_id_fkey" FOREIGN KEY ("config_id") REFERENCES "configurations"("id") ON DELETE CASCADE ON UPDATE NO ACTION;

-- AddForeignKey
ALTER TABLE "metadata_details" ADD CONSTRAINT "metadata_details_metadata_object_id_fkey" FOREIGN KEY ("metadata_object_id") REFERENCES "metadata_objects"("id") ON DELETE CASCADE ON UPDATE NO ACTION;


-- Индексы, которые Prisma не выражает (частичные и по выражению)
CREATE INDEX "idx_metadata_objects_guid" ON "metadata_objects"("guid") WHERE "guid" IS NOT NULL;
CREATE INDEX "idx_metadata_details_guid" ON "metadata_details"("guid") WHERE "guid" IS NOT NULL;
CREATE INDEX "idx_metadata_details_attribute_type" ON "metadata_details" USING GIN (("metadata"->'type_description'))
WHERE "entity_type" IN ('attribute', 'tabular_section_attribute', 'resource', 'dimension');
