"""CLI для индексации стандартов v8std.ru в Qdrant.

Использование внутри контейнера onemcp-indexing:

    python -m v8std_docs.reindex
    python -m v8std_docs.reindex --source https://v8std.ru/ai/pages.jsonl
    python -m v8std_docs.reindex --file /tmp/pages.jsonl --no-recreate
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import tempfile
from pathlib import Path

from common.embedding import fetch_embedding_info
from v8std_docs.v8std_indexer import DEFAULT_PAGES_URL, V8StdDocumentationIndexer

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("v8std.reindex")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Reindex v8std.ru standards into Qdrant")
    parser.add_argument(
        "--source",
        default=DEFAULT_PAGES_URL,
        help="URL pages.jsonl на v8std.ru (по умолчанию: %(default)s)",
    )
    parser.add_argument(
        "--file",
        type=Path,
        default=None,
        help="Локальный путь к pages.jsonl (если задан, --source игнорируется)",
    )
    parser.add_argument(
        "--qdrant-url",
        default=os.getenv("QDRANT_URL", "http://qdrant:6333"),
    )
    parser.add_argument(
        "--embedding-url",
        default=os.getenv("EMBEDDING_SERVICE_URL", "http://embedding_service:8000"),
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=32,
    )
    parser.add_argument(
        "--no-recreate",
        action="store_true",
        help="Не пересоздавать коллекцию (по умолчанию пересоздаётся)",
    )
    parser.add_argument(
        "--no-chunking",
        action="store_true",
        help="Отключить чанкинг по предложениям (Chonkie)",
    )
    return parser.parse_args()


async def main() -> int:
    args = parse_args()

    # Размер вектора и модель — из GET /health embedding_service
    embedding_info = await fetch_embedding_info(args.embedding_url)

    indexer = V8StdDocumentationIndexer(
        qdrant_url=args.qdrant_url,
        embedding_service_url=args.embedding_url,
        embedding_info=embedding_info,
        use_sentence_chunking=not args.no_chunking,
    )

    tmp_file: Path | None = None
    try:
        if args.file:
            jsonl_path = args.file
            if not jsonl_path.is_file():
                logger.error(f"Файл не найден: {jsonl_path}")
                return 2
        else:
            tmp_handle, tmp_name = tempfile.mkstemp(prefix="v8std_pages_", suffix=".jsonl")
            os.close(tmp_handle)
            tmp_file = Path(tmp_name)
            V8StdDocumentationIndexer._download_jsonl(args.source, tmp_file)
            jsonl_path = tmp_file

        result = await indexer.index_pages_jsonl(
            jsonl_path=jsonl_path,
            batch_size=args.batch_size,
            recreate=not args.no_recreate,
        )
        logger.info(f"🎉 Индексация завершена: {result}")
        return 0
    finally:
        await indexer.close()
        if tmp_file and tmp_file.exists():
            try:
                tmp_file.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
