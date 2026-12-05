"""Замер моделей эмбеддингов на данных 1С (PLAN.md, п. 7.6; результаты — docs/embeddings.md).

Скрипт индексирует данные настоящим кодом проекта (парсер, IndexingService, HybridIndexer,
индексаторы БСП и справки платформы, embedding_service), выполняет запросы и считает метрики:
recall@10 и MRR@10 по группам, время индексации, задержку запроса p50/p95 на CPU, пиковую RAM
embedding_service и задержку поиска во время идущей индексации.

Данные лежат вне репозитория и задаются параметрами или переменными окружения:
  EVAL_CONFIG_PATH   текстовый отчёт по конфигурации (.txt или ZIP с .txt)
  EVAL_BSP_PATH      bsp_modules_full.json
  EVAL_HBK_PATH      shcntx_ru.hbk (для разбора нужна команда 7z в PATH)
  EVAL_QUERIES_PATH  queries.jsonl: {id, group: metadata|bsp|platform, kind: name|semantic, query, expected: [...]}
Рабочие файлы (индексы, результаты) — каталог eval-data/ (в .gitignore).

Скрипт запускают из окружения проекта (qdrant-client, chonkie, fastembed, asyncpg), а embedding_service
стартует отдельным процессом из окружения с torch (--service-python). Нужны запущенные Qdrant (1.16+)
и PostgreSQL (пустая база; миграции применяются скриптом).

Примеры:
  python python-services/eval/embeddings.py check-queries
  python python-services/eval/embeddings.py run --models deepvk/USER2-base:384 --groups metadata --keep-index
  python python-services/eval/embeddings.py run --models intfloat/multilingual-e5-base deepvk/USER2-base:384
  python python-services/eval/embeddings.py concurrent --model deepvk/USER2-base:384
  python python-services/eval/embeddings.py report

Режимы поиска: «dense» (только вектор) и «hybrid» (BM25 + вектор, RRF) переключаются только у группы
метаданных: справка платформы и БСП ищутся только по вектору во всех режимах (у их индексаторов нет BM25).
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import statistics
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PYTHON_SERVICES = Path(__file__).resolve().parent.parent
REPO_ROOT = PYTHON_SERVICES.parent
sys.path.insert(0, str(PYTHON_SERVICES))

DEFAULT_WORK_DIR = REPO_ROOT / "eval-data"
GLOBAL_CONTEXT_PREFIX = "Глобальный контекст."
TOP_K = 10
GROUPS = ("metadata", "bsp", "platform")
MODES = ("dense", "hybrid")

logger = logging.getLogger("eval.embeddings")


# ---------------------------------------------------------------------------
# Параметры и вспомогательное
# ---------------------------------------------------------------------------

def parse_model_spec(spec: str) -> Tuple[str, Optional[int]]:
    """'deepvk/USER2-base:384' -> ('deepvk/USER2-base', 384); без двоеточия размер — по умолчанию модели."""
    name, _, dim = spec.partition(":")
    return name, (int(dim) if dim else None)


def run_tag(model: str, dim: Optional[int]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", model.lower()).strip("-")
    return f"{base}-d{dim}" if dim else base


def team_id_for(tag: str, salt: str = "") -> str:
    """UUID рабочей области замера. Имя коллекции берётся из первых 16 hex-символов, поэтому они зависят от tag."""
    return str(uuid.UUID(hashlib.md5(f"{salt}{tag}".encode()).hexdigest()))


def percentile(values: List[float], p: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    k = (len(ordered) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def load_queries(path: Path) -> List[Dict[str, Any]]:
    queries = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                queries.append(json.loads(line))
    return queries


def normalize_platform_name(name: str) -> str:
    """Методы глобального контекста сравниваются без префикса «Глобальный контекст.»."""
    name = name.strip()
    if name.startswith(GLOBAL_CONTEXT_PREFIX):
        name = name[len(GLOBAL_CONTEXT_PREFIX):]
    return name.lower()


def expected_keys(query: Dict[str, Any]) -> List[str]:
    """Ожидаемые ответы в форме, в которой их возвращает поиск группы (в нижнем регистре)."""
    from mcp_server.tools import normalize_object_full_name

    if query["group"] == "metadata":
        return [normalize_object_full_name(e).lower() for e in query["expected"]]
    if query["group"] == "platform":
        return [normalize_platform_name(e) for e in query["expected"]]
    return [e.lower() for e in query["expected"]]


# ---------------------------------------------------------------------------
# Метрики
# ---------------------------------------------------------------------------

def score_query(expected: List[str], ranked: List[str]) -> Tuple[float, float, Optional[int]]:
    """(recall@10, MRR@10, ранг первого найденного) для одного запроса.

    recall — доля ожидаемых ответов в первой десятке; MRR — 1/ранг первого найденного ожидаемого.
    """
    top = ranked[:TOP_K]
    found = [e for e in expected if e in top]
    recall = len(found) / len(expected) if expected else 0.0
    ranks = [top.index(e) + 1 for e in found]
    first = min(ranks) if ranks else None
    return recall, (1.0 / first if first else 0.0), first


def aggregate(per_query: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Метрики по группам и в среднем (среднее по запросам, а не по группам)."""
    out: Dict[str, Any] = {}
    for group in (*GROUPS, "all"):
        rows = [r for r in per_query if group == "all" or r["group"] == group]
        if not rows:
            continue
        out[group] = {
            "queries": len(rows),
            "recall@10": statistics.fmean(r["recall"] for r in rows),
            "mrr@10": statistics.fmean(r["mrr"] for r in rows),
        }
        for kind in ("name", "semantic"):
            kr = [r for r in rows if r["kind"] == kind]
            if kr:
                out[group][f"recall@10_{kind}"] = statistics.fmean(r["recall"] for r in kr)
                out[group][f"mrr@10_{kind}"] = statistics.fmean(r["mrr"] for r in kr)
    return out


