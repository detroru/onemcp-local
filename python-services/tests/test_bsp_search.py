"""Поиск по справочнику БСП: точное совпадение по имени метода + семантический канал.

Самодостаточный: нужны только bsp_docs, common, qdrant_client и httpx (есть в контейнере indexing_api),
Qdrant и сервис эмбеддингов заменены двойниками.

Запуск: python -m unittest tests.test_bsp_search (из python-services)
"""
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

PYTHON_SERVICES = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PYTHON_SERVICES)

try:
    import httpx
    from qdrant_client.models import MatchText
    from common.embedding import CollectionGuard, EmbeddingInfo
    from bsp_docs.bsp_indexer import (
        BspDocumentationIndexer, NameQuery, _exact_rank_key, _parse_name_query,
    )
except ImportError:  # нет зависимостей indexing_api
    BspDocumentationIndexer = None

COLLECTION = "bsp_docs"


def point(pid, module, method="СообщитьПользователю", score=0.8, description="Выводит сообщение",
          deprecated=False):
    payload = {"module_name": module, "method_name": method, "is_deprecated": deprecated}
    if description:
        payload["description"] = description
    return SimpleNamespace(id=pid, score=score, payload=payload)


def text_conditions(query_filter):
    """{поле: текст} для условий MatchText в фильтре."""
    return {c.key: c.match.text for c in (query_filter.must or []) if isinstance(c.match, MatchText)}


class FakeQdrant:
    """Двойник QdrantClient: запрос с MatchText — точный канал, без него — семантический."""

    def __init__(self, exact=(), semantic=()):
        self.exact = list(exact)
        self.semantic = list(semantic)
        self.queries = []

    def query_points(self, collection_name, query, query_filter=None, limit=10, **kwargs):
        self.queries.append({"collection_name": collection_name, "filter": query_filter, "limit": limit})
        pool = self.exact if query_filter and text_conditions(query_filter) else self.semantic
        return SimpleNamespace(points=pool[:limit])

    def get_collection(self, name):
        return SimpleNamespace(config=SimpleNamespace(metadata=None))


@unittest.skipIf(BspDocumentationIndexer is None, "зависимости indexing_api не установлены")
class ParseNameQueryTest(unittest.TestCase):
    def test_camel_case_is_identifier(self):
        self.assertEqual(_parse_name_query("СообщитьПользователю"),
                         NameQuery(None, "сообщитьпользователю", True))

    def test_words_are_joined(self):
        self.assertEqual(_parse_name_query("  сообщить   пользователю "),
                         NameQuery(None, "сообщитьпользователю", False))

    def test_single_lowercase_word_is_not_identifier(self):
        self.assertEqual(_parse_name_query("печать"), NameQuery(None, "печать", False))

    def test_qualified_name(self):
        self.assertEqual(_parse_name_query("ОбщегоНазначения.СообщитьПользователю"),
                         NameQuery("общегоназначения", "сообщитьпользователю", True))

    def test_call_tail_is_stripped(self):
        expected = NameQuery("общегоназначения", "сообщитьпользователю", True)
        self.assertEqual(_parse_name_query("ОбщегоНазначения.СообщитьПользователю(Текст, Поле);"), expected)
        self.assertEqual(_parse_name_query("ОбщегоНазначения.СообщитьПользователю()"), expected)
        self.assertEqual(_parse_name_query("СообщитьПользователю;"),
                         NameQuery(None, "сообщитьпользователю", True))

    def test_underscore_and_digits_are_part_of_name(self):
        self.assertEqual(_parse_name_query("Заполнить_НДС2024"), NameQuery(None, "заполнить_ндс2024", True))

    def test_not_a_name(self):
        self.assertIsNone(_parse_name_query("как вывести сообщение?"))
        self.assertIsNone(_parse_name_query("как вывести сообщение пользователю в форме документа"))  # 7 слов
        self.assertIsNone(_parse_name_query("   "))
        self.assertIsNone(_parse_name_query("Модуль.Метод.Лишнее"))