# ---------------------------------------------------------------------------
# Процесс embedding_service и замер его памяти
# ---------------------------------------------------------------------------

class EmbeddingServiceProcess:
    """embedding_service отдельным процессом (окружение с torch); пиковая RSS — опросом ps."""

    def __init__(self, python: str, model: str, dim: Optional[int], port: int, hf_home: Optional[str], log_path: Path):
        self.python, self.model, self.dim, self.port = python, model, dim, port
        self.hf_home, self.log_path = hf_home, log_path
        self.proc: Optional[subprocess.Popen] = None
        self.peak_rss_mb = 0.0
        self.loaded_rss_mb = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self, timeout: float = 900.0) -> None:
        import httpx

        env = dict(os.environ, EMBEDDING_MODEL=self.model, DEVICE="cpu")
        env.pop("EMBEDDING_DIM", None)
        if self.dim:
            env["EMBEDDING_DIM"] = str(self.dim)
        if self.hf_home:
            env["HF_HOME"] = self.hf_home
            env["HF_HUB_OFFLINE"] = "1"  # модели скачаны заранее: замер не должен зависеть от сети
        log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            [self.python, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(PYTHON_SERVICES / "embedding_service"), env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + timeout
        while True:
            if self.proc.poll() is not None:
                raise RuntimeError(f"embedding_service завершился при старте (код {self.proc.returncode}), см. {self.log_path}")
            try:
                health = httpx.get(f"{self.url}/health", timeout=5).json()
                if health.get("status") == "ok":
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"embedding_service не поднялся за {int(timeout)} с, см. {self.log_path}")
            time.sleep(1.0)
        self.loaded_rss_mb = self._rss_mb()
        self.peak_rss_mb = self.loaded_rss_mb
        self._thread = threading.Thread(target=self._sample, daemon=True)
        self._thread.start()

    def _rss_mb(self) -> float:
        try:
            out = subprocess.run(["ps", "-o", "rss=", "-p", str(self.proc.pid)], capture_output=True, text=True)
            return int(out.stdout.strip() or 0) / 1024
        except Exception:
            return 0.0

    def _sample(self) -> None:
        while not self._stop.wait(0.25):
            self.peak_rss_mb = max(self.peak_rss_mb, self._rss_mb())

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()


# ---------------------------------------------------------------------------
# Кэш разбора: отчёт и справка разбираются один раз за запуск скрипта
# ---------------------------------------------------------------------------

class MemoParser:
    """ConfigParser с запоминанием результата: отчёт БП разбирается один раз, а не на каждую модель."""

    def __init__(self):
        from parsers.config_parser import ConfigParser

        self._parser = ConfigParser()
        self._result = None
        self.parse_seconds = 0.0

    def parse_file(self, path):
        if self._result is None:
            started = time.monotonic()
            self._result = self._parser.parse_file(path)
            self.parse_seconds = time.monotonic() - started
            logger.info("Отчёт разобран за %.1f с: %d объектов", self.parse_seconds, len(self._result[1]))
        return self._result


class MemoHbkParser:
    """HBKParser с запоминанием результата (разбор .hbk через 7z занимает ~40 с)."""

    def __init__(self, parser):
        self._parser, self._result = parser, None
        self._orig = parser.parse_hbk_file
        self.parse_seconds = 0.0
        parser.parse_hbk_file = self.parse_hbk_file

    def parse_hbk_file(self, *args, **kwargs):
        if self._result is None:
            started = time.monotonic()
            self._result = self._orig(*args, **kwargs)
            self.parse_seconds = time.monotonic() - started
            logger.info("Справка разобрана за %.1f с: %d документов", self.parse_seconds, len(self._result.documentation))
        return self._result


# ---------------------------------------------------------------------------
# Данные для проверки запросов
# ---------------------------------------------------------------------------

def load_bsp_methods(path: Path) -> set:
    data = json.load(open(path, encoding="utf-8"))
    return {f"{m['moduleName']}.{x['name']}".lower() for m in data["modules"] for x in m.get("methods", [])}


def load_config_objects(path: Path) -> set:
    from indexing_api.archive import prepare_source_file
    import shutil

    source, extract_dir = prepare_source_file(str(path))
    try:
        from parsers.config_parser import ConfigParser
        _info, objects, _rel, _sub = ConfigParser().parse_file(source)
        return {o.full_name.lower() for o in objects}
    finally:
        if extract_dir:
            shutil.rmtree(extract_dir, ignore_errors=True)


def load_platform_names(hbk_path: Path, cache: Path) -> set:
    if cache.exists():
        return set(json.load(open(cache, encoding="utf-8")))
    from platform_docs.hbk_parser import HBKParser

    docs = HBKParser().parse_hbk_file(hbk_path, version="eval").documentation
    names = sorted({normalize_platform_name(d.name) for d in docs})
    json.dump(names, open(cache, "w", encoding="utf-8"), ensure_ascii=False)
    return set(names)


def cmd_check_queries(args) -> int:
    """Проверяет, что все ожидаемые ответы реально есть в данных (в отчёте, JSON БСП и справке)."""
    queries = load_queries(Path(args.queries))
    work = Path(args.work_dir)
    work.mkdir(parents=True, exist_ok=True)
    known = {
        "metadata": load_config_objects(Path(args.config_path)),
        "bsp": load_bsp_methods(Path(args.bsp_path)),
        "platform": load_platform_names(Path(args.hbk_path), work / "platform_names.json"),
    }
    bad = 0
    counts: Dict[str, int] = {}
    ids = set()
    for q in queries:
        counts[q["group"]] = counts.get(q["group"], 0) + 1
        if q["id"] in ids:
            print(f"ДУБЛЬ id {q['id']}")
            bad += 1
        ids.add(q["id"])
        if q["kind"] not in ("name", "semantic"):
            print(f"{q['id']}: неизвестный kind {q['kind']}")
            bad += 1
        for key, original in zip(expected_keys(q), q["expected"]):
            if key not in known[q["group"]]:
                print(f"{q['id']}: «{original}» нет в данных ({q['group']})")
                bad += 1
    print(f"Запросов: {len(queries)} {counts}; проблем: {bad}")
    return 1 if bad else 0


# ---------------------------------------------------------------------------
# Один прогон: модель × размер вектора
# ---------------------------------------------------------------------------

async def delete_collections(qdrant_url: str, names: List[str]) -> None:
    from qdrant_client import QdrantClient

    client = QdrantClient(url=qdrant_url)
    for name in names:
        try:
            await asyncio.to_thread(client.delete_collection, name)
        except Exception:
            pass


async def count_points(qdrant_url: str, name: str) -> Optional[int]:
    from qdrant_client import QdrantClient

    try:
        return (await asyncio.to_thread(QdrantClient(url=qdrant_url).count, name, exact=True)).count
    except Exception:
        return None


async def index_metadata(ctx: "RunContext") -> Dict[str, Any]:
    """Индексация отчёта настоящим IndexingService (парсинг — один раз за запуск, вне замера)."""
    from indexing_api.jobs import IndexingService

    args = ctx.args
    async with ctx.db.pool.acquire() as conn:
        await conn.execute("DELETE FROM configurations WHERE team_id = $1", ctx.team_id)
    config_id = str(uuid.uuid4())
    await ctx.db.create_configuration(
        config_id=config_id, team_id=ctx.team_id, uploaded_by="eval", name="eval-config",
        display_name="eval-config", version=None, is_extension=False,
        qdrant_collection_name=ctx.hybrid.get_collection_name(ctx.team_id),
    )
    job_id = await ctx.db.create_indexing_job(config_id)
    service = IndexingService(
        db=ctx.db, indexer=ctx.hybrid, parser=ctx.memo_parser, workspace_id=ctx.team_id,
        uploads_dir=Path(args.work_dir) / "uploads-tmp", keep_uploads=True,
        parsing_timeout=3600, batch_size=100,
    )
    # разбор отчёта вне замера: время индексации — это эмбеддинги и запись в Qdrant
    await asyncio.to_thread(_prime_parser, ctx.memo_parser, Path(args.config_path))

    await service.reserve("eval-config")
    started = time.monotonic()
    service.start(job_id, config_id, "eval-config", Path(args.config_path))
    last_log = 0.0
    while service.active is not None and service.active.task is not None and not service.active.task.done():
        await asyncio.sleep(2)
        a = service.active
        if a and time.monotonic() - last_log > 30:
            last_log = time.monotonic()
            elapsed = time.monotonic() - started
            eta = (elapsed / a.processed * (a.total - a.processed)) if a.processed else float("nan")
            logger.info("  метаданные: %d/%d объектов, прошло %.0f с, осталось ~%.0f с", a.processed, a.total, elapsed, eta)
    await service.wait_idle()
    seconds = time.monotonic() - started
    job = await ctx.db.get_job(job_id)
    if job["status"] != "completed":
        raise RuntimeError(f"индексация отчёта не завершилась: {job['status']} {job['error_message']}")
    name = ctx.hybrid.get_collection_name(ctx.team_id)
    return {
        "seconds": seconds,
        "objects": job["total_documents"],
        "points": await count_points(args.qdrant_url, name),
        "collection": name,
        "parse_seconds": ctx.memo_parser.parse_seconds,
    }


def _prime_parser(memo: MemoParser, config_path: Path) -> None:
    """Разбирает отчёт заранее через ту же распаковку, что использует IndexingService."""
    from indexing_api.archive import prepare_source_file
    import shutil

    if memo._result is not None:
        return
    source, extract_dir = prepare_source_file(str(config_path))
    try:
        memo.parse_file(source)
    finally:
        if extract_dir:
            shutil.rmtree(extract_dir, ignore_errors=True)