@unittest.skipIf(BspDocumentationIndexer is None, "зависимости indexing_api не установлены")
class ExactRankKeyTest(unittest.TestCase):
    def test_real_world_order(self):
        # Повторяет реальную выдачу по СообщитьПользователю: плотный score ставит эталон на 5-е место
        points = [
            point(1, "РегламентированнаяОтчетностьКлиентСервер", score=0.892),
            point(2, "ДокументооборотСМинобороныКлиентСервер", score=0.886, description=None),
            point(3, "ДокументооборотСКОКлиентСервер", score=0.885, description=None),
            point(4, "ОбщегоНазначенияЭДКОКлиентСервер", score=0.882, description=None),
            point(5, "ОбщегоНазначения", score=0.873),
            point(6, "ОбщегоНазначенияКлиент", score=0.869),
            point(7, "ОбщегоНазначенияБПОКлиент", score=0.864),
            point(8, "ОбщегоНазначенияБПО", score=0.864),
        ]
        ordered = [p.payload["module_name"] for p in sorted(points, key=_exact_rank_key)]
        self.assertEqual(ordered[:4], ["ОбщегоНазначения", "ОбщегоНазначенияБПО", "ОбщегоНазначенияКлиент",
                                       "ОбщегоНазначенияБПОКлиент"])
        # недокументированные клоны — в конце
        self.assertEqual(set(ordered[-3:]), {"ДокументооборотСМинобороныКлиентСервер",
                                             "ДокументооборотСКОКлиентСервер", "ОбщегоНазначенияЭДКОКлиентСервер"})

    def test_deprecated_goes_last_and_score_breaks_ties(self):
        old = point(1, "Модуль", deprecated=True, score=0.99)
        a = point(2, "МодульА", score=0.70)
        b = point(3, "МодульБ", score=0.75)
        self.assertEqual([p.id for p in sorted([old, a, b], key=_exact_rank_key)], [3, 2, 1])