async def index_bsp(ctx: "RunContext") -> Dict[str, Any]:
    started = time.monotonic()
    result = await ctx.bsp.index_bsp_json(Path(ctx.args.bsp_path), bsp_version="eval", batch_size=100)
    return {
        "seconds": time.monotonic() - started,
        "methods": result.get("indexed", result.get("methods_count")),
        "points": await count_points(ctx.args.qdrant_url, ctx.bsp.BSP_DOCS_COLLECTION),
        "collection": ctx.bsp.BSP_DOCS_COLLECTION,
    }


async def index_platform(ctx: "RunContext") -> Dict[str, Any]:
    # разбор .hbk (7z) — один раз за запуск и вне замера
    await asyncio.to_thread(ctx.hbk_memo.parse_hbk_file, Path(ctx.args.hbk_path), "eval")
    started = time.monotonic()
    result = await ctx.platform.index_hbk_file(Path(ctx.args.hbk_path), platform_version="eval", batch_size=100)
    return {
        "seconds": time.monotonic() - started,
        "documents": result.get("indexed"),
        "points": await count_points(ctx.args.qdrant_url, ctx.platform.PLATFORM_DOCS_COLLECTION),
        "collection": ctx.platform.PLATFORM_DOCS_COLLECTION,
        "parse_seconds": ctx.hbk_memo.parse_seconds,
    }


class RunContext:
    """Компоненты одного прогона (одна модель и размер вектора)."""

    def __init__(self, args, model: str, dim: Optional[int], service: EmbeddingServiceProcess, shared: Dict[str, Any]):
        self.args, self.model, self.dim, self.service = args, model, dim, service
        self.tag = run_tag(model, dim)
        self.team_id = team_id_for(self.tag)
        self.shared = shared
        self.memo_parser: MemoParser = shared["memo_parser"]
        self.hbk_memo: MemoHbkParser = shared["hbk_memo"]
        self.info = None
        self.db = None
        self.hybrid = self.bsp = self.platform = None

    @property
    def collections(self) -> List[str]:
        return [self.hybrid.get_collection_name(self.team_id), self.bsp.BSP_DOCS_COLLECTION,
                self.platform.PLATFORM_DOCS_COLLECTION]

    async def open(self) -> None:
        from bsp_docs.bsp_indexer import BspDocumentationIndexer
        from common.embedding import fetch_embedding_info
        from database_client import DatabaseClient
        from indexers.hybrid_indexer import HybridIndexer
        from platform_docs.platform_indexer import PlatformDocumentationIndexer

        a = self.args
        self.info = await fetch_embedding_info(self.service.url, timeout=60)
        self.db = DatabaseClient(a.database_url)
        await self.db.connect()
        self.hybrid = HybridIndexer(a.qdrant_url, self.service.url, embedding_info=self.info)
        if not self.hybrid._hybrid_enabled:
            raise RuntimeError("BM25 (fastembed) недоступен: режим «гибрид» нельзя замерить, а молчаливо подменять его нельзя")
        self.bsp = BspDocumentationIndexer(a.qdrant_url, self.service.url, embedding_info=self.info)
        self.platform = PlatformDocumentationIndexer(a.qdrant_url, self.service.url, embedding_info=self.info)
        # отдельные коллекции на прогон: модели не мешают друг другу и рабочим данным
        self.bsp.BSP_DOCS_COLLECTION = f"eval_bsp_{self.tag}"[:60]
        self.platform.PLATFORM_DOCS_COLLECTION = f"eval_platform_{self.tag}"[:60]
        attach_hbk_memo(self)

    async def close(self) -> None:
        for comp in (self.hybrid, self.bsp, self.platform):
            if comp:
                await comp.close()
        if self.db:
            await self.db.close()


def attach_hbk_memo(ctx: RunContext) -> None:
    """Подменяет разбор .hbk в индексаторе справки на запоминающий (общий для всех прогонов)."""
    # у каждого прогона свой PlatformDocumentationIndexer: перенаправляем его парсер на общий результат
    ctx.platform.hbk_parser.parse_hbk_file = ctx.hbk_memo.parse_hbk_file


async def search_group(ctx: RunContext, query: Dict[str, Any], mode: str) -> List[str]:
    """Идентификаторы результатов поиска в порядке ранга, в той же форме, что expected_keys()."""
    group, text = query["group"], query["query"]
    if group == "metadata":
        results = await ctx.hybrid.search(ctx.team_id, text, top_k=TOP_K, search_mode=mode)
        return [r["full_name"].lower() for r in results]
    if group == "bsp":
        results = await ctx.bsp.search_bsp_methods(text, limit=TOP_K)
        return [f"{r.get('module_name')}.{r.get('method_name')}".lower() for r in results]
    results = await ctx.platform.search_documentation(text, limit=TOP_K)
    return [normalize_platform_name(r.get("name") or "") for r in results]


async def run_searches(ctx: RunContext, queries: List[Dict[str, Any]], groups: List[str], modes: List[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    selected = [q for q in queries if q["group"] in groups]
    # прогрев: первые запросы к модели и Qdrant медленнее остальных
    for q in selected[:3]:
        await search_group(ctx, q, "dense")
    by_mode: Dict[str, Dict[str, Any]] = {}
    for mode in modes:
        measured: List[Dict[str, Any]] = []
        for q in selected:
            # БСП и справка ищутся только по вектору: в режиме hybrid их результаты берутся из прогона dense
            if mode == "hybrid" and q["group"] != "metadata":
                continue
            started = time.perf_counter()
            ranked = await search_group(ctx, q, mode)
            ms = (time.perf_counter() - started) * 1000
            recall, mrr, first = score_query(expected_keys(q), ranked)
            measured.append({"id": q["id"], "group": q["group"], "kind": q["kind"], "recall": recall, "mrr": mrr,
                             "rank": first, "ms": ms, "top3": ranked[:3]})
        by_mode[mode] = {"measured": measured}
    for mode, data in by_mode.items():
        rows = data["measured"]
        if mode == "hybrid" and "dense" in by_mode:
            rows = rows + [r for r in by_mode["dense"]["measured"] if r["group"] != "metadata"]
        latency = {g: {**_stats([r["ms"] for r in data["measured"] if r["group"] == g])}
                   for g in GROUPS if any(r["group"] == g for r in data["measured"])}
        out[mode] = {"metrics": aggregate(rows), "latency_ms": latency, "per_query": data["measured"]}
    # задержка только на эмбеддинг запроса (без Qdrant)
    emb = []
    for q in selected:
        started = time.perf_counter()
        await ctx.hybrid.generate_embeddings([q["query"]], input_type="query")
        emb.append((time.perf_counter() - started) * 1000)
    out["query_embedding_ms"] = {"p50": percentile(emb, 50), "p95": percentile(emb, 95), "n": len(emb)}
    return out


async def run_model(args, model: str, dim: Optional[int], shared: Dict[str, Any]) -> Dict[str, Any]:
    work = Path(args.work_dir)
    results_dir = work / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    tag = run_tag(model, dim)
    result_path = results_dir / f"{tag}.json"
    groups, modes = args.groups.split(","), args.modes.split(",")
    queries = load_queries(Path(args.queries))

    logger.info("=== %s (EMBEDDING_DIM=%s) ===", model, dim or "по умолчанию")
    service = EmbeddingServiceProcess(args.service_python, model, dim, args.service_port, args.hf_home,
                                      work / f"service-{tag}.log")
    previous = json.load(open(result_path, encoding="utf-8")) if result_path.exists() else {}
    result: Dict[str, Any] = {**previous, "model": model, "requested_dim": dim}
    ctx: Optional[RunContext] = None
    try:
        started = time.monotonic()
        service.start()
        result["service_start_seconds"] = time.monotonic() - started
        ctx = RunContext(args, model, dim, service, shared)
        await ctx.open()
        result["embedding"] = {"dimension": ctx.info.dimension, "max_seq_length": ctx.info.max_seq_length,
                               "prefix_profile": ctx.info.prefix_profile}
        logger.info("Модель: вектор %d, контекст %d токенов, профиль %s", ctx.info.dimension,
                    ctx.info.max_seq_length, ctx.info.prefix_profile)

        indexing = result.setdefault("indexing", {})
        indexers = {"metadata": index_metadata, "bsp": index_bsp, "platform": index_platform}
        for group in groups:
            reusable = args.reuse_index and group in indexing and await _group_ready(ctx, group)
            if reusable:
                logger.info("Индекс группы %s переиспользуется (%.0f с при создании)", group, indexing[group]["seconds"])
                continue
            if group == "metadata":
                await delete_collections(args.qdrant_url, [ctx.hybrid.get_collection_name(ctx.team_id)])
            elif group == "bsp":
                await delete_collections(args.qdrant_url, [ctx.bsp.BSP_DOCS_COLLECTION])
            else:
                await delete_collections(args.qdrant_url, [ctx.platform.PLATFORM_DOCS_COLLECTION])
            logger.info("Индексация: %s", group)
            indexing[group] = await indexers[group](ctx)
            logger.info("Индексация %s: %.0f с, точек в Qdrant: %s", group, indexing[group]["seconds"], indexing[group]["points"])
            result["indexing"] = indexing
            json.dump(result, open(result_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

        if not args.index_only:
            result["search"] = await run_searches(ctx, queries, groups, modes)
            for mode, data in result["search"].items():
                if mode in MODES:
                    m = data["metrics"].get("all", {})
                    md = data["latency_ms"].get("metadata", {})
                    logger.info("Поиск %-6s: recall@10=%.3f MRR@10=%.3f; метаданные p50=%.0f мс p95=%.0f мс", mode,
                                m.get("recall@10", float("nan")), m.get("mrr@10", float("nan")),
                                md.get("p50", float("nan")), md.get("p95", float("nan")))
        # при повторном прогоне с --reuse-index пик индексации остаётся в результате: берётся максимум
        before = previous.get("service_rss_mb", {})
        result["service_rss_mb"] = {"after_load": service.loaded_rss_mb,
                                    "peak": max(service.peak_rss_mb, before.get("peak", 0.0))}
        result["hardware"] = hardware_info()
        json.dump(result, open(result_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        return result
    finally:
        if ctx is not None:
            if not args.keep_index:
                await delete_collections(args.qdrant_url, ctx.collections)
            await ctx.close()
        service.stop()


async def _group_ready(ctx: RunContext, group: str) -> bool:
    """Коллекция группы есть и проиндексирована текущей моделью."""
    name = {"metadata": ctx.hybrid.get_collection_name(ctx.team_id), "bsp": ctx.bsp.BSP_DOCS_COLLECTION,
            "platform": ctx.platform.PLATFORM_DOCS_COLLECTION}[group]
    from qdrant_client import QdrantClient

    client = QdrantClient(url=ctx.args.qdrant_url)
    try:
        info = await asyncio.to_thread(client.get_collection, name)
    except Exception:
        return False
    return ctx.info.mismatch(info.config.metadata) is None and (info.points_count or 0) > 0


def hardware_info() -> Dict[str, Any]:
    def sysctl(key: str) -> str:
        try:
            return subprocess.run(["sysctl", "-n", key], capture_output=True, text=True).stdout.strip()
        except Exception:
            return ""
    return {"cpu": sysctl("machdep.cpu.brand_string") or sysctl("hw.model"), "cores": os.cpu_count(),
            "ram_gb": round(int(sysctl("hw.memsize") or 0) / 2**30, 1), "platform": sys.platform}


async def cmd_run_async(args) -> int:
    from indexing_api.migrations import apply_migrations
    from platform_docs.hbk_parser import HBKParser

    await apply_migrations(args.database_url, PYTHON_SERVICES / "migrations")
    # общий для всех прогонов разбор: подставляется в индексаторы в RunContext.open()
    shared = {"memo_parser": MemoParser(), "hbk_memo": MemoHbkParser(HBKParser())}
    for spec in args.models:
        model, dim = parse_model_spec(spec)
        await run_model(args, model, dim, shared)
    return 0


def cmd_run(args) -> int:
    return asyncio.run(cmd_run_async(args))


# ---------------------------------------------------------------------------
# Задержка поиска во время идущей индексации
# ---------------------------------------------------------------------------

def cmd_concurrent(args) -> int:
    """Поиск через настоящий indexing_api (внутреннее приложение, порт 8011), пока тот индексирует отчёт.

    Проверяет известную проблему: синхронный клиент Qdrant блокирует event loop indexing_api. Ничего не
    чинит. GET /health самого indexing_api не использует эмбеддинги, поэтому его задержка показывает
    блокировку event loop отдельно от нагрузки на embedding_service (который кодирует батчи индексации).
    """
    import httpx

    model, dim = parse_model_spec(args.model)
    work = Path(args.work_dir)
    tag = run_tag(model, dim)
    queries = [q for q in load_queries(Path(args.queries)) if q["group"] == "metadata"]
    result_path = work / "results" / f"{tag}.json"
    result = json.load(open(result_path, encoding="utf-8")) if result_path.exists() else {}
    eval_team = team_id_for(tag)
    other_workspace = team_id_for(tag, salt="concurrent-")
    pub_port, int_port = args.api_port, args.api_port + 10

    service = EmbeddingServiceProcess(args.service_python, model, dim, args.service_port, args.hf_home,
                                      work / f"service-{tag}-concurrent.log")
    api: Optional[subprocess.Popen] = None
    try:
        service.start()
        collections = asyncio.run(_ensure_eval_metadata_index(args, model, dim, service))
        env = dict(
            os.environ, DATABASE_URL=args.database_url, QDRANT_URL=args.qdrant_url,
            EMBEDDING_SERVICE_URL=service.url, WORKSPACE_ID=other_workspace, AUTH_MODE="none",
            BIND_ADDRESS="127.0.0.1", INDEXING_LISTEN_HOST="127.0.0.1", INDEXING_PUBLIC_PORT=str(pub_port),
            INDEXING_INTERNAL_PORT=str(int_port), UPLOADS_DIR=str(work / "uploads-concurrent"),
            KEEP_UPLOADS="false", PARSING_TIMEOUT="3600",
        )
        log = open(work / f"indexing-api-{tag}.log", "wb")
        api = subprocess.Popen([sys.executable, "-m", "indexing_api.main"], cwd=str(PYTHON_SERVICES), env=env,
                               stdout=log, stderr=subprocess.STDOUT)
        base_pub, base_int = f"http://127.0.0.1:{pub_port}", f"http://127.0.0.1:{int_port}"
        _wait_http(f"{base_pub}/health", api, 180)

        client = httpx.Client(timeout=120)

        def search(q: Dict[str, Any]) -> float:
            started = time.perf_counter()
            r = client.post(f"{base_int}/search", json={"team_id": eval_team, "query": q["query"], "top_k": TOP_K})
            r.raise_for_status()
            return (time.perf_counter() - started) * 1000

        def health() -> float:
            started = time.perf_counter()
            client.get(f"{base_pub}/health").raise_for_status()
            return (time.perf_counter() - started) * 1000

        for q in queries[:3]:
            search(q)
        baseline = [search(q) for q in queries * 2]
        baseline_health = [health() for _ in range(20)]

        with open(args.config_path, "rb") as f:
            response = client.post(f"{base_pub}/api/configurations", files={"file": (Path(args.config_path).name, f)},
                                   data={"name": "eval-concurrent"})
        response.raise_for_status()
        job_id = response.json()["job_id"]
        logger.info("Индексация запущена (job %s), замеры поиска во время неё: %d с", job_id, args.duration)

        # ждём начала индексации батчей: до этого идёт распаковка и парсинг
        deadline = time.monotonic() + 600
        while client.get(f"{base_pub}/api/jobs/{job_id}").json()["documents_processed"] == 0:
            if time.monotonic() > deadline:
                raise RuntimeError("индексация не начала обработку батчей за 10 минут")
            time.sleep(2)
        during, during_health, health_events = [], [], []
        end = time.monotonic() + args.duration
        i = 0
        while time.monotonic() < end:
            during.append(search(queries[i % len(queries)]))
            during_health.append(health())
            i += 1
        progress = client.get(f"{base_pub}/api/jobs/{job_id}").json()

        client.post(f"{base_pub}/api/jobs/{job_id}/cancel")
        stop_deadline = time.monotonic() + 600
        while client.get(f"{base_pub}/api/jobs/{job_id}").json()["status"] in ("pending", "processing"):
            if time.monotonic() > stop_deadline:
                break
            time.sleep(2)

        result["concurrent"] = {
            "duration_s": args.duration,
            "indexed_objects_at_end": progress["documents_processed"],
            "search_baseline_ms": _stats(baseline),
            "search_during_indexing_ms": _stats(during),
            "api_health_baseline_ms": _stats(baseline_health),
            "api_health_during_indexing_ms": _stats(during_health),
        }
        logger.info("Поиск: без индексации p50=%.0f p95=%.0f мс; во время p50=%.0f p95=%.0f max=%.0f мс",
                    *[result["concurrent"]["search_baseline_ms"][k] for k in ("p50", "p95")],
                    *[result["concurrent"]["search_during_indexing_ms"][k] for k in ("p50", "p95", "max")])
        logger.info("/health indexing_api: без индексации p50=%.0f мс; во время p50=%.0f p95=%.0f max=%.0f мс",
                    result["concurrent"]["api_health_baseline_ms"]["p50"],
                    *[result["concurrent"]["api_health_during_indexing_ms"][k] for k in ("p50", "p95", "max")])
        json.dump(result, open(result_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        asyncio.run(delete_collections(args.qdrant_url, [team_collection_name(other_workspace)]))
        return 0
    finally:
        if api and api.poll() is None:
            api.terminate()
            try:
                api.wait(timeout=30)
            except subprocess.TimeoutExpired:
                api.kill()
        service.stop()


def team_collection_name(team_id: str) -> str:
    """Имя коллекции конфигураций — как HybridIndexer.get_collection_name()."""
    return f"team_{team_id.replace('-', '')[:16]}"


def _stats(values: List[float]) -> Dict[str, float]:
    return {"n": len(values), "p50": percentile(values, 50), "p95": percentile(values, 95), "max": max(values) if values else float("nan")}


def _wait_http(url: str, proc: subprocess.Popen, timeout: float) -> None:
    import httpx

    deadline = time.monotonic() + timeout
    while True:
        if proc.poll() is not None:
            raise RuntimeError(f"процесс завершился при старте (код {proc.returncode})")
        try:
            if httpx.get(url, timeout=3).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        if time.monotonic() > deadline:
            raise RuntimeError(f"{url} не отвечает {int(timeout)} с")
        time.sleep(1)


async def _ensure_eval_metadata_index(args, model: str, dim: Optional[int], service: EmbeddingServiceProcess) -> List[str]:
    """Индекс метаданных для замера поиска должен существовать (прогон с --keep-index)."""
    from common.embedding import fetch_embedding_info
    from indexers.hybrid_indexer import HybridIndexer

    info = await fetch_embedding_info(service.url, timeout=60)
    hybrid = HybridIndexer(args.qdrant_url, service.url, embedding_info=info)
    name = hybrid.get_collection_name(team_id_for(run_tag(model, dim)))
    reason = await asyncio.to_thread(hybrid.guard.reason, name)
    exists = await count_points(args.qdrant_url, name)
    await hybrid.close()
    if not exists or reason:
        raise RuntimeError(f"нет индекса метаданных {name} для этой модели: сначала `run --groups metadata --keep-index`")
    return [name]


# ---------------------------------------------------------------------------
# Сводка
# ---------------------------------------------------------------------------

def cmd_report(args) -> int:
    results_dir = Path(args.work_dir) / "results"
    rows = []
    for path in sorted(results_dir.glob("*.json")):
        r = json.load(open(path, encoding="utf-8"))
        if "search" in r:
            rows.append(r)

    def fmt(value, spec=".3f"):
        return format(value, spec) if value is not None else "–"

    lines = ["Качество (recall@10 / MRR@10); «всего» — среднее по всем запросам, в режиме hybrid БСП и справка идут из dense", "",
             "| Модель | вектор | режим | метаданные | БСП | справка | всего | по именам | смысловые |", "|" + "---|" * 9]
    for r in rows:
        for mode in MODES:
            data = r["search"].get(mode)
            if not data:
                continue
            m = data["metrics"]

            def pair(group, suffix=""):
                x = m.get(group, {})
                return f"{fmt(x.get('recall@10' + suffix))} / {fmt(x.get('mrr@10' + suffix))}"

            lines.append(f"| {r['model']} | {r['embedding']['dimension']} | {mode} | {pair('metadata')} | {pair('bsp')} | "
                         f"{pair('platform')} | {pair('all')} | {pair('all', '_name')} | {pair('all', '_semantic')} |")
    lines += ["", "Скорость (CPU): индексация, секунд; задержка запроса целиком (эмбеддинг запроса + Qdrant), мс; RAM embedding_service, МБ", "",
              "| Модель | вектор | метаданные, с | БСП, с | справка, с | всего, мин | точек метаданных | запрос метаданные dense p50/p95 "
              "| hybrid p50/p95 | БСП p50/p95 | справка p50/p95 | эмбеддинг запроса p50/p95 | RAM после загрузки | RAM пик |",
              "|" + "---|" * 14]
    for r in rows:
        idx = r.get("indexing", {})
        total = sum(idx[g]["seconds"] for g in idx)

        def sec(group):
            return f"{idx[group]['seconds']:.0f}" if group in idx else "–"

        def lat(mode, group):
            x = r["search"].get(mode, {}).get("latency_ms", {}).get(group)
            return f"{x['p50']:.0f} / {x['p95']:.0f}" if x else "–"

        emb = r["search"].get("query_embedding_ms", {})
        lines.append(
            f"| {r['model']} | {r['embedding']['dimension']} | {sec('metadata')} | {sec('bsp')} | {sec('platform')} | {total / 60:.1f} | "
            f"{idx.get('metadata', {}).get('points', '–')} | {lat('dense', 'metadata')} | {lat('hybrid', 'metadata')} | "
            f"{lat('dense', 'bsp')} | {lat('dense', 'platform')} | {emb.get('p50', float('nan')):.0f} / {emb.get('p95', float('nan')):.0f} | "
            f"{r['service_rss_mb']['after_load']:.0f} | {r['service_rss_mb']['peak']:.0f} |")
    text = "\n".join(lines)
    (results_dir / "summary.md").write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    env = os.environ.get
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp, data=True):
        sp.add_argument("--work-dir", default=env("EVAL_WORK_DIR", str(DEFAULT_WORK_DIR)))
        sp.add_argument("--queries", default=env("EVAL_QUERIES_PATH", str(DEFAULT_WORK_DIR / "queries.jsonl")))
        if data:
            sp.add_argument("--config-path", default=env("EVAL_CONFIG_PATH"))
            sp.add_argument("--bsp-path", default=env("EVAL_BSP_PATH"))
            sp.add_argument("--hbk-path", default=env("EVAL_HBK_PATH"))

    def infra(sp):
        sp.add_argument("--qdrant-url", default=env("QDRANT_URL", "http://127.0.0.1:6333"))
        sp.add_argument("--database-url", default=env("DATABASE_URL"))
        sp.add_argument("--service-python", default=env("EVAL_SERVICE_PYTHON", sys.executable),
                        help="Python окружения с torch и sentence-transformers для embedding_service")
        sp.add_argument("--service-port", type=int, default=int(env("EVAL_SERVICE_PORT", "18000")))
        sp.add_argument("--hf-home", default=env("HF_HOME"), help="каталог кэша моделей; с ним сеть не используется")

    sp = sub.add_parser("check-queries", help="проверить, что ожидаемые ответы есть в данных")
    common(sp)

    sp = sub.add_parser("run", help="проиндексировать данные моделями и замерить поиск")
    common(sp)
    infra(sp)
    sp.add_argument("--models", nargs="+", required=True, help="имя[:размер_вектора], например deepvk/USER2-base:384")
    sp.add_argument("--groups", default=",".join(GROUPS))
    sp.add_argument("--modes", default=",".join(MODES))
    sp.add_argument("--keep-index", action="store_true", help="не удалять коллекции после прогона")
    sp.add_argument("--reuse-index", action="store_true", help="не индексировать заново, если коллекция группы готова")
    sp.add_argument("--index-only", action="store_true", help="только индексация (оценка времени), без поиска")

    sp = sub.add_parser("concurrent", help="задержка поиска во время идущей индексации (через indexing_api)")
    common(sp)
    infra(sp)
    sp.add_argument("--model", required=True)
    sp.add_argument("--duration", type=int, default=180, help="сколько секунд мерить поиск во время индексации")
    sp.add_argument("--api-port", type=int, default=18001)

    sp = sub.add_parser("report", help="собрать таблицу из eval-data/results/*.json")
    common(sp, data=False)
    return p


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "httpcore", "qdrant_client", "indexers", "bsp_docs", "platform_docs", "chonkie", "fastembed",
                  "indexing_api", "common", "parsers"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    args = build_parser().parse_args()
    if args.command in ("check-queries", "run", "concurrent"):
        missing = [n for n in ("config_path", "bsp_path", "hbk_path") if not getattr(args, n)]
        if missing:
            print("Не заданы пути данных: " + ", ".join(missing) + " (параметры или EVAL_CONFIG_PATH/EVAL_BSP_PATH/EVAL_HBK_PATH)")
            return 2
    if args.command in ("run", "concurrent") and not args.database_url:
        print("Не задан --database-url / DATABASE_URL")
        return 2
    return {"check-queries": cmd_check_queries, "run": cmd_run, "concurrent": cmd_concurrent, "report": cmd_report}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