@unittest.skipIf(BspDocumentationIndexer is None, "зависимости indexing_api не установлены")
class SearchBspMethodsTest(unittest.IsolatedAsyncioTestCase):
    def make_indexer(self, qdrant):
        info = EmbeddingInfo(model="intfloat/multilingual-e5-small", dimension=4, max_seq_length=512,
                             prefix_profile="e5@1")
        with mock.patch("bsp_docs.bsp_indexer.QdrantClient", lambda **kw: qdrant):
            indexer = BspDocumentationIndexer("http://qdrant:6333", "http://emb:8000", embedding_info=info,
                                              use_sentence_chunking=False)
        indexer.qdrant_client = qdrant
        indexer.guard = mock.Mock(spec=CollectionGuard)
        self.embedding_requests = []

        def handler(request):
            body = json.loads(request.content)
            self.embedding_requests.append(body)
            return httpx.Response(200, json={"data": [{"embedding": [0.1] * 4, "index": 0}]})

        indexer.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return indexer

    async def test_identifier_puts_exact_matches_first(self):
        exact = [point(1, "ОбщегоНазначенияБПО"), point(2, "ОбщегоНазначения")]
        semantic = [point(10, "Обсуждения", method="ОбновитьПользователя", score=0.9), point(2, "ОбщегоНазначения")]
        q = FakeQdrant(exact, semantic)
        results = await self.make_indexer(q).search_bsp_methods("СообщитьПользователю", limit=5)

        self.assertEqual([(r["module_name"], r["match_type"]) for r in results], [
            ("ОбщегоНазначения", "exact_name"),
            ("ОбщегоНазначенияБПО", "exact_name"),
            ("Обсуждения", "semantic"),
        ])
        self.assertEqual(results[0]["exact_name_total"], 2)
        self.assertNotIn("exact_name_total", results[2])
        self.assertEqual(len(self.embedding_requests), 1, "эмбеддинг запроса считается один раз")
        self.assertEqual(text_conditions(q.queries[0]["filter"]), {"method_name": "сообщитьпользователю"})

    async def test_identifier_can_take_all_slots(self):
        exact = [point(i, "Модуль" + "Х" * i) for i in range(1, 8)]
        semantic = [point(100, "Другой", method="Другое")]
        results = await self.make_indexer(FakeQdrant(exact, semantic)).search_bsp_methods(
            "СообщитьПользователю", limit=5)
        self.assertEqual([r["match_type"] for r in results], ["exact_name"] * 5)
        self.assertEqual(results[0]["exact_name_total"], 7)

    async def test_words_take_at_most_half(self):
        exact = [point(i, "Модуль" + "Х" * i) for i in range(1, 8)]
        semantic = [point(100 + i, f"Другой{i}", method="Другое") for i in range(10)]
        results = await self.make_indexer(FakeQdrant(exact, semantic)).search_bsp_methods(
            "сообщить пользователю", limit=5)
        self.assertEqual([r["match_type"] for r in results], ["exact_name"] * 3 + ["semantic"] * 2)

    async def test_result_is_full_when_channels_overlap(self):
        exact = [point(1, "ОбщегоНазначения"), point(2, "ОбщегоНазначенияКлиент")]
        # семантика вернула сначала те же точки, что и точный канал
        semantic = [point(2, "ОбщегоНазначенияКлиент"), point(1, "ОбщегоНазначения"),
                    point(3, "А", method="Х"), point(4, "Б", method="Х"), point(5, "В", method="Х")]
        q = FakeQdrant(exact, semantic)
        results = await self.make_indexer(q).search_bsp_methods("СообщитьПользователю", limit=5)
        self.assertEqual([r["module_name"] for r in results],
                         ["ОбщегоНазначения", "ОбщегоНазначенияКлиент", "А", "Б", "В"])
        self.assertEqual(q.queries[1]["limit"], 7, "семантика берёт limit + число показанных точных")

    async def test_filters_go_to_both_channels(self):
        q = FakeQdrant([point(1, "ОбщегоНазначения")], [])
        await self.make_indexer(q).search_bsp_methods(
            "ОбщегоНазначения.СообщитьПользователю", module_type="Общий", exclude_deprecated=True)
        exact_filter, semantic_filter = (x["filter"] for x in q.queries)
        for flt in (exact_filter, semantic_filter):
            keys = {c.key: getattr(c.match, "value", None) for c in flt.must}
            self.assertEqual(keys["module_type"], "Общий")
            self.assertIs(keys["is_deprecated"], False)
        self.assertEqual(text_conditions(exact_filter),
                         {"method_name": "сообщитьпользователю", "module_name": "общегоназначения"})
        self.assertEqual(text_conditions(semantic_filter), {})

    async def test_python_check_rejects_partial_token_match(self):
        # MatchText "а_б" пропустит "А_Б_В": все токены запроса в имени есть
        exact = [point(1, "Модуль", method="А_Б_В"), point(2, "Модуль", method="А_Б")]
        results = await self.make_indexer(FakeQdrant(exact, [])).search_bsp_methods("А_Б", limit=5)
        self.assertEqual([r["method_name"] for r in results], ["А_Б"])
        self.assertEqual(results[0]["exact_name_total"], 1)

    async def test_qualified_name_checks_module_in_python(self):
        exact = [point(1, "ОбщегоНазначенияКлиент"), point(2, "ОбщегоНазначения")]
        results = await self.make_indexer(FakeQdrant(exact, [])).search_bsp_methods(
            "ОбщегоНазначения.СообщитьПользователю", limit=5)
        self.assertEqual([r["module_name"] for r in results], ["ОбщегоНазначения"])

    async def test_phrase_uses_only_semantic_channel(self):
        q = FakeQdrant([point(1, "ОбщегоНазначения")], [point(2, "Х", method="Y")])
        results = await self.make_indexer(q).search_bsp_methods("как вывести сообщение?", limit=5)
        self.assertEqual(len(q.queries), 1)
        self.assertEqual([r["match_type"] for r in results], ["semantic"])

    async def test_empty_query(self):
        q = FakeQdrant()
        self.assertEqual(await self.make_indexer(q).search_bsp_methods("  "), [])
        self.assertEqual(q.queries, [])


if __name__ == "__main__":
    unittest.main()
